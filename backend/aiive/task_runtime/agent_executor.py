"""一次 Worker 模型调用：稳定前缀 + 持久化对话 + 原生工具定义；不直接执行 capability。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from typing_extensions import TypedDict

import httpx
from langchain_core.messages import AIMessage, BaseMessage, convert_to_openai_messages
from langchain_core.runnables import Runnable
from sqlalchemy.orm import Session

from aiive.core.assistant_protocol import PROVIDER_METADATA, assistant_metadata
from aiive.core.deepseek_chat import AIiveChatDeepSeek
from aiive.core.function_calling import build_chat_model, response_usage
from aiive.core.llm_client import LLMClient, default_llm_client, normalize_llm_error
from aiive.db.models import AgentTask
from aiive.runtime.agent_core import model_decision
from aiive.runtime.context_budget import ContextBudget
from aiive.runtime.token_counter import LiteLLMTokenCounter
from aiive.runtime.token_models import ModelProfile
from aiive.task_runtime.context_engine import ContextEngine
from aiive.task_runtime.context_trace import WorkerContextTrace
from aiive.task_runtime.conversation import provider_wire_messages
from aiive.task_runtime.usage import change_model_calls, record_tokens
from aiive.tools.registry import ToolRegistry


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
        provider = getattr(self.llm, "provider", None)
        self.profile: ModelProfile = (ModelProfile.from_config(provider, self.llm.default_model)
                                      if provider else ModelProfile.configured(self.llm.default_model))
        self.counter: LiteLLMTokenCounter = LiteLLMTokenCounter(profile=self.profile)

    def decide(
        self, task: AgentTask, tools: list[dict[str, Any]], *,
        execution: ToolRegistry | None = None, available: ToolRegistry | None = None,
    ) -> AgentDecision:
        trace = WorkerContextTrace(task.id, task.current_run_id, getattr(self.llm, "api_key", ""))
        with trace.capture():
            return self._decide(task, tools, execution, available, trace)

    def _decide(
        self, task: AgentTask, tools: list[dict[str, Any]], execution: ToolRegistry | None,
        available: ToolRegistry | None, trace: WorkerContextTrace,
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
        context = engine.build(
            task, execution=execution or ToolRegistry(), available=available or ToolRegistry(), tools=tools,
        )
        budget = ContextBudget.worker()
        store = ConversationStore(TaskRepository(self.db), task)
        prefix, snapshot, events = context.prefix, context.snapshot, context.events
        prompt_refs, experience = context.prompt_refs, context.experience
        model: Any = self.chat_model
        if model is None:
            model = build_chat_model(self.llm, http_client=trace.client) if trace.client else build_chat_model(self.llm)
        trace.metadata.update(
            prompt_refs=prompt_refs, window=budget.model_context_window, hard_input_limit=budget.hard_input_limit,
            compression_trigger=budget.worker_compaction_trigger,
        )

        def count(current: list[BaseMessage], with_tools: bool):
            return self.counter.count_messages(
                self.profile.full_name, self.wire_messages([*current, snapshot] if with_tools else current), tools if with_tools else [],
            )

        def summarize(current: list[BaseMessage], output_limit: int, estimated_input: int):
            trace.metadata.update(phase="compaction", input_budget_used=estimated_input,
                                  projected_messages=len(current), attempt=None, call=None, through_sequence=None)
            # A private model copy keeps thinking enabled for normal decisions.
            summarizer = (model.model_copy(update={"thinking_mode": "disabled"})
                          if isinstance(model, AIiveChatDeepSeek) else model)
            response = summarizer.invoke(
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
            if trace.client is not None:
                trace.metadata.update(
                    phase="decision", history_messages=len(messages) - len(prefix), attempt=attempt + 1, call=(task.usage or {}).get("model_calls"),
                    input_budget_used=input_count.safe_tokens, projected_messages=len(messages) + 1,
                    through_sequence=events[-1].sequence if events else 0,
                )
            self.db.commit()
            try:
                response = model_decision(
                    bound, provider_wire_messages([*messages, snapshot]),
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
        usage["model_latency_ms"] = round(response.response_metadata.get("aiive_latency_ms", 0))
        usage["peak_input_tokens"] = usage["prompt_tokens"]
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
