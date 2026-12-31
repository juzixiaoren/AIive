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


def message_event_type(message: BaseMessage) -> str:
    if isinstance(message, AIMessage):
        return "assistant_message"
    if isinstance(message, ToolMessage):
        return "tool_message"
    return "user_message"


def new_call_id() -> str:
    return f"call_{uuid.uuid4().hex}"


def unique_call_ids(message: AIMessage) -> AIMessage:
    """为每次调用生成 Task 内唯一 ID，不用扫描历史；provider 原始载荷同步改写。"""
    calls: list[dict[str, Any]] = []
    renamed: list[tuple[str, str]] = []
    for call in message.tool_calls:
        identity = new_call_id()
        renamed.append((str(call.get("id") or ""), identity))
        calls.append({**call, "id": identity})
    if not renamed:
        return message
    kwargs = dict(message.additional_kwargs)
    raw = kwargs.get("tool_calls")
    if isinstance(raw, list):
        kwargs["tool_calls"] = [
            {**entry, "id": renamed[index][1]} if isinstance(entry, dict) and index < len(renamed) else entry
            for index, entry in enumerate(raw)
        ]
    if errors := kwargs.get("aiive_call_errors"):
        mapping: dict[str, str] = {}
        for original, identity in renamed:
            mapping.setdefault(original, identity)
        kwargs["aiive_call_errors"] = {mapping.get(str(key), str(key)): value for key, value in errors.items()}
    kwargs["aiive_provider_call_ids"] = {identity: original for original, identity in renamed if original}
    return message.model_copy(update={
        "tool_calls": calls,
        "additional_kwargs": kwargs,
    })


