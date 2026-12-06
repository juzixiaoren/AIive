"""Worker 对话存储：Context Engine 的持久层。

模型消息以 AgentTaskEvent 持久化（user_message / assistant_message / tool_message /
context_compacted / context_updated），沿用 agent_task_event 的来源继承与 Forget
可见性规则。运行中断后从最后一次落库的消息继续，未得到结果的工具调用可被识别。
"""
from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from typing import Any

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
    message_to_dict,
    messages_from_dict,
)
from sqlalchemy.orm import Session

from aiive.db.models import AgentTask, AgentTaskEvent
from aiive.task_runtime.repository import TaskRepository

MESSAGE_SCHEMA_VERSION = 1
CONVERSATION_EVENT_TYPES: tuple[str, ...] = (
    "user_message", "assistant_message", "tool_message", "context_compacted", "context_updated",
)
# 模型消息不是工作时间线内容，不向会话广播。
CONVERSATION_VISIBILITY = "internal"
# 工具 ID 在单个 Task 内必须唯一：Assistant 消息里的调用与 Tool 结果、AgentAction 靠它配对。
CALL_ID_LENGTH = 128


def message_event_type(message: BaseMessage) -> str:
    if isinstance(message, AIMessage):
        return "assistant_message"
    if isinstance(message, ToolMessage):
        return "tool_message"
    return "user_message"


def new_call_id() -> str:
    return f"call_{uuid.uuid4().hex}"


def unique_call_ids(message: AIMessage, taken: set[str]) -> AIMessage:
    """保证 tool_call_id 在 Task 内唯一且非空；原始 provider 载荷同步改写。"""
    calls: list[dict[str, Any]] = []
    renamed: dict[str, str] = {}
    for call in message.tool_calls:
        item = dict(call)
        original = str(item.get("id") or "")
        identity = original if 0 < len(original) <= CALL_ID_LENGTH and original not in taken else new_call_id()
        if identity != original:
            renamed[original] = identity
        taken.add(identity)
        item["id"] = identity
        calls.append(item)
    if not renamed:
        return message
    raw = message.additional_kwargs.get("tool_calls")
    kwargs = dict(message.additional_kwargs)
    if isinstance(raw, list):
        kwargs["tool_calls"] = [
            {**entry, "id": renamed[str(entry.get("id") or "")]}
            if isinstance(entry, dict) and str(entry.get("id") or "") in renamed else entry
            for entry in raw
        ]
    if errors := kwargs.get("aiive_call_errors"):
        kwargs["aiive_call_errors"] = {renamed.get(key, key): value for key, value in errors.items()}
    return message.model_copy(update={
        "tool_calls": calls,
        "additional_kwargs": kwargs,
    })


def pending_calls(messages: list[BaseMessage]) -> list[dict[str, Any]]:
    """尚无 Tool 结果的调用，按对话中的出现顺序。"""
    answered = {item.tool_call_id for item in messages if isinstance(item, ToolMessage)}
    return [
        dict(call)
        for item in messages if isinstance(item, AIMessage)
        for call in item.tool_calls
        if str(call["id"]) not in answered
    ]


def paired_messages(messages: list[BaseMessage]) -> list[BaseMessage]:
    """按调用顺序紧接 Assistant 消息返回结果，避免补充输入打断工具消息组。"""
    answers = {item.tool_call_id: item for item in messages if isinstance(item, ToolMessage)}
    result: list[BaseMessage] = []
    for item in messages:
        if not isinstance(item, ToolMessage):
            result.append(item)
        if isinstance(item, AIMessage):
            for call in item.tool_calls:
                if answer := answers.pop(str(call["id"]), None):
                    result.append(answer)
    return result


def tool_result(call: Mapping[str, Any], content: str, *, status: str = "success") -> ToolMessage:
    return ToolMessage(
        content=content, tool_call_id=str(call["id"]), name=str(call["name"]), status=status,
    )


def tool_error(call: Mapping[str, Any], payload: dict[str, Any]) -> ToolMessage:
    return tool_result(call, json.dumps(payload, ensure_ascii=False), status="error")


class ConversationStore:
    """把模型消息作为 AgentTaskEvent 追加；读取时受 Forget 可见性约束。"""

    def __init__(self, repo: TaskRepository, task: AgentTask) -> None:
        self.repo: TaskRepository = repo
        self.db: Session = repo.db
        self.task: AgentTask = task

    def append(
        self, message: BaseMessage, *, dedupe_key: str | None = None, meta: dict[str, Any] | None = None,
        action_id: str | None = None,
    ) -> AgentTaskEvent:
        payload: dict[str, Any] = {"schema_version": MESSAGE_SCHEMA_VERSION, "message": message_to_dict(message)}
        payload.update(meta or {})
        if isinstance(message, ToolMessage):
            payload["tool_call_id"] = message.tool_call_id
            digest = hashlib.sha256(message.tool_call_id.encode("utf-8")).hexdigest()
            dedupe_key = dedupe_key or f"tool_message:{digest}"
        return self.repo.append_event(
            self.task.id, message_event_type(message), payload,
            visibility=CONVERSATION_VISIBILITY, run_id=self.task.current_run_id,
            action_id=action_id, dedupe_key=dedupe_key,
        )

    def note(
        self, content: str, *, kind: str = "runtime_note", dedupe_key: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> AgentTaskEvent:
        return self.append(
            HumanMessage(content=content), dedupe_key=dedupe_key, meta={"kind": kind, **(meta or {})},
        )

    def events(self) -> list[AgentTaskEvent]:
        from aiive.task_runtime.read_repository import TaskReadRepository

        rows = self.db.query(AgentTaskEvent).filter(
            AgentTaskEvent.task_id == self.task.id,
            AgentTaskEvent.event_type.in_(CONVERSATION_EVENT_TYPES),
        ).order_by(AgentTaskEvent.sequence.asc()).all()
        return list(TaskReadRepository(self.db).filter_children("agent_task_event", rows))

    def load(self, events: list[AgentTaskEvent] | None = None) -> list[BaseMessage]:
        """读取最近摘要和覆盖范围之外的原始消息。"""
        events = self.events() if events is None else events
        summary, tail = self.active_events(events)
        return paired_messages([message for row in ([summary] if summary else []) + tail
                                if (message := self.decode(row)) is not None])

    @staticmethod
    def decode(row: AgentTaskEvent) -> BaseMessage | None:
        stored = (row.payload or {}).get("message")
        if isinstance(stored, dict):
            try:
                return messages_from_dict([stored])[0]
            except (TypeError, ValueError, KeyError):
                return None
        return None

    @staticmethod
    def active_events(events: list[AgentTaskEvent]) -> tuple[AgentTaskEvent | None, list[AgentTaskEvent]]:
        summary = next((row for row in reversed(events) if row.event_type == "context_compacted"
                        and isinstance((row.payload or {}).get("through_sequence"), int)
                        and ConversationStore.decode(row) is not None), None)
        through = summary.payload["through_sequence"] if summary else 0
        tail = [row for row in events if row.sequence > through
                and row.event_type not in {"context_compacted", "context_updated"}]
        return summary, tail

    def taken_call_ids(self) -> set[str]:
        # 包含未生成 Action 的控制调用及校验失败的调用，也保留已压缩历史的 ID。
        rows = self.db.query(AgentTaskEvent.payload).filter(
            AgentTaskEvent.task_id == self.task.id, AgentTaskEvent.event_type == "assistant_message",
        ).all()
        return {str(call["id"]) for (payload,) in rows for call in (payload or {}).get("tool_calls", [])}
