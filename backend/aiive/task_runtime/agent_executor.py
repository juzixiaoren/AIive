"""一次 Worker 模型调用：稳定前缀 + 持久化对话 + 原生工具定义；不直接执行 capability。"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from typing_extensions import TypedDict

import httpx
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, convert_to_openai_messages
from langchain_core.runnables import Runnable, RunnableConfig
from sqlalchemy.orm import Session

from aiive.core.assistant_protocol import PROVIDER_METADATA, assistant_metadata
from aiive.core.function_calling import build_chat_model, response_usage
from aiive.core.llm_client import LLMClient, default_llm_client, normalize_llm_error
from aiive.db.models import AgentTask
from aiive.prompts import get_prompt_registry
from aiive.runtime.agent_core import model_decision
from aiive.runtime.context_budget import ContextBudget
from aiive.runtime.token_counter import LiteLLMTokenCounter
from aiive.runtime.token_models import ModelProfile
from aiive.task_runtime.context_engine import ContextEngine
from aiive.task_runtime.conversation import provider_wire_messages
from aiive.task_runtime.usage import change_model_calls, record_tokens
from aiive.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


class DurableCycleState(TypedDict, total=False):
    next_node: str
    outcome: dict[str, Any]


@dataclass(frozen=True)
class AgentDecision:
    """一次模型响应。message 带原生 tool_calls，由 Runtime 校验、落库并执行。"""

    message: AIMessage
    model: str
    token_usage: dict[str, int]
    prompt_refs: list[str]
    input_snapshot: dict[str, Any] = field(default_factory=dict)


class TaskAgentExecutor:
    def __init__(self, db: Session, llm_client: LLMClient | None = None, *, chat_model: Runnable[Any, AIMessage] | None = None):
        self.db: Session = db
        self.llm: LLMClient = llm_client or default_llm_client()
        self.chat_model: Any = chat_model
        self.profile: ModelProfile = ModelProfile.from_config(str(getattr(self.llm, "provider", "deepseek")), self.llm.default_model)
        self.counter: LiteLLMTokenCounter = LiteLLMTokenCounter(profile=self.profile)

    def decide(
        self, task: AgentTask, tools: list[dict[str, Any]], *,
        execution: ToolRegistry | None = None, available: ToolRegistry | None = None,
    ) -> AgentDecision:
        from aiive.experience.insights import source_payload
        from aiive.experience.retrieval import context_uses
        from aiive.forget.concurrency import forget_revision
        from aiive.forget.durable_sources import persist_sources
        from aiive.task_runtime.compaction import fit_conversation
        from aiive.task_runtime.conversation import ConversationStore
        from aiive.task_runtime.read_repository import TaskContentUnavailable, TaskReadRepository, inherit_sources
        from aiive.task_runtime.repository import TaskRepository

        task_id = task.id
        revision = forget_revision(self.db)
        engine = ContextEngine(self.db)
        engine.record_configuration(task, tools)
        messages, prompt_refs, events, experience = engine.build(
            task, execution=execution or ToolRegistry(), available=available or ToolRegistry(),
        )
        budget = ContextBudget.default()
        store = ConversationStore(TaskRepository(self.db), task)
        history = store.load(events)
        prefix = messages[:-len(history)] if history else messages
        model = self.chat_model if self.chat_model is not None else build_chat_model(self.llm)

        def count(current: list[BaseMessage], with_tools: bool):
            return self.counter.count_messages(
                self.profile.full_name, self.wire_messages(current), tools if with_tools else [],
            )

        def summarize(current: list[BaseMessage], output_limit: int, estimated_input: int):
            response = model.invoke(
                current, max_tokens=output_limit,
                config={"metadata": {"task_id": task_id}, "run_name": "task_context_compaction"},
            )
            return response, self._response_usage(response, estimated_input)

        messages, input_count, events = fit_conversation(
            store, prefix, events, budget=budget, revision=revision, count=count,
            summarize=summarize, model_id=self.llm.default_model,
        )
        # 后续的模型决策与状态都由这次确切的输入推导而来。
        inherit_sources(
            self.db, "agent_task", task_id,
            [("agent_task_event", row.id) for row in events] + [("goal_plan", task_id)],
        )
        if task.current_run_id:
            inherit_sources(self.db, "agent_run", task.current_run_id, [("agent_task", task_id)])
        uses = context_uses(experience)
        uses.extend(
            {"id": skill["skill_id"], "version": skill["version"], "kind": "skill", "builtin": skill["builtin"]}
            for skill in loaded_skills(self.db, task) if skill["status"] == "ready"
        )
        if uses:
            refs = source_payload(self.db, uses)
            persist_sources(self.db, "agent_task", task_id, {
                "source_turn_record_id": refs.get("turn_record", []),
                "source_event_ids": refs.get("event", []),
                "memory_ids": refs.get("memory_record", []),
            })
        self.db.flush()
        # 上下文读取完成后立即结束读事务；远程 LLM 调用期间不占数据库事务。
        self.db.commit()
        if forget_revision(self.db) != revision or not TaskReadRepository(self.db).task_visible(task):
            raise TaskContentUnavailable("task_context_source_changed")
        bound = model.bind_tools(
            tools, tool_choice="auto", parallel_tool_calls=True, max_tokens=budget.reserved_output_tokens,
        )
        response: AIMessage | None = None
        for attempt in range(2):
            change_model_calls(task, 1)
            self.db.commit()
            try:
                response = model_decision(
                    bound, provider_wire_messages(messages),
                    config={"metadata": {"task_id": task_id}, "run_name": "task_decision"},
                )
                break
            except TaskContentUnavailable:
                raise
            except Exception as error:
                self._account_request_failure(task, error)
                normalized = normalize_llm_error(error, trace_id=task_id)
                if normalized.code != "llm_context_window_exceeded" or attempt:
                    raise normalized from error
                messages, input_count, events = fit_conversation(
                    store, prefix, events, budget=budget, revision=revision, count=count,
                    summarize=summarize, model_id=self.llm.default_model, force=True,
                )
        if response is None:
            raise RuntimeError("task_decision_response_missing")
        if response.additional_kwargs.get("aiive_call_errors") and "tool_calls" in response.additional_kwargs:
            # LangChain may retain invalid raw JSON in parallel with the normalized calls.
            response = response.model_copy(update={"additional_kwargs": {
                key: value for key, value in response.additional_kwargs.items() if key != "tool_calls"
            }})
        usage = self._response_usage(response, input_count.estimated_tokens)
        if forget_revision(self.db) != revision or not TaskReadRepository(self.db).task_visible(task):
            record_tokens(task, usage)
            self.db.commit()
            raise TaskContentUnavailable("task_context_source_changed")
        if uses:
            from aiive.task_runtime.repository import TaskRepository

            TaskRepository(self.db).append_event(
                task_id, "experience_used", {"uses": uses}, run_id=task.current_run_id, visibility="internal",
            )
        actual_model = str(response.response_metadata.get("model_name") or self.llm.default_model)
        return AgentDecision(
            message=response, model=actual_model, token_usage=usage, prompt_refs=prompt_refs,
            input_snapshot={
                "model_tool_calls": [
                    {"id": str(call["id"]), "name": str(call["name"])} for call in response.tool_calls
                ],
                "experience_uses": uses,
                "context_input_tokens": input_count.safe_tokens,
                "context_output_tokens_reserved": budget.reserved_output_tokens,
            },
        )

    @staticmethod
    def wire_messages(messages: list[BaseMessage]) -> list[dict[str, Any]]:
        """与发送给模型的消息一一对应的 OpenAI 载荷，只用于 Token 计数。"""
        wire: list[dict[str, Any]] = []
        for message in messages:
            part = convert_to_openai_messages([message])
            if part and isinstance(message, AIMessage):
                part[-1][PROVIDER_METADATA] = assistant_metadata(message)
            wire.extend(part)
        return wire

    def generate_report(
        self, task: AgentTask, outcome: dict[str, Any], *, renew: Callable[[], bool],
    ) -> tuple[str, dict[str, int], bool]:
        """根据任务记录写出交付正文；不执行新动作。"""
        from aiive.forget.concurrency import forget_revision
        from aiive.task_runtime.read_repository import TaskContentUnavailable, TaskReadRepository, inherit_sources

        task_id = task.id
        revision = forget_revision(self.db)
        reader = TaskReadRepository(self.db)
        context = ContextEngine(self.db).report_context(task, outcome)
        observed = {item["action_id"] for item in context["evidence"]}
        for action in context["actions"]:
            if action["id"] in observed:
                action.pop("result_summary", None)
        # 历史兼容：progress_draft 属于已退役的提案协议，新 Worker 不再写入；
        # 仅老任务 task_state 中可能残留，报告引用继续读取以免历史交付丢失证据。
        citations = json_dumps(outcome) + str((task.task_state or {}).get("progress_draft") or "")
        budget = ContextBudget.default()
        model = self.chat_model if self.chat_model is not None else build_chat_model(self.llm)
        prompts = get_prompt_registry()
        config: RunnableConfig = {"metadata": {"task_id": task_id}, "run_name": "task_report"}
        parts: list[str] = []
        usage: dict[str, int] = {}
        incomplete = False
        while True:
            def render(current: dict[str, Any]) -> list[BaseMessage]:
                tail = (
                    [AIMessage(content=parts[-1][-4000:]),
                     HumanMessage(content="上一段因模型输出窗口中断。请紧接上一段继续正文，避免重复已生成内容。")]
                    if parts else []
                )
                return [HumanMessage(content=prompts.render(
                    "task_runtime.task_report", task_context=json_dumps(current),
                ).content), *tail]

            # 每段正文生成前重新装填证据窗口：能装下就继续扩展，装不下回到上一个刚好装下的窗口。
            fitted = self._fit_report_context(
                context, reader.report_evidence_windows, render, budget, citations + "\n".join(parts),
            )
            if fitted is None:
                return "".join(parts), usage, True
            messages, input_count = fitted
            if not renew():
                return "".join(parts), usage, True
            if forget_revision(self.db) != revision or not reader.task_visible(task):
                raise TaskContentUnavailable("task_report_source_changed")
            parents = [(kind, item["id"]) for key, kind in (
                ("actions", "agent_action"), ("evidence", "task_evidence"), ("artifacts", "task_artifact"),
            ) for item in context[key]]
            inherit_sources(self.db, "agent_task", task_id, parents + [("goal_plan", task_id)])
            change_model_calls(task, 1)
            self.db.commit()
            try:
                response = model.invoke(messages, config=config, max_tokens=budget.reserved_output_tokens)
            except Exception as error:
                self._account_request_failure(task, error)
                logger.warning("Task report model failed: task_id=%s", task_id, exc_info=True)
                incomplete = True
                break
            call_usage = self._response_usage(response, input_count.estimated_tokens)
            record_tokens(task, call_usage)
            self.db.commit()
            if forget_revision(self.db) != revision or not reader.task_visible(task):
                raise TaskContentUnavailable("task_report_source_changed")
            for key, value in call_usage.items():
                usage[key] = usage.get(key, 0) + value
            part = str(response.text)
            if not part.strip() or (parts and part.strip() == parts[-1].strip()):
                incomplete = True
                break
            parts.append(part)
            if response.response_metadata.get("finish_reason") not in {"length", "max_tokens"}:
                break
        return "".join(parts).strip(), usage, incomplete

    def _fit_report_context(
        self, context: dict[str, Any], make_windows: Callable[..., Any], render: Callable[[dict[str, Any]], list[BaseMessage]],
        budget: ContextBudget, citations: str,
    ) -> tuple[list[BaseMessage], Any] | None:
        """把证据窗口扩展到刚好装得下为止；仍装不下时舍弃最旧的材料，装不下任何材料则返回 None。"""
        from aiive.runtime.token_models import TokenCount

        while True:
            windows = make_windows(context["task"]["id"], context["evidence"], citations)
            citations = ""
            context["evidence"] = next(windows)
            last_fit: list[dict[str, Any]] | None = None
            while True:
                messages = render(context)
                count: TokenCount = self.counter.count_messages(
                    self.profile.full_name, convert_to_openai_messages(messages), [],
                )
                if count.safe_tokens <= budget.hard_input_limit:
                    expanded = next(windows, None)
                    if expanded is None:
                        return messages, count
                    last_fit, context["evidence"] = context["evidence"], expanded
                    continue
                windows.close()
                if last_fit is not None:
                    # Keep the proven fit, including artifacts and draft citations.
                    context["evidence"] = last_fit
                    final = render(context)
                    return final, self.counter.count_messages(
                        self.profile.full_name, convert_to_openai_messages(final), [],
                    )
                break
            if not compact_report_context(context):
                return None

    def _response_usage(self, response: AIMessage, estimated_input: int) -> dict[str, int]:
        usage = response_usage(response)
        if usage.get("total_tokens") or usage.get("prompt_tokens") or usage.get("completion_tokens"):
            usage["total_tokens"] = usage.get("total_tokens") or usage["prompt_tokens"] + usage["completion_tokens"]
            return usage
        output = convert_to_openai_messages([response])[0]
        output[PROVIDER_METADATA] = assistant_metadata(response)
        estimated_output = self.counter.count_messages(self.profile.full_name, [output], []).estimated_tokens
        return {"prompt_tokens": estimated_input, "completion_tokens": estimated_output,
                "total_tokens": estimated_input + estimated_output, "estimated_token_calls": 1}

    def _account_request_failure(self, task: AgentTask, error: Exception) -> None:
        cause: BaseException | None = error
        while cause is not None:
            # No connection was obtained. A read or write timeout leaves the request uncertain.
            if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                change_model_calls(task, -1)
                self.db.commit()
                return
            cause = cause.__cause__


def loaded_skills(db: Session, task: AgentTask) -> list[dict[str, Any]]:
    from aiive.skills.catalog import SkillService, selected_skill_ids

    service = SkillService(db)
    result = []
    for skill_id in reversed(selected_skill_ids(task)):
        definition = service.get(skill_id)
        if definition is not None:
            result.append(definition.as_dict())
    return result


def json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def attachment_reference_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """审计快照只保留附件读取的证据 ID，正文留在任务对话与证据记录中。"""
    from copy import deepcopy

    result = deepcopy(snapshot)
    reads = {item["id"] for item in result.get("actions", [])
             if item.get("capability_id") == "read_attachment"}
    for action in result.get("actions", []):
        if action.get("id") in reads:
            action["result_summary"] = {"body_omitted": True}
    for evidence in result.get("evidence", []):
        if evidence.get("action_id") in reads:
            evidence["summary"] = "[附件读取结果仅按 evidence id 引用；正文未复制到快照]"
    return result


def compact_report_context(context: dict[str, Any]) -> bool:
    """报告输入超出模型窗口时，先舍弃最旧的产物，再舍弃最旧的证据。"""
    for key in ("artifacts", "evidence", "actions"):
        items = context.get(key) or []
        if len(items) > 1:
            context[key] = items[1:]
            return True
    return False