def provider_wire_messages(messages: list[BaseMessage]) -> list[BaseMessage]:
    """仅在发往模型时把内部 Tool Call ID 还原成 Provider 原始 ID。"""
    mapping: dict[str, str] = {}
    for message in messages:
        if isinstance(message, AIMessage):
            mapping.update(message.additional_kwargs.get("aiive_provider_call_ids") or {})
    if not mapping:
        return messages
    result: list[BaseMessage] = []
    for message in messages:
        if isinstance(message, AIMessage) and message.tool_calls:
            kwargs = dict(message.additional_kwargs)
            raw = kwargs.get("tool_calls")
            if isinstance(raw, list):
                kwargs["tool_calls"] = [
                    {**entry, "id": mapping.get(str(entry.get("id")), str(entry.get("id")))}
                    if isinstance(entry, dict) else entry for entry in raw
                ]
            result.append(message.model_copy(update={
                "tool_calls": [{**call, "id": mapping.get(str(call["id"]), str(call["id"]))}
                               for call in message.tool_calls],
                "additional_kwargs": kwargs,
            }))
        elif isinstance(message, ToolMessage):
            result.append(message.model_copy(update={
                "tool_call_id": mapping.get(message.tool_call_id, message.tool_call_id),
            }))
        else:
            result.append(message)
    return result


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

    def latest_batch(self) -> list[AgentTaskEvent]:
        """A decision cannot start until all calls from the previous decision have settled."""
        from aiive.task_runtime.read_repository import TaskReadRepository

        latest = self.db.query(AgentTaskEvent.sequence).filter_by(
            task_id=self.task.id, event_type="assistant_message",
        ).order_by(AgentTaskEvent.sequence.desc()).limit(1).scalar_subquery()
        batch = self.db.query(AgentTaskEvent).filter(
            AgentTaskEvent.task_id == self.task.id, AgentTaskEvent.sequence >= latest,
            AgentTaskEvent.event_type.in_(("assistant_message", "tool_message")),
        ).order_by(AgentTaskEvent.sequence).all()
        if not batch:
            # A new task may already have received its assignment before a restart.
            return self.events()
        return TaskReadRepository(self.db).filter_children("agent_task_event", batch)

    def pending_calls(self, rows: list[AgentTaskEvent] | None = None) -> list[dict[str, Any]]:
        batch = self.latest_batch() if rows is None else rows
        answered = {row.payload.get("tool_call_id") or row.payload["message"]["data"]["tool_call_id"]
                    for row in batch if row.event_type == "tool_message"}
        return [dict(call) for row in batch if row.event_type == "assistant_message"
                and isinstance(message := self.decode(row), AIMessage)
                for call in message.tool_calls if call["id"] not in answered]

    def receipt(self, sequence: int) -> tuple[AgentTaskEvent, ToolMessage] | None:
        """Resolve one cited observation without exposing the internal conversation log."""
        from aiive.task_runtime.read_repository import TaskReadRepository

        row = self.db.query(AgentTaskEvent).filter_by(
            task_id=self.task.id, sequence=sequence, event_type="tool_message",
        ).one_or_none()
        if row is not None and TaskReadRepository(self.db).visible_child("agent_task_event", row):
            message = self.decode(row)
            if isinstance(message, ToolMessage):
                return row, message
        return None

    def events(self) -> list[AgentTaskEvent]:
        """只返回最新有效 Compaction Checkpoint 及其之后的增量事件。"""
        from aiive.task_runtime.read_repository import TaskReadRepository

        reader = TaskReadRepository(self.db)
        checkpoints = self.db.query(AgentTaskEvent).filter(
            AgentTaskEvent.task_id == self.task.id,
            AgentTaskEvent.event_type == "context_compacted",
        ).order_by(AgentTaskEvent.sequence.desc())
        checkpoint: AgentTaskEvent | None = None
        batch: list[AgentTaskEvent] = []
        for row in checkpoints.yield_per(64):
            batch.append(row)
            if len(batch) < 64:
                continue
            checkpoint = next((item for item in reader.filter_children("agent_task_event", batch)
                               if self._valid_checkpoint(item)), None)
            if checkpoint is not None:
                break
            batch.clear()
        if checkpoint is None and batch:
            checkpoint = next((item for item in reader.filter_children("agent_task_event", batch)
                               if self._valid_checkpoint(item)), None)
        if checkpoint is None:
            rows = self.db.query(AgentTaskEvent).filter(
                AgentTaskEvent.task_id == self.task.id,
                AgentTaskEvent.event_type.in_(CONVERSATION_EVENT_TYPES),
                AgentTaskEvent.event_type != "context_updated",
            ).order_by(AgentTaskEvent.sequence.asc()).all()
            return list(reader.filter_children("agent_task_event", rows))
        rows = self.db.query(AgentTaskEvent).filter(
            AgentTaskEvent.task_id == self.task.id,
            # Older checkpoints may have been appended *after* this one's covered range.
            # Replaying one in the tail would replace the latest summary on the next load.
            AgentTaskEvent.event_type.in_(("user_message", "assistant_message", "tool_message")),
            AgentTaskEvent.sequence > checkpoint.payload["through_sequence"],
        ).order_by(AgentTaskEvent.sequence.asc()).all()
        return [checkpoint, *reader.filter_children("agent_task_event", rows)]

    def decision_events(self) -> tuple[AgentTaskEvent | None, list[AgentTaskEvent]]:
        """Keep the original assignment outside the rolling summary, including on restart."""
        rows = self.events()
        instruction = next((row for row in rows if row.dedupe_key == "bootstrap:instruction"), None)
        if instruction is None and rows and rows[0].event_type == "context_compacted":
            from aiive.task_runtime.read_repository import TaskReadRepository

            original = self.db.query(AgentTaskEvent).filter_by(
                task_id=self.task.id, dedupe_key="bootstrap:instruction",
            ).one_or_none()
            if original is not None and TaskReadRepository(self.db).visible_child("agent_task_event", original):
                instruction = original
        return instruction, [row for row in rows if row is not instruction and row.event_type != "context_updated"]

    @staticmethod
    def _valid_checkpoint(row: AgentTaskEvent) -> bool:
        payload = row.payload or {}
        from_sequence = payload.get("from_sequence")
        through_sequence = payload.get("through_sequence")
        return (
            isinstance(from_sequence, int)
            and isinstance(through_sequence, int)
            and 0 <= from_sequence <= through_sequence
            and ConversationStore.decode(row) is not None
        )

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
        summary = next((row for row in reversed(events)
                        if row.event_type == "context_compacted"
                        and ConversationStore._valid_checkpoint(row)), None)
        through = summary.payload["through_sequence"] if summary else 0
        tail = [row for row in events if row.sequence > through
                and row.event_type not in {"context_compacted", "context_updated"}]
        return summary, tail
