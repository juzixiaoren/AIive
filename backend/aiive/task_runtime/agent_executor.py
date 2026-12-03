"""一次有界 Worker LLM 决策；不直接执行 capability。"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable

from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from typing_extensions import TypedDict

import httpx
from pydantic import ValidationError
from langchain_core.messages import AIMessage, convert_to_messages, convert_to_openai_messages, messages_from_dict
from langchain_core.runnables import Runnable
from aiive.core.assistant_protocol import LEGACY_FALLBACK, PROVIDER_METADATA, assistant_metadata
from aiive.core.deepseek_chat import AIiveChatDeepSeek
from aiive.core.function_calling import build_chat_model, validate_calls, response_usage
from aiive.task_runtime.function_decisions import WorkerFunctions

logger = logging.getLogger(__name__)
from aiive.task_runtime.errors import AgentOutputValidationError, TaskModelBudgetError
from aiive.runtime.agent_core import model_decision
from aiive.runtime.context_budget import ContextBudget
from aiive.runtime.token_counter import LiteLLMTokenCounter
from aiive.runtime.token_models import ModelProfile
from sqlalchemy.orm import Session

from aiive.core.llm_client import LLMClient, default_llm_client, normalize_llm_error
from aiive.db.models import AgentTask
from aiive.task_runtime.context_assembler import TaskContextAssembler
from aiive.task_runtime.budget import (
    change_model_calls, deadline_exceeded, model_budget_issue, model_cost, open_window, record_tokens, tokens_remaining,
)
from aiive.task_runtime.repository import utcnow
from aiive.task_runtime.schemas import ActionProposal, TaskBudget


class DurableCycleState(TypedDict, total=False):
    next_node: str
    outcome: dict[str, Any]


@dataclass(frozen=True)
class AgentDecision:
    """One model response, with proposals in provider order."""

    proposal: ActionProposal
    model: str
    token_usage: dict[str, int]
    input_snapshot: dict[str, Any]
    prompt_refs: list[str]
    call_message: AIMessage | None = None
    additional_proposals: tuple[ActionProposal, ...] = ()

    @property
    def proposals(self) -> tuple[ActionProposal, ...]:
        return (self.proposal, *self.additional_proposals)


class TaskAgentExecutor:
    def __init__(self, db: Session, llm_client: LLMClient | None = None, *, chat_model: Runnable[Any, AIMessage] | None = None):
        self.db: Session = db
        self.llm: LLMClient = llm_client or default_llm_client()
        self.chat_model: Any = chat_model
        self.profile: ModelProfile = ModelProfile.from_config("deepseek", self.llm.default_model)
        self.counter: LiteLLMTokenCounter = LiteLLMTokenCounter(profile=self.profile)

    def decide(self, task: AgentTask, capabilities: list[dict[str, Any]]) -> AgentDecision:
        from aiive.forget.concurrency import forget_revision
        from aiive.task_runtime.read_repository import TaskReadRepository, TaskContentUnavailable, inherit_sources
        task_id = task.id
        revision = forget_revision(self.db)
        assembler = TaskContextAssembler(self.db)
        snapshot = assembler.snapshot(task, capabilities)
        functions = WorkerFunctions(snapshot["tools"])
        definitions = functions.definitions()
        feedback = messages_from_dict((task.task_state or {}).get("validation_messages") or [])
        budget = ContextBudget.default()
        task_budget = TaskBudget.from_stored(task.budgets)
        remaining = tokens_remaining(task, task_budget)
        minimum_output = min(budget.reserved_output_tokens, self.profile.min_output_tokens)
        while True:
            messages, prompt_refs = assembler.render(snapshot)
            call_messages = [*convert_to_messages(messages), *feedback]
            budget_messages = convert_to_openai_messages(call_messages)
            # Conversion for counting strips LangChain metadata. The bounded repair
            # exchange has one wire message per Assistant/ToolMessage.
            for source, wire in zip(reversed(feedback), reversed(budget_messages)):
                if isinstance(source, AIMessage):
                    wire[PROVIDER_METADATA] = assistant_metadata(source)
            input_count = self.counter.count_messages(self.profile.full_name, budget_messages, definitions)
            size = input_count.safe_tokens
            fits_context = size <= budget.hard_input_limit
            if fits_context and (remaining is None or remaining >= size + minimum_output):
                break
            if not _compact_history(snapshot):
                if not fits_context:
                    raise TaskModelBudgetError("worker_context_budget_exceeded")
                raise TaskModelBudgetError("token_budget_exhausted")
        max_output = budget.reserved_output_tokens
        if remaining is not None:
            max_output = min(max_output, remaining - size)
        parents = [(kind, item["id"]) for key, kind in (
            ("actions", "agent_action"), ("evidence", "task_evidence"),
            ("artifacts", "task_artifact"), ("signals", "agent_task_event")) for item in snapshot.get(key, [])]
        from aiive.tools.derived_capabilities import transform_parents
        parents.extend(transform_parents(self.db, functions.capabilities.values()))
        # Subsequent model decisions/state are derived from this exact input.
        inherit_sources(self.db, "agent_task", task_id, parents + [("goal_plan", task_id)])
        if task.current_run_id:
            inherit_sources(self.db, "agent_run", task.current_run_id, [("agent_task", task_id)])
        from aiive.experience.retrieval import context_uses
        from aiive.experience.insights import source_payload
        from aiive.forget.durable_sources import persist_sources

        uses = context_uses(snapshot.get("experience", []))
        uses.extend({"id": skill["skill_id"], "version": skill["version"], "kind": "skill", "builtin": skill["builtin"]}
                    for skill in snapshot.get("skills", []) if skill["status"] == "ready")
        if uses:
            refs = source_payload(self.db, uses)
            persist_sources(self.db, "agent_task", task_id, {
                "source_turn_record_id": refs.get("turn_record", []),
                "source_event_ids": refs.get("event", []),
                "memory_ids": refs.get("memory_record", []),
            })
        self.db.flush()
        # Task Context 读取完成后立即结束读事务；远程 LLM 调用期间不占数据库事务。
        self.db.commit()
        if forget_revision(self.db) != revision or not TaskReadRepository(self.db).task_visible(task):
            change_model_calls(task, -1)
            self.db.commit()
            raise TaskContentUnavailable("task_context_source_changed")
        model = self.chat_model if self.chat_model is not None else build_chat_model(self.llm)
        if deadline_exceeded(task_budget, utcnow()):
            raise TaskModelBudgetError("deadline_exceeded")
        max_output = _affordable_output(task, size, max_output, minimum_output)
        output_limit: dict[str, Any] = {"max_tokens": max_output}
        if isinstance(model, AIiveChatDeepSeek) and any(
            msg.response_metadata.get("thinking_mode") == LEGACY_FALLBACK for msg in feedback
        ):
            output_limit["legacy_thinking_fallback"] = True
        bound = model.bind_tools(definitions, tool_choice="auto", parallel_tool_calls=True, **output_limit)
        reservation = _reserve_model_cost(task, size, max_output)
        self.db.commit()
        try:
            response = model_decision(
                bound, call_messages, config={"metadata": {"task_id": task_id}, "run_name": "task_decision"},
            )
        except TaskContentUnavailable:
            raise
        except Exception as error:
            self._account_request_failure(task, reservation, error)
            raise normalize_llm_error(error, trace_id=task_id) from error
        usage = self._response_usage(response, input_count.estimated_tokens)
        _settle_model_cost(task, reservation, usage)
        if forget_revision(self.db) != revision or not TaskReadRepository(self.db).task_visible(task):
            record_tokens(task, usage)
            self.db.commit()
            raise TaskContentUnavailable("task_context_source_changed")
        if uses:
            from aiive.task_runtime.repository import TaskRepository

            TaskRepository(self.db).append_event(
                task_id, "experience_used", {"uses": uses},
                run_id=task.current_run_id, visibility="internal",
            )
        snapshot.pop("experience", None)
        snapshot["experience_uses"] = uses
        actual_model = str(response.response_metadata.get("model_name") or self.llm.default_model)
        from aiive.core.function_calling import CallValidation, output_error

        calls = response.tool_calls
        validation = validate_calls(response, functions.registry)
        control_mixed = len(calls) > 1 and any(call["name"] not in functions.capabilities for call in calls)
        if not calls or control_mixed or len(calls) > 32:
            count = output_error("tool_call_count", expected="one control or up to 32 action proposals", received=str(len(calls)))
            validation = CallValidation({
                str(call["id"]): {**count, "issues": [*count["issues"], *validation.errors.get(str(call["id"]), {}).get("issues", [])]}
                for call in calls
            } or {"$": count})
        proposals: list[ActionProposal] = []
        if validation.ok:
            for call in calls:
                try:
                    proposals.append(functions.proposal(call["name"], call["args"]))
                except ValidationError as error:
                    payload = output_error("decision_payload")
                    payload["issues"] = [{"path": ".".join(map(str, item["loc"])) or "$", "code": item["type"],
                        "message": item["msg"][:240], "expected": "valid decision fields",
                        "received": type(item.get("input")).__name__} for item in error.errors(include_url=False)]
                    validation.errors[str(call["id"])] = payload
        if not validation.ok:
            for call in calls:
                payload = validation.errors.setdefault(str(call["id"]), {
                    "ok": False, "error_type": "batch_aborted_due_to_invalid_arguments", "retryable": True,
                    "instruction": "整批未执行，请重新提交完整调用。",
                })
                if call["name"] in functions.capabilities:
                    payload["capability_id"] = functions.capabilities[call["name"]]
            payload = next(iter(validation.errors.values()))
            raise AgentOutputValidationError(payload.get("issues", []), token_usage=usage, model=actual_model,
                                             payload=payload, feedback=validation.retry_turn(response))
        audit = [{"id": call["id"], "name": call["name"], "capability_id": proposal.capability_id}
                 for call, proposal in zip(calls, proposals, strict=True)]
        snapshot["model_tool_call"] = audit[0]
        snapshot["model_tool_calls"] = audit
        return AgentDecision(proposal=proposals[0], additional_proposals=tuple(proposals[1:]),
                             model=actual_model, token_usage=usage,
                             input_snapshot=attachment_reference_snapshot(snapshot), prompt_refs=prompt_refs, call_message=response)

    def generate_report(
        self, task: AgentTask, outcome: dict[str, Any], *, renew: Callable[[], bool],
    ) -> tuple[str, dict[str, int], bool]:
        """Write the deliverable with the remaining model budget."""
        from langchain_core.messages import HumanMessage
        from langchain_core.runnables import RunnableConfig
        from aiive.forget.concurrency import forget_revision
        from aiive.prompts import get_prompt_registry
        from aiive.task_runtime.read_repository import TaskReadRepository, TaskContentUnavailable, inherit_sources

        task_id = task.id
        task_budget = TaskBudget.from_stored(task.budgets)
        now = utcnow()
        open_window(task, now)
        if deadline_exceeded(task_budget, now) or model_budget_issue(task, task_budget):
            return "", {}, True
        revision = forget_revision(self.db)
        reader = TaskReadRepository(self.db)
        assembler = TaskContextAssembler(self.db)
        snapshot = assembler.snapshot(task, [], reporting=True)
        snapshot.pop("tools")
        snapshot["task"]["state"].pop("pending_report", None)
        snapshot["task"]["state"].pop("progress_draft", None)
        snapshot["outcome"] = outcome
        snapshot["progress_draft"] = (task.task_state or {}).get("progress_draft", "")
        recent = snapshot["evidence"]
        observed_actions = {item["action_id"] for item in recent}
        for action in snapshot["actions"]:
            if action["id"] in observed_actions:
                action.pop("result_summary", None)
        draft = snapshot["progress_draft"]
        windows = reader.report_evidence_windows(task_id, recent, draft if isinstance(draft, str) else "")
        snapshot["evidence"] = next(windows)
        prompts = get_prompt_registry()
        budget = ContextBudget.default()
        model = self.chat_model if self.chat_model is not None else build_chat_model(self.llm)
        config: RunnableConfig = {"metadata": {"task_id": task_id}, "run_name": "task_report"}
        parts: list[str] = []
        usage: dict[str, int] = {}
        incomplete = False
        last_fit = None
        while True:
            now = utcnow()
            open_window(task, now)
            if deadline_exceeded(task_budget, now) or model_budget_issue(task, task_budget):
                return "".join(parts), usage, True
            remaining = tokens_remaining(task, task_budget)
            minimum_output = min(budget.reserved_output_tokens, self.profile.min_output_tokens)
            while True:
                prompt = prompts.render("task_runtime.task_report", task_context=json.dumps(snapshot, ensure_ascii=False, default=str))
                messages = [HumanMessage(content=prompt.content)]
                if parts:
                    messages += [AIMessage(content=parts[-1][-4000:]), HumanMessage(
                        content="上一段因模型输出窗口中断。请紧接上一段继续正文，避免重复已生成内容。",
                    )]
                input_count = self.counter.count_messages(self.profile.full_name, convert_to_openai_messages(messages), [])
                size = input_count.safe_tokens
                fits = size <= budget.hard_input_limit and (remaining is None or remaining >= size + minimum_output)
                if fits and task_budget.max_cost_usd is not None:
                    try:
                        _affordable_output(task, size, minimum_output, minimum_output)
                    except TaskModelBudgetError as error:
                        if str(error) == "cost_pricing_unavailable":
                            return "".join(parts), usage, True
                        fits = False
                if fits:
                    expanded = next(windows, None)
                    if expanded is None:
                        last_fit = None
                        break
                    last_fit = snapshot["evidence"]
                    snapshot["evidence"] = expanded
                    continue
                windows.close()
                if last_fit is not None:
                    # Keep the proven fit, including artifacts and draft citations.
                    snapshot["evidence"], last_fit = last_fit, None
                    continue
                if not _compact_history(snapshot):
                    return "".join(parts), usage, True
            if not renew():
                return "".join(parts), usage, True
            if forget_revision(self.db) != revision or not reader.task_visible(task):
                raise TaskContentUnavailable("task_report_source_changed")
            parents = [(kind, item["id"]) for key, kind in (
                ("actions", "agent_action"), ("evidence", "task_evidence"),
                ("artifacts", "task_artifact"), ("signals", "agent_task_event"),
            ) for item in snapshot[key]]
            inherit_sources(self.db, "agent_task", task_id, parents + [("goal_plan", task_id)])
            now = utcnow()
            open_window(task, now)
            if deadline_exceeded(task_budget, now) or model_budget_issue(task, task_budget):
                return "".join(parts), usage, True
            remaining = tokens_remaining(task, task_budget)
            max_output = budget.reserved_output_tokens if remaining is None else min(budget.reserved_output_tokens, remaining - size)
            if max_output < minimum_output:
                return "".join(parts), usage, True
            try:
                max_output = _affordable_output(task, size, max_output, minimum_output)
                reservation = _reserve_model_cost(task, size, max_output)
            except TaskModelBudgetError:
                return "".join(parts), usage, True
            change_model_calls(task, 1)
            self.db.commit()
            try:
                response = model.invoke(messages, config=config, max_tokens=max_output)
            except Exception as error:
                self._account_request_failure(task, reservation, error)
                logger.warning("Task report model failed: task_id=%s", task_id, exc_info=True)
                incomplete = True
                break
            call_usage = self._response_usage(response, input_count.estimated_tokens)
            _settle_model_cost(task, reservation, call_usage)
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

    def _account_request_failure(
        self, task: AgentTask, reservation: tuple[float, float, float] | None, error: Exception,
    ) -> None:
        cause: BaseException | None = error
        while cause is not None:
            if isinstance(cause, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                # No connection was obtained. A read or write timeout leaves the request uncertain.
                _settle_model_cost(task, reservation, {"prompt_tokens": 0, "completion_tokens": 0})
                change_model_calls(task, -1)
                self.db.commit()
                return
            cause = cause.__cause__


def _compact_history(snapshot: dict[str, Any]) -> bool:
    # Experience is ranked best first. History below is ordered oldest first.
    if snapshot.get("experience"):
        snapshot["experience"].pop()
        return True
    for key, minimum in (("artifacts", 0), ("evidence", 1), ("actions", 1), ("signals", 1)):
        items = snapshot.get(key, [])
        removable = [
            item for item in (items[:-minimum] if minimum else items)
            if key != "actions" or item["status"] in {"succeeded", "failed", "cancelled", "invalidated"}
        ]
        if key == "evidence" and (draft := snapshot.get("progress_draft")) and isinstance(draft, str):
            # Prefer cited findings over unrelated rows when recent history fills the report.
            removable = [item for item in removable if item["id"] not in draft] or removable
        if removable:
            removed = {item["id"] for item in removable[:max(1, len(removable) // 2)]}
            snapshot[key] = [item for item in items if item["id"] not in removed]
            return True
    return False


def _affordable_output(task: AgentTask, input_tokens: int, output_tokens: int, minimum_output: int) -> int:
    from aiive.config import settings

    ceiling = (task.budgets or {}).get("max_cost_usd")
    if ceiling is None:
        return output_tokens
    input_rate = settings.aiive_worker_input_usd_per_million
    output_rate = settings.aiive_worker_output_usd_per_million
    if input_rate is None or output_rate is None:
        raise TaskModelBudgetError("cost_pricing_unavailable")
    cost, reserved = model_cost(task)
    available = (Decimal(str(ceiling)) - Decimal(str(cost)) - Decimal(str(reserved))) * 1_000_000
    available -= input_tokens * Decimal(str(input_rate))
    output_rate_decimal = Decimal(str(output_rate))
    if available < minimum_output * output_rate_decimal:
        raise TaskModelBudgetError("cost_budget_exhausted")
    if available >= output_tokens * output_rate_decimal:
        return output_tokens
    return int(available // output_rate_decimal)


def _reserve_model_cost(task: AgentTask, input_tokens: int, output_tokens: int) -> tuple[float, float, float] | None:
    from aiive.config import settings

    _affordable_output(task, input_tokens, output_tokens, output_tokens)
    input_rate = settings.aiive_worker_input_usd_per_million
    output_rate = settings.aiive_worker_output_usd_per_million
    if input_rate is None or output_rate is None:
        return None
    cost, reserved = model_cost(task)
    reserve = (input_tokens * input_rate + output_tokens * output_rate) / 1_000_000
    task.usage = {**(task.usage or {}), "cost_usd": cost, "cost_basis": "token_pricing",
                  "cost_reserved_usd": reserved + reserve}
    return input_rate, output_rate, reserve


def _settle_model_cost(
    task: AgentTask, reservation: tuple[float, float, float] | None, usage: dict[str, int],
) -> None:
    if reservation is None:
        return
    input_rate, output_rate, reserve = reservation
    cost, reserved = model_cost(task)
    actual = (usage["prompt_tokens"] * input_rate + usage["completion_tokens"] * output_rate) / 1_000_000
    task.usage = {**(task.usage or {}), "cost_usd": cost + actual,
                  "cost_reserved_usd": max(0.0, reserved - reserve)}


def attachment_reference_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Audit snapshots keep evidence IDs; transient Worker messages keep the page."""
    from copy import deepcopy
    result = deepcopy(snapshot)
    reads = {a["id"] for a in result.get("actions", []) if a.get("capability_id") == "read_attachment"}
    for action in result.get("actions", []):
        if action.get("id") in reads:
            action["result_summary"] = {"body_omitted": True}
    for evidence in result.get("evidence", []):
        if evidence.get("action_id") in reads:
            evidence["summary"] = "[附件读取结果仅按 evidence id 引用；正文未复制到快照]"
    return result
