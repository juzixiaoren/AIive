"""Persistent Task Runtime：每次 wake 创建 AgentRun，并推进有界 Action 循环。"""
from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import func
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from aiive.core.llm_client import LLMClientError
from aiive.control.approval_service import TaskApprovalService
from aiive.control.capability_broker import CapabilityBroker, PreparedCapability
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.control.scope import TaskScope
from aiive.core.message_time import as_utc
from aiive.db.models import AgentAction, AgentRun, AgentTask, TaskArtifact, TaskEvidence
from aiive.task_runtime.agent_executor import TaskAgentExecutor
from aiive.task_runtime.budget import change_model_calls, consumed, deadline_exceeded, model_budget_issue, open_window, record_tokens
from aiive.task_runtime.errors import AgentOutputValidationError, TaskModelBudgetError, TaskNotRunnableError
from aiive.tools.tool_validation import validate_tool_params
from aiive.core.function_calling import CallValidation, correction_allowed, output_error
from aiive.task_runtime.evidence import EvidenceStore
from aiive.task_runtime.repository import TaskRepository, utcnow
from aiive.task_runtime.schemas import (
    MAX_PROGRESS_DRAFT_CHARS,
    ActionProposal,
    ActionStatus,
    RunStatus,
    TaskBudget,
    TaskReport,
    TaskStatus,
)
from aiive.task_runtime.tool_injection import (
    WORKER_RESIDENT_CAPABILITIES,
    build_tool_view,
    discovery_state,
    merge_state,
    normalize_query,
    record_definition,
    record_search,
)
from aiive.task_runtime.workspace import WorkspaceManager, local_workspace
from aiive.tools.base import outcome_is_unknown
from aiive.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


def action_outcome(result: dict[str, Any]) -> str:
    """把工具执行 payload 映射为 Action 终态语义。

    成功 / 确定性失败 / 已确认取消 / 外部副作用未知必须互斥，未确认的结果
    一律优先判为 unknown，不能被降级成成功或普通失败。
    """
    if outcome_is_unknown(result):
        return "unknown"
    if result.get("ok"):
        return "succeeded"
    error_type = str(result.get("error_type") or "")
    if error_type == "cancelled":
        return "cancelled"
    if error_type.startswith("precondition_"):
        return "invalidated"
    return "failed"


MAX_RUN_WORK_CYCLES = 8


class PersistentTaskRuntime:
    def __init__(
        self,
        db: Session,
        *,
        agent_executor: TaskAgentExecutor | None = None,
        evidence_store: EvidenceStore | None = None,
    ) -> None:
        self.db: Session = db
        self.repo: TaskRepository = TaskRepository(db)
        self.agent: TaskAgentExecutor = agent_executor or TaskAgentExecutor(db)
        self.evidence: EvidenceStore = evidence_store or EvidenceStore()
        self.active_run_id: str | None = None

    def run(self, task_id: str, *, trigger: str = "dispatch") -> dict[str, Any]:
        candidate = self.repo.get_task(task_id, for_update=True)
        pending_report = ((candidate.task_state or {}).get("pending_report")
                          if candidate is not None else None)
        task, run = self.repo.start_run(task_id, trigger="report" if pending_report else trigger)
        self.active_run_id = run.id
        self.db.commit()
        unknown = self.db.query(AgentAction.id).filter_by(task_id=task.id, status=ActionStatus.UNKNOWN.value).first()
        if unknown:
            self.repo.transition_task(task, TaskStatus.RECONCILING.value, event_type="task_reconciling",
                                      event_payload={"action_id": unknown[0]}, visibility="conversation")
            self.repo.finish_run(run, summary={"blocked": "reconciliation", "action_id": unknown[0]})
            self.repo.checkpoint(task.id, reason="execution_unknown", pending_action_refs=[unknown[0]])
            self.db.commit()
            return {"status": task.status, "task_id": task.id, "action_id": unknown[0]}
        if (task.task_state or {}).get("resume_requirements"):
            self.repo.transition_task(task, TaskStatus.BLOCKED_USER.value, event_type="migration_confirmation_required")
            self.repo.finish_run(run, summary={"blocked": "migration_confirmation_required"})
            self.repo.checkpoint(task.id, reason="migration_confirmation_required")
            self.db.commit()
            return {"task_id": task.id, "status": task.status}
        if pending_report is not None:
            return self._finish_report(task, run, pending_report)
        from aiive.worker.outbox_execution_auth import require_execution_authorization
        from aiive.worker.job_source_guard import task_sources_visible

        require_execution_authorization()
        if not task_sources_visible(self.db, task.id):
            return self._complete(task, run, status="partial", summary="任务来源已被遗忘，停止执行。",
                                  unresolved=["forget_source_blocked"])
        if {"budget_pause", "execution_pause"} & (task.task_state or {}).keys():
            task.task_state = {k: v for k, v in task.task_state.items() if k not in {"budget_pause", "execution_pause"}}
            task.wake_at = None
        locked = self.repo.get_task(task.id, for_update=True)
        if locked is None or locked.current_run_id != run.id or locked.status != TaskStatus.RUNNING.value:
            raise TaskNotRunnableError("workspace_request_owner_changed")
        WorkspaceManager(self.db).ensure(locked, run.id)
        self.db.commit()
        budget = TaskBudget.from_stored(task.budgets)

        correction_failures = int((task.task_state or {}).get("validation_failures", 0))
        completed_cycles = 0
        last_model: str | None = None
        run_tokens: dict[str, int] = {}

        from aiive.runtime.agent_core import compile_agent
        from aiive.task_runtime.agent_executor import DurableCycleState

        def prepare(_: DurableCycleState) -> dict[str, Any]:
            nonlocal ready
            if completed_cycles >= MAX_RUN_WORK_CYCLES:
                return {"next_node": "end"}
            from aiive.worker.outbox_execution_auth import require_execution_authorization
            from aiive.worker.job_source_guard import task_sources_visible

            require_execution_authorization()
            if not task_sources_visible(self.db, task.id):
                return {"next_node": "end", "outcome": self._complete(
                    task, run, status="partial", summary="任务来源已被遗忘，停止执行。",
                    unresolved=["forget_source_blocked"],
                )}
            self.db.refresh(task)
            if task.status == TaskStatus.CANCELLED.value:
                self.repo.finish_run(run, status=RunStatus.INTERRUPTED.value, error="task_cancelled")
                self.db.commit()
                return {"next_node": "end", "outcome": {"status": task.status, "task_id": task.id}}
            ready = self.repo.ready_action(task.id)
            return {"next_node": "tools" if ready is not None else "assistant"}

        def assistant(_: DurableCycleState) -> dict[str, Any]:
            nonlocal decision, last_model, run_tokens, correction_failures, available, resident, broker
            now = utcnow()
            open_window(task, now)
            issue = "deadline_exceeded" if deadline_exceeded(budget, now) else model_budget_issue(task, budget)
            if issue:
                return {"next_node": "end", "outcome": self._stop_for_budget(task, run, issue)}
            broker = CapabilityBroker(self.db)
            available = broker.available_registry(task)
            catalog = available.catalog()
            entries = {item["capability_id"]: item for item in catalog}
            resident = [entries[key] for key in WORKER_RESIDENT_CAPABILITIES if key in entries]
            change_model_calls(task, 1)
            remaining_batches = MAX_RUN_WORK_CYCLES - completed_cycles
            if budget.max_actions is not None:
                remaining_batches = min(remaining_batches, max(0, budget.max_actions - consumed(task, "actions")))
            self.repo.renew_run(run, lease_seconds=180)
            run.input_snapshot = {**(run.input_snapshot or {}), "action_batch_limit": remaining_batches}
            self.db.commit()
            try:
                decision = self.agent.decide(task, resident)
            except TaskModelBudgetError as error:
                change_model_calls(task, -1)
                if str(error) == "worker_context_budget_exceeded":
                    return {"next_node": "end", "outcome": self._pause(task, run, str(error))}
                return {"next_node": "end", "outcome": self._stop_for_budget(task, run, str(error))}
            except LLMClientError as error:
                if error.code not in {"llm_rate_limited", "llm_quota_exhausted", "llm_context_window_exceeded"}:
                    raise
                wake = (utcnow() + timedelta(seconds=error.retry_after_seconds)
                        if error.code != "llm_context_window_exceeded" and error.retry_after_seconds is not None else None)
                return {"next_node": "end", "outcome": self._pause(task, run, error.code, wake=wake)}
            except AgentOutputValidationError as error:
                last_model = error.model
                run_tokens = self._merge_usage(run_tokens, error.token_usage)
                self.repo.renew_run(run, lease_seconds=180)
                record_tokens(task, error.token_usage)
                run.token_usage = run_tokens
                run.model = last_model
                correction_failures += 1
                payload = error.payload()
                task.task_state = {**(task.task_state or {}), "validation_feedback": payload,
                                   "validation_failures": correction_failures, "validation_messages": error.feedback}
                if not correction_allowed(correction_failures):
                    return {"next_node": "end", "outcome": self._validation_failed(task, run, run_tokens, last_model)}
                self.db.commit()
                return {"next_node": "retry"}
            self.repo.renew_run(run, lease_seconds=180)
            last_model = decision.model
            run_tokens = self._merge_usage(run_tokens, decision.token_usage)
            record_tokens(task, decision.token_usage)
            run.token_usage = run_tokens
            run.model = last_model
            self.db.commit()
            require_execution_authorization()
            if not task_sources_visible(self.db, task.id):
                return {"next_node": "end", "outcome": self._complete(task, run, status="partial", summary="任务来源已被遗忘，停止执行。",
                                      unresolved=["forget_source_blocked"])}
            self.db.refresh(task)
            if task.status == TaskStatus.CANCELLED.value:
                self.repo.finish_run(run, status=RunStatus.INTERRUPTED.value, error="task_cancelled")
                self.db.commit()
                return {"next_node": "end", "outcome": {"status": task.status, "task_id": task.id}}
            recovery = {k: run.input_snapshot[k] for k in ("checkpoint_id", "after_event_sequence") if k in run.input_snapshot}
            run.input_snapshot = {
                **recovery, **decision.input_snapshot,
                "prompt_refs": decision.prompt_refs,
            }
            return {"next_node": "continue"}

        def validate(_: DurableCycleState) -> dict[str, Any]:
            nonlocal correction_failures
            proposals = decision.proposals
            proposal = proposals[0]
            progress_draft = "\n\n".join(item.progress_draft.strip() for item in proposals if item.progress_draft.strip())
            if len(proposals) > 1 or proposal.decision == "action":
                allowance = MAX_RUN_WORK_CYCLES - completed_cycles
                open_window(task, utcnow())
                if budget.max_actions is not None and len(proposals) > budget.max_actions - consumed(task, "actions"):
                    return {"next_node": "end", "outcome": self._stop_for_budget(task, run, "action_budget_exhausted")}
                errors: dict[int, dict[str, Any]] = {}
                if any(item.decision != "action" for item in proposals) or len(proposals) > allowance:
                    errors = {index: output_error("action_batch_limit_or_mixed_control", expected=f"at most {allowance} actions without a control call")
                              for index in range(len(proposals))}
                elif len(progress_draft) > MAX_PROGRESS_DRAFT_CHARS:
                    errors = {index: output_error("action_batch_progress_draft_too_long", path="progress_draft",
                                                  expected=f"at most {MAX_PROGRESS_DRAFT_CHARS} characters across the batch")
                              for index, item in enumerate(proposals) if item.progress_draft.strip()}
                else:
                    for index, item in enumerate(proposals):
                        registration = available.get(item.capability_id)
                        if registration is None:
                            continue
                        validation = validate_tool_params(registration, item.arguments)
                        if validation.ok:
                            item.arguments = validation.validated_params
                        else:
                            errors[index] = validation.error_payload(item.capability_id)
                if errors:
                    correction_failures += 1
                    payload = next(iter(errors.values()))
                    from langchain_core.messages import HumanMessage, message_to_dict

                    repair = [message_to_dict(HumanMessage(content=json.dumps(payload, ensure_ascii=False)))]
                    if decision.call_message is not None:
                        repair = CallValidation({
                            str(call["id"]): errors.get(index, {
                                "ok": False, "error_type": "batch_aborted_due_to_invalid_arguments", "retryable": True,
                                "instruction": "整批未执行，请重新提交完整调用。",
                            }) for index, call in enumerate(decision.call_message.tool_calls)
                        }).retry_turn(decision.call_message)
                    task.task_state = {**(task.task_state or {}), "validation_feedback": payload,
                                       "validation_failures": correction_failures, "validation_messages": repair}
                    if not correction_allowed(correction_failures):
                        return {"next_node": "end", "outcome": self._validation_failed(task, run, run_tokens, last_model)}
                    self.db.commit()
                    return {"next_node": "retry"}
            return {"next_node": "tools"}

        def dispatch(_: DurableCycleState) -> dict[str, Any]:
            nonlocal completed_cycles, correction_failures
            if ready is not None:
                if issue := self._action_execution_issue(task, budget):
                    return {"next_node": "end", "outcome": self._stop_for_budget(task, run, issue)}
                if ready.target_node_id and self._wait_for_desktop(task, run, ready.target_node_id):
                    return {"next_node": "end", "outcome": {"status": task.status, "task_id": task.id}}
                capacity = MAX_RUN_WORK_CYCLES - completed_cycles
                if capacity >= 2 and ready.capability_id == "read_file" and (
                    budget.max_tool_failures is None or budget.max_tool_failures - consumed(task, "tool_failures") >= 2
                ):
                    parallel = self._dispatch_independent_reads(task, run)
                    if parallel:
                        completed_cycles += parallel
                        return {"next_node": "prepare"}
                outcome = self._dispatch_ready(task, run, ready, token_usage=run_tokens, model=last_model)
                completed_cycles += 1
                if isinstance(outcome, dict):
                    return {"next_node": "end", "outcome": outcome}
                if outcome in {"blocked", "terminal"}:
                    return {"next_node": "end", "outcome": {"status": task.status, "task_id": task.id, "action_id": ready.id}}
                return {"next_node": "prepare"}

            proposals = decision.proposals
            proposal = proposals[0]
            progress_draft = "\n\n".join(item.progress_draft.strip() for item in proposals if item.progress_draft.strip())
            if progress_draft:
                task.task_state = {**(task.task_state or {}), "progress_draft": progress_draft}
            if proposal.decision == "watch":
                from aiive.task_runtime.watchers import WatcherService

                try:
                    watch = WatcherService(self.db).create_from_proposal(task, proposal.watch)
                    task.wake_at = watch.next_check_at if watch.watch_type == "time" else None
                except (ValueError, OSError, RuntimeError) as error:
                    correction_failures += 1
                    payload = output_error("invalid_watch", path="watch", expected="valid watch and authorized target")
                    payload["issues"][0]["message"] = str(error)[:500]
                    from langchain_core.messages import HumanMessage, message_to_dict
                    repair = [message_to_dict(HumanMessage(content=json.dumps(payload, ensure_ascii=False)))]
                    if decision.call_message is not None:
                        call_id = str(decision.call_message.tool_calls[0]["id"])
                        repair = CallValidation({call_id: payload}).retry_turn(decision.call_message)
                    task.task_state = {**(task.task_state or {}), "validation_feedback": payload,
                                       "validation_failures": correction_failures, "validation_messages": repair}
                    if not correction_allowed(correction_failures):
                        return {"next_node": "end", "outcome": self._validation_failed(task, run, run_tokens, last_model)}
                    self.db.commit()
                    return {"next_node": "prepare"}
            correction_failures = 0
            state = dict(task.task_state or {})
            state.pop("validation_feedback", None)
            state.pop("validation_failures", None)
            state.pop("validation_messages", None)
            decision_event: dict[str, Any] = {"decision": proposal.decision}
            if proposal.decision == "action":
                decision_event["action_count"] = len(proposals)
                decision_event["summaries"] = [item.summary for item in proposals]
                if len(proposals) == 1:
                    decision_event["summary"] = proposal.summary
            else:
                decision_event["summary"] = proposal.summary
            state["last_decision"] = (proposal.model_dump(mode="json", exclude={"progress_draft", "plan", "handoff_update"}, exclude_defaults=True)
                                      if len(proposals) == 1 else decision_event)
            task.task_state = state
            self.repo.append_event(task.id, "agent_decision", decision_event, visibility="internal", run_id=run.id)

            if proposal.decision in {"search_capabilities", "describe_capability"}:
                self._record_discovery(task, run, proposal, broker, available, resident)
                completed_cycles += 1
                return {"next_node": "prepare"}

            if proposal.decision in {"search_skills", "load_skill", "unload_skill", "update_handoff", "request_workspace", "read_handoff_message", "update_plan", "read_history", "find_sources"}:
                self._context_decision(task, run, proposal)
                completed_cycles += 1
                return {"next_node": "prepare"}

            if proposal.decision == "finish":
                from aiive.task_runtime.verification import verify_finish

                issues = verify_finish(self.db, task, proposal.verification_claims,
                                       succeeded=proposal.report_status == "succeeded")
                if issues:
                    self.repo.append_event(task.id, "verification_rejected", {"issues": issues},
                                           visibility="internal", run_id=run.id)
                    self.db.commit()
                    completed_cycles += 1
                    return {"next_node": "prepare"}
                self.repo.append_event(task.id, "verification_submitted", {
                    "claims": [item.model_dump(mode="json") for item in proposal.verification_claims],
                    "status": proposal.report_status,
                }, visibility="internal", run_id=run.id)
                return {"next_node": "end", "outcome": self._finish_report(task, run, {
                    "status": proposal.report_status,
                    "summary": proposal.summary or "任务已完成。",
                    "risks": proposal.risks,
                    "unresolved": proposal.unresolved,
                    "verification_claims": [item.model_dump(mode="json") for item in proposal.verification_claims],
                })}
            if proposal.decision == "ask_user":
                self.repo.transition_task(
                    task, TaskStatus.BLOCKED_USER.value,
                    event_type="task_blocked_user",
                    event_payload={"question": proposal.question},
                    visibility="conversation",
                )
                self.repo.finish_run(
                    run, summary={"blocked": "user", "question": proposal.question},
                    token_usage=run_tokens, model=last_model,
                )
                self.repo.checkpoint(task.id, reason="blocked_user")
                self.db.commit()
                return {"next_node": "end", "outcome": {"status": task.status, "task_id": task.id, "question": proposal.question}}
            if proposal.decision == "watch":
                self.repo.transition_task(
                    task, TaskStatus.BLOCKED_USER.value,
                    event_type="task_watching",
                    event_payload={"watch": proposal.watch},
                    visibility="conversation",
                )
                self.repo.finish_run(run, summary={"watching": proposal.watch}, token_usage=run_tokens, model=last_model)
                self.repo.checkpoint(task.id, reason="watching")
                self.db.commit()
                return {"next_node": "end", "outcome": {"status": task.status, "task_id": task.id}}

            completed_cycles += self._plan_batch(task, run, proposals, broker)
            return {"next_node": "prepare"}

        ready: AgentAction | None = None
        from aiive.task_runtime.agent_executor import AgentDecision
        decision: AgentDecision
        available: ToolRegistry
        resident: list[dict[str, Any]]
        broker: CapabilityBroker

        def boundary(state: DurableCycleState) -> dict[str, Any]:
            if state.get("next_node") == "end":
                return {"next_node": "end"}
            return prepare(state)

        graph = compile_agent(
            DurableCycleState, prepare=boundary, assistant=assistant,
            authorize=lambda state: "finalize" if state["next_node"] == "end" else state["next_node"],
            validate=validate, after_validation=lambda state: {
                "retry": "assistant", "end": "validation_abort", "tools": "tools",
            }[state["next_node"]], tools=dispatch, abort=lambda _: {}, confirm=lambda _: {},
        )
        result = graph.invoke({"next_node": "prepare"}, config={"recursion_limit": 2**31 - 1})
        if result.get("outcome") is not None:
            return result["outcome"]

        # 单 Run 的推理/执行步数耗尽，checkpoint 后以新 Run 继续。
        self.db.refresh(task)
        if task.status == TaskStatus.CANCELLED.value:
            # 已取消的任务不回到 QUEUED，也不再创建新 Run。
            self.repo.finish_run(run, status=RunStatus.INTERRUPTED.value, error="task_cancelled")
            self.db.commit()
            return {"status": task.status, "task_id": task.id}
        self.repo.finish_run(
            run, summary={"continued": True}, token_usage=run_tokens, model=last_model,
        )
        self.repo.transition_task(task, TaskStatus.QUEUED.value)
        self.repo.checkpoint(task.id, reason="run_work_cycle_limit")
        self.repo.enqueue_run(task, trigger="continue")
        self.db.commit()
        return {"status": task.status, "task_id": task.id, "continued": True}

    def _plan_batch(
        self, task: AgentTask, run: AgentRun, proposals: tuple[ActionProposal, ...], broker: CapabilityBroker,
    ) -> int:
        from aiive.task_runtime.action_failures import operation_key, previous_failure
        from aiive.task_runtime.read_repository import inherit_sources
        from aiive.tools.derived_capabilities import JsonTransformTool

        # Freeze every queued intent before a tool runs or an approval is requested.
        locked = self.repo.get_task(task.id, for_update=True)
        if locked is None or locked.status != TaskStatus.RUNNING.value or locked.current_run_id != run.id:
            self.db.rollback()
            raise TaskNotRunnableError("action_batch_owner_changed")
        task = locked
        fresh = broker.available_registry(task)
        trust = ToolTrustPolicy.load(self.db)
        seen: set[str] = set()
        blocked = 0
        for proposal in proposals:
            from aiive.control.capability_broker import PROTECTED_SOURCE_TOOLS, WORKSPACE_TOOLS

            tool = fresh.get(proposal.capability_id)
            initial_scope = TaskScope.from_brief(task.task_brief or {})
            if (tool is not None and tool.executor_kind != "desktop_node"
                    and initial_scope.allows_capability(proposal.capability_id)
                    and (not proposal.descriptor_hash or proposal.descriptor_hash == tool.safety.descriptor_hash)
                    and validate_tool_params(tool, proposal.arguments).ok
                    and proposal.capability_id in WORKSPACE_TOOLS | PROTECTED_SOURCE_TOOLS | {"run_shell", "read_text_file"}):
                paths = [value for key, value in proposal.arguments.items()
                         if key in tool.definition.path_parameters and isinstance(value, str) and value]
                WorkspaceManager(self.db).resolve_for_action(
                    task, run.id, workspace_id=proposal.workspace_id,
                    project_operation=proposal.capability_id in PROTECTED_SOURCE_TOOLS, path_arguments=paths,
                )
            prepared = broker.prepare(task, proposal.capability_id, proposal.arguments, available=fresh,
                                      trust=trust, workspace_id=proposal.workspace_id)
            registration = prepared.registration
            current_hash = registration.safety.descriptor_hash if registration else "unavailable"
            stale = bool(registration and proposal.descriptor_hash and proposal.descriptor_hash != current_hash)
            block_reason = "descriptor_changed" if stale else (
                prepared.decision.reason if prepared.decision.outcome == "block" else None
            )
            node = registration.executor_node_id if registration and registration.executor_kind == "desktop_node" else None
            workspace_id = prepared.workspace_id or proposal.workspace_id
            descriptor = proposal.descriptor_hash or current_hash
            key = operation_key(proposal.capability_id, proposal.arguments, descriptor, proposal.preconditions, node, workspace_id)
            path_parameters = registration.definition.path_parameters if registration else ()
            failure = previous_failure(self.db, task, key, prepared.workspace_arguments or proposal.arguments,
                                       block_reason, trust=trust, path_parameters=path_parameters)
            if failure and len(proposals) == 1:
                self._append_replay_block(task, run, proposal.capability_id, failure)
                blocked += 1
                continue
            duplicate = key in seen
            seen.add(key)
            action = self.repo.create_action(
                task=task, run=run, capability_id=proposal.capability_id, arguments=proposal.arguments,
                descriptor_hash=descriptor, risk_level=registration.safety.risk_level if registration else "critical",
                requires_approval=not (stale or duplicate or failure) and prepared.decision.outcome == "approval",
                preconditions=proposal.preconditions, effects=proposal.effects, target_node_id=node,
                workspace_id=workspace_id, summary=proposal.summary,
            )
            if isinstance(registration, JsonTransformTool):
                inherit_sources(self.db, "agent_action", action.id, [("capability", registration.source_id)])
            self.repo.transition_action(action, ActionStatus.VALIDATED.value)
            if duplicate or failure:
                if failure:
                    self._append_replay_block(task, run, proposal.capability_id, failure)
                reason = "duplicate_action_in_batch" if duplicate else "action_replay_blocked"
                self.repo.transition_action(action, ActionStatus.FAILED.value, error=reason,
                                            payload={"reason": reason, "outcome": reason})
                blocked += 1
            elif block_reason is not None:
                outcome = (
                    "definition_changed" if stale else
                    "execution_resource_missing" if prepared.decision.error_code == "execution_resource_missing" else
                    "capability_unavailable" if block_reason in {"unknown_capability", "capability_disabled"}
                    else "invalid_tool_arguments" if block_reason == "invalid_tool_arguments" else "policy_denied"
                )
                self._record_action_failure(task, action, outcome, block_reason,
                                            arguments=prepared.workspace_arguments, block_reason=block_reason, trust=trust,
                                            path_parameters=path_parameters)
                self.repo.transition_action(
                    action, ActionStatus.FAILED.value, error=block_reason,
                    payload={"reason": block_reason, "outcome": outcome, "error_type": outcome,
                             "error_code": prepared.decision.error_code or block_reason.partition(":")[0]},
                )
                blocked += 1
            else:
                self.repo.transition_action(action, ActionStatus.READY.value)
        self.db.commit()
        return blocked

    def _append_replay_block(self, task: AgentTask, run: AgentRun, capability_id: str, failure: dict[str, Any]) -> None:
        self.repo.append_event(task.id, "action_replay_blocked", {
            "capability_id": capability_id, "reason": failure["reason"], "outcome": failure["outcome"],
            "fingerprint": failure["fingerprint"], "action_id": failure["action_id"],
            "retry_after": failure.get("retry_after"),
        }, visibility="internal", run_id=run.id)

    def _stop_for_budget(self, task: AgentTask, run: AgentRun | None, reason: str) -> dict[str, Any]:
        renewable = reason in {
            "action_budget_exhausted", "model_call_budget_exhausted",
            "token_budget_exhausted", "tool_failure_budget_exhausted",
        } and (task.budgets or {}).get("period") == "day"
        wake = None
        if renewable:
            day = task.task_state["quota_window"]["day"]
            wake = datetime.fromisoformat(day).replace(tzinfo=timezone.utc) + timedelta(days=1)
        return self._pause(task, run, reason, wake=wake, budget_pause=True)

    def _pause(
        self, task: AgentTask, run: AgentRun | None, reason: str, *,
        wake: datetime | None = None, budget_pause: bool = False,
    ) -> dict[str, Any]:
        from aiive.task_runtime.watchers import WatcherService

        if wake:
            WatcherService(self.db).create_from_proposal(task, {"watch_type": "time", "config": {"at": wake.isoformat()}})
        payload = {"reason": reason, "wake_at": wake.isoformat() if wake else None}
        task.wake_at = wake
        key = "budget_pause" if budget_pause else "execution_pause"
        task.task_state = {**(task.task_state or {}), key: payload}
        self.repo.transition_task(task, TaskStatus.BLOCKED_USER.value, event_type=f"task_{key}d",
                                  event_payload=payload, visibility="conversation")
        if run is not None:
            self.repo.finish_run(run, summary=payload, token_usage=run.token_usage, model=run.model)
        self.repo.checkpoint(task.id, reason=reason)
        self.db.commit()
        return {"task_id": task.id, "status": task.status, **payload}

    def _record_action_failure(
        self, task: AgentTask, action: AgentAction, outcome: str, reason: str, *,
        arguments: dict[str, Any] | None = None,
        block_reason: str | None = None, result: dict[str, Any] | None = None,
        trust: ToolTrustPolicy | None = None,
        path_parameters: tuple[str, ...] = (),
    ) -> None:
        from aiive.task_runtime.action_failures import record_failure

        record_failure(self.db, task, action, outcome, reason, arguments or action.arguments, block_reason, result,
                       trust=trust, path_parameters=path_parameters)
        if outcome == "execution_failed":
            usage = dict(task.usage or {})
            usage["tool_failures"] = int(usage.get("tool_failures", 0)) + 1
            task.usage = usage

    def _context_decision(self, task: AgentTask, run: AgentRun, proposal: ActionProposal) -> None:
        from aiive.skills.catalog import SkillService, selected_skill_ids
        from aiive.task_runtime.handoff import bind_references, conversation_origin, declared_reference, find_sources, visible_message
        from aiive.task_runtime.schemas import HandoffReference

        state = dict(task.task_state or {})
        payload: dict[str, Any] = {"decision": proposal.decision}
        try:
            if proposal.decision == "update_plan":
                task.task_state = {**state, "plan": proposal.plan}
            elif proposal.decision == "search_skills":
                payload["results"] = [skill.as_dict() for skill in SkillService(self.db).search(proposal.query, proposal.limit)]
            elif proposal.decision in {"load_skill", "unload_skill"}:
                ids = selected_skill_ids(task)
                if proposal.decision == "load_skill":
                    skill = SkillService(self.db).get(proposal.skill_id)
                    if skill is None:
                        raise ValueError("skill_not_found")
                    ids = list(dict.fromkeys([*ids, skill.skill_id]))
                    if len(ids) > 6:
                        raise ValueError("loaded_skill_limit")
                    payload["skill"] = skill.as_dict()
                else:
                    ids = [key for key in ids if key != proposal.skill_id]
                task.task_state = {**state, "loaded_skill_ids": ids}
            elif proposal.decision == "read_history":
                from aiive.task_runtime.read_repository import TaskReadRepository, inherit_sources

                rows = TaskReadRepository(self.db).events(task.id, proposal.after_sequence, limit=7)
                page = rows[:6]
                inherit_sources(self.db, "agent_task", task.id, [("agent_task_event", row.id) for row in page])
                payload["events"] = [
                    {"sequence": row.sequence, "event_type": row.event_type,
                     "preview": json.dumps(row.payload or {}, ensure_ascii=False, default=str)[:500]}
                    for row in page
                ]
                payload["next_sequence"] = page[-1].sequence if len(rows) > len(page) else None
            elif proposal.decision == "find_sources":
                payload.update(find_sources(self.db, task, kind=proposal.source_kind, query=proposal.query, offset=proposal.offset))
            elif proposal.decision == "read_handoff_message":
                from aiive.forget.concurrency import acquire_forget_shared_lock
                from aiive.forget.durable_sources import persist_sources

                acquire_forget_shared_lock(self.db)

                reference = HandoffReference(kind="message", id=proposal.reference_id)
                authorized = conversation_origin(task) or declared_reference(task, "message", reference.id)
                event = visible_message(self.db, task, reference) if authorized else None
                if event is None:
                    raise ValueError("handoff_message_unavailable")
                persist_sources(self.db, "agent_task", task.id, {"event_ids": [event.id]})
                content = str(event.payload.get("content") or "")
                end = proposal.offset + 2000
                payload.update(reference_id=reference.id, content=content[proposal.offset:end],
                               next_offset=end if end < len(content) else None)
            elif proposal.decision == "update_handoff" and proposal.handoff_update:
                bind_references(self.db, task, proposal.handoff_update)
                task.task_state = {**state, "worker_handoff": proposal.handoff_update.model_dump(mode="json")}
            elif proposal.decision == "request_workspace" and proposal.workspace_request:
                current = self.repo.get_task(task.id, for_update=True)
                if current is None or current.status != TaskStatus.RUNNING.value or current.current_run_id != run.id:
                    raise TaskNotRunnableError("workspace_request_owner_changed")
                workspaces = WorkspaceManager(self.db)
                request = workspaces.register_request(current, proposal.workspace_request,
                                                      replace_id=proposal.replace_workspace_id)
                payload["workspace_request"] = request.model_dump(mode="json")
                # Recovery can provision the registered resource if this Run stops before creation.
                self.db.commit()
                current = self.repo.get_task(task.id, for_update=True)
                if current is None or current.status != TaskStatus.RUNNING.value or current.current_run_id != run.id:
                    raise TaskNotRunnableError("workspace_request_owner_changed")
                workspaces.ensure(current, run.id, request.workspace_id)
                payload["workspace"] = local_workspace(current, request.workspace_id) or None
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
            payload["error"] = str(error)[:600]
        self.repo.append_event(task.id, "worker_context", payload, visibility="internal", run_id=run.id)
        self.db.commit()

    def _finish_report(self, task: AgentTask, run: AgentRun, outcome: dict[str, Any]) -> dict[str, Any]:
        from aiive.task_runtime.read_repository import TaskReadRepository
        from aiive.worker.outbox_execution_auth import require_execution_authorization

        def renew() -> bool:
            require_execution_authorization()
            self.repo.renew_run(run, lease_seconds=180)
            self.db.refresh(task)
            return task.status != TaskStatus.CANCELLED.value

        self.db.flush()  # Persist the final execution accounting before renew_run refreshes the row.
        active = renew()
        writer = getattr(self.agent, "generate_report", None)
        summary, usage, report_incomplete = "", {}, True
        if active:
            task.task_state = {**(task.task_state or {}), "pending_report": outcome}
            self.db.commit()
            if writer:
                summary, usage, report_incomplete = writer(task, outcome, renew=renew)
            active = renew()
            if usage:
                run.token_usage = self._merge_usage(run.token_usage or {}, usage)
        if not active:
            self.repo.finish_run(run, status=RunStatus.INTERRUPTED.value, error="task_cancelled",
                                 token_usage=run.token_usage, model=run.model)
            self.db.commit()
            return {"status": task.status, "task_id": task.id}

        state = dict(task.task_state or {})
        state.pop("pending_report", None)
        task.task_state = state
        from aiive.task_runtime.schemas import VerificationClaim
        from aiive.task_runtime.verification import verification_report, verify_finish

        claims = [VerificationClaim.model_validate(item) for item in outcome.get("verification_claims") or []]
        if outcome.get("status") == "succeeded":
            issues = verify_finish(self.db, task, claims, succeeded=True)
            if issues:
                self.repo.append_event(task.id, "verification_rejected", {"issues": issues},
                                       visibility="internal", run_id=run.id)
                self.repo.finish_run(run, summary={"verification_rejected": issues}, token_usage=run.token_usage, model=run.model)
                self.repo.transition_task(task, TaskStatus.QUEUED.value)
                self.repo.enqueue_run(task, trigger="verification_changed")
                self.repo.checkpoint(task.id, reason="verification_changed")
                self.db.commit()
                return {"status": task.status, "task_id": task.id, "continued": True}
        if outcome.get("stop_reason"):
            for ready in self.repo.ready_actions(task.id):
                self.repo.transition_action(ready, ActionStatus.INVALIDATED.value, error=outcome["stop_reason"])
            if report_incomplete:
                actions = TaskReadRepository(self.db).actions(task.id)
                counts = dict(self.db.query(AgentAction.status, func.count(AgentAction.id)).filter_by(
                    task_id=task.id,
                ).group_by(AgentAction.status).all())
                completed = [f"- #{item.sequence} {item.capability_id}" for item in reversed(actions)
                             if item.status == ActionStatus.SUCCEEDED.value]
                unfinished = [f"- #{item.sequence} {item.capability_id}（{item.status}）" for item in reversed(actions)
                              if item.status != ActionStatus.SUCCEEDED.value]
                fallback = [f"### 已完成（{counts.get(ActionStatus.SUCCEEDED.value, 0)} 个动作）",
                            *(completed or ["- 暂无可列出的成功动作。"]), "### 未完成或待核实",
                            *unfinished, "- 任务目标仍待完整验收。"]
                fallback.extend(f"- 待验收：{item}" for item in (task.task_brief or {}).get("acceptance_criteria", []))
                draft = state.get("progress_draft", "")
                if draft:
                    fallback.extend(["### 保存的草稿", str(draft)])
                summary = "\n\n".join(filter(None, [summary, "\n".join(fallback)]))
            suffix = "预算已达上限终止" if outcome.get("budget_exhausted") else "任务执行已终止"
            summary = f"{summary.rstrip()}\n\n{suffix}"
        else:
            summary = "\n\n".join(filter(None, [summary, outcome["summary"]])) if report_incomplete else summary

        return self._complete(
            task, run, status=outcome["status"], summary=summary,
            unresolved=outcome.get("unresolved"), risks=outcome.get("risks"),
            model=run.model, token_usage=run.token_usage, stop_reason=outcome.get("stop_reason"),
            budget_exhausted=outcome.get("budget_exhausted"), report_usage=usage or None,
            report_incomplete=True if report_incomplete and writer else None,
            verification=verification_report(task, claims),
        )

    def _validation_failed(self, task: AgentTask, run: AgentRun, tokens: dict[str, int], model: str | None) -> dict[str, Any]:
        issues = ((task.task_state or {}).get("validation_feedback") or {}).get("issues", [])
        unresolved = ["agent_validation_exhausted", *[issue["code"] for issue in issues if "code" in issue]]
        summary = "模型输出或工具参数校验纠错已耗尽。"
        run.token_usage = tokens
        run.model = model
        return self._finish_report(task, run, {
            "status": "partial", "summary": summary, "unresolved": unresolved,
            "stop_reason": "agent_validation_exhausted",
        })

    def _record_discovery(
        self,
        task: AgentTask,
        run: AgentRun,
        proposal: ActionProposal,
        broker: CapabilityBroker,
        available: ToolRegistry,
        resident: list[dict[str, Any]],
    ) -> None:
        """处理只读的能力发现决策：不创建 Action、不调用任何工具 handler。

        发现结果只写入 task_state（id + 定义指纹），下一次组装上下文时按当前
        注册表重新解析；因此注册、卸载或定义变化会立刻反映到注入结果里。
        """
        state = dict(task.task_state or {})
        discovery = discovery_state(state)
        usage = dict(task.usage or {})
        execution = broker.registry_for(task, available=available)
        seen = dict(state.get("seen_tool_definitions") or {})

        def bound_definitions() -> dict[str, str]:
            view = build_tool_view(execution, resident, discovery, discovery_registry=available)
            return {
                item["capability_id"]: item["descriptor_hash"]
                for group in ("resident", "available", "loaded")
                for item in view[group] if "input_schema" in item
            }

        seen.update(bound_definitions())
        outcome = "observed"
        payload: dict[str, Any]
        if proposal.decision == "search_capabilities":
            namespace_ids = sorted(set(proposal.namespace_ids))
            query = normalize_query(proposal.query)
            count = int(usage.get("discovery_queries", len(discovery["queries"])))
            fingerprint = hashlib.sha256(json.dumps(
                sorted((item["capability_id"], item["descriptor_hash"], execution.get(item["capability_id"]) is not None)
                       for item in available.catalog()),
            ).encode()).hexdigest()
            searched = dict(state.get("searched_tool_queries") or {})
            key = json.dumps([query, namespace_ids], ensure_ascii=False)
            already_searched = key not in searched and any(
                normalize_query(str(item.get("query") or "")) == query
                and (item.get("namespace_ids") or []) == namespace_ids for item in discovery["queries"]
            )
            payload = {"query": query, "namespace_ids": namespace_ids}
            if searched.get(key) == fingerprint or already_searched:
                reason = "duplicate_query"
            else:
                search = broker.search_capabilities(
                    task, query, namespace_ids=namespace_ids, limit=proposal.limit, available=available,
                )
                usage["discovery_queries"] = count + 1
                searched[key] = fingerprint
                state["searched_tool_queries"] = searched
                matched = [item["capability_id"] for item in search["tools"]]
                namespaces = [item["namespace_id"] for item in search["namespaces"]]
                discovery = record_search(
                    state, query, matched, namespace_ids=namespace_ids, matched_namespace_ids=namespaces,
                    loaded=search["loaded"],
                )
                payload.update(matched=matched, matched_namespace_ids=namespaces, mode=search["mode"],
                               status=search["status"], any_in_scope=any(item["in_scope"] for item in search["tools"]))
                if search.get("experience_uses"):
                    payload["uses"] = search["experience_uses"]
                if not matched:
                    outcome, reason = "capability_unavailable", "no_search_results"
                elif not any(item["in_scope"] for item in search["tools"]):
                    outcome, reason = "policy_denied", "search_results_out_of_scope"
                else:
                    reason = "no_new_definition"
            event_type = "tool_search"
        else:
            capability_id = proposal.capability_id.strip()
            definition = broker.describe_capability(task, capability_id, available=available)
            in_scope = bool(definition and definition.get("in_scope"))
            if definition is not None and in_scope:
                discovery = record_definition(state, capability_id, definition["descriptor_hash"])
                reason = "no_new_definition"
            elif definition is not None:
                outcome, reason = "policy_denied", "capability_not_in_task_scope"
            else:
                outcome, reason = "capability_unavailable", "unknown_capability"
            payload = {
                "capability_id": capability_id,
                "found": definition is not None,
                "in_scope": in_scope,
            }
            if definition is not None and not in_scope:
                payload["summary"] = definition
            event_type = "tool_describe"
        bound = bound_definitions()
        loaded = [key for key, descriptor in bound.items() if seen.get(key) != descriptor]
        state["seen_tool_definitions"] = {**seen, **bound}
        if loaded:
            outcome, reason = "succeeded", "new_definition_loaded"
        payload.update(outcome=outcome, reason=reason, loaded=loaded)
        from aiive.experience.capture import discovery_classification

        payload["experience_classification"] = discovery_classification(self.db, event_type, payload)
        task.task_state = merge_state(state, discovery)
        usage["discovery_steps"] = int(usage.get("discovery_steps", 0)) + 1
        task.usage = usage
        self.repo.append_event(
            task.id, event_type, payload, visibility="internal", run_id=run.id,
        )
        self.db.commit()

    def _request_approval(
        self, task: AgentTask, run: AgentRun, action: AgentAction, *,
        token_usage: dict[str, int] | None = None, model: str | None = None,
    ) -> dict[str, Any]:
        action.requires_approval = True
        self.repo.transition_action(action, ActionStatus.AWAITING_APPROVAL.value)
        self.repo.transition_task(task, TaskStatus.BLOCKED_APPROVAL.value)
        self.repo.checkpoint(task.id, reason="blocked_approval", pending_action_refs=[action.id])
        approval = TaskApprovalService(self.db).create(task, action)
        self.repo.append_event(
            task.id, "task_blocked_approval",
            {
                "approval_id": approval.id, "action_id": action.id,
                "capability_id": action.capability_id, "arguments": action.arguments,
                "risk_level": action.risk_level, "preconditions": action.preconditions,
                "effects": action.effects,
            },
            visibility="conversation", run_id=run.id, action_id=action.id,
        )
        self.repo.finish_run(
            run, summary={"blocked": "approval", "approval_id": approval.id},
            token_usage=token_usage, model=model,
        )
        self.db.commit()
        return {"status": task.status, "task_id": task.id, "approval_id": approval.id, "action_id": action.id}

    def _dispatch_independent_reads(self, task: AgentTask, run: AgentRun) -> int:
        from functools import partial
        from pathlib import Path

        from aiive.tools.workspace_files import ReadFileTool
        from aiive.worker.outbox_execution_auth import execute_parallel_reads

        bind = self.db.get_bind()
        if not isinstance(bind, Engine) or bind.dialect.name != "postgresql":
            return 0
        locked = self.repo.get_task(task.id, for_update=True)
        if locked is None or locked.current_run_id != run.id or locked.status != TaskStatus.RUNNING.value:
            self.db.commit()
            return 0
        broker = CapabilityBroker(self.db)
        available = broker.available_registry(locked)
        trust = ToolTrustPolicy.load(self.db, lock_for_dispatch=True)
        selected: list[tuple[AgentAction, PreparedCapability]] = []
        paths: set[Path] = set()
        for action in self.repo.ready_actions(locked.id)[:2]:
            if action.capability_id != "read_file" or action.requires_approval or action.preconditions or action.target_node_id:
                break
            prepared = broker.prepare(locked, action.capability_id, action.arguments, available=available,
                                      trust=trust, workspace_id=action.workspace_id)
            if (type(prepared.registration) is not ReadFileTool or prepared.decision.outcome != "allow"
                    or prepared.registration.safety.descriptor_hash != action.descriptor_hash
                    or prepared.registration.safety.writes_external_world or prepared.workspace_arguments is None):
                break
            path = Path(prepared.workspace_arguments["path"]).resolve()
            if path in paths:
                break
            paths.add(path)
            selected.append((action, prepared))
        if len(selected) < 2:
            self.db.commit()
            return 0
        if deadline_exceeded(TaskBudget.from_stored(locked.budgets), utcnow()):
            self.db.commit()
            return 0
        for action, _ in selected:
            action.execution_run_id = run.id
            action.execution_token = str(uuid.uuid4())
            self.repo.transition_action(action, ActionStatus.DISPATCHED.value)
        task_id, run_id = task.id, run.id
        identities = [action.id for action, _ in selected]
        self.db.commit()

        def execute(action_id: str) -> dict[str, Any]:
            with Session(bind) as child:
                child_task = child.get(AgentTask, task_id)
                child_run = child.get(AgentRun, run_id)
                child_action = child.get(AgentAction, action_id)
                if child_task is None or child_run is None or child_action is None:
                    raise RuntimeError("task_or_action_disappeared_after_dispatch")
                if child_action.status != ActionStatus.DISPATCHED.value or child_task.current_run_id != run_id:
                    raise TaskNotRunnableError("action_dispatch_owner_changed")
                try:
                    result = CapabilityBroker(child).dispatch(child_task, child_run, child_action, trust=trust)
                except Exception:
                    logger.exception("Read-only Action %s could not return a receipt", action_id)
                    return {"ok": False, "error": "read_receipt_unavailable", "error_type": "read_receipt_unavailable"}
                # A failed read cannot leave a mutation to reconcile.
                if outcome_is_unknown(result):
                    return {"ok": False, "error": "read_receipt_unavailable", "error_type": "read_receipt_unavailable"}
                return result

        results = execute_parallel_reads([partial(execute, identity) for identity in identities])
        for (action, prepared), result in zip(selected, results, strict=True):
            self._persist_dispatch(locked, run, action, result, prepared, trust)
        return len(selected)

    def _dispatch_ready(
        self, task: AgentTask, run: AgentRun, action: AgentAction, *,
        token_usage: dict[str, int] | None = None, model: str | None = None,
    ) -> str | dict[str, Any]:
        self.repo.renew_run(run, lease_seconds=900)
        self.db.commit()
        broker = CapabilityBroker(self.db)
        # Serialize dispatch intent with cancellation using Task -> Action lock order.
        locked_task = self.repo.get_task(task.id, for_update=True)
        if locked_task is None:
            raise RuntimeError("task_missing")
        task = locked_task
        self.db.refresh(action)
        if task.status == TaskStatus.CANCELLED.value or action.status == ActionStatus.CANCELLED.value:
            self.db.commit()
            return "terminal"
        if task.current_run_id != run.id or action.status != ActionStatus.READY.value:
            raise TaskNotRunnableError("action_dispatch_owner_changed")
        # Freeze the mode at dispatch intent. The broker still rechecks tool identity and execution constraints.
        trust = ToolTrustPolicy.load(self.db, lock_for_dispatch=True)
        prepared = broker.prepare(task, action.capability_id, action.arguments or {}, trust=trust,
                                  workspace_id=action.workspace_id)
        path_parameters = prepared.registration.definition.path_parameters if prepared.registration else ()
        issues = broker.validate_preconditions(action, prepared)
        approvals = TaskApprovalService(self.db)
        pending = approvals.pending(action_id=action.id) if action.requires_approval else None
        if pending and pending.expires_at and as_utc(pending.expires_at) <= utcnow():
            issues.append("approval_expired")
        if pending and issues:
            approvals.close_at_dispatch(task, action, pending, trust=trust, error=";".join(issues))
        if issues:
            self._record_action_failure(task, action, "precondition_failed", ";".join(issues),
                                        arguments=prepared.workspace_arguments, path_parameters=path_parameters)
            self.repo.transition_action(
                action, ActionStatus.INVALIDATED.value,
                error=";".join(issues), payload={"issues": issues, "outcome": "precondition_failed"},
            )
            self.db.commit()
            return "continue"
        if (
            prepared.decision.outcome == "approval"
            and prepared.registration is not None
            and prepared.registration.safety.descriptor_hash == action.descriptor_hash
            and not broker.has_approval(action)
        ):
            return self._request_approval(task, run, action, token_usage=token_usage, model=model)
        if issue := self._action_execution_issue(task, TaskBudget.from_stored(task.budgets)):
            return self._stop_for_budget(task, run, issue)
        if pending is not None:
            error = "" if (prepared.decision.outcome == "allow" and prepared.registration is not None
                           and prepared.registration.safety.descriptor_hash == action.descriptor_hash) else "approval_invalidated"
            approvals.close_at_dispatch(task, action, pending, trust=trust, error=error)
        action.execution_run_id = run.id
        action.execution_token = str(uuid.uuid4())
        self.repo.transition_action(action, ActionStatus.DISPATCHED.value)
        self.db.commit()
        result = broker.dispatch(task, run, action, trust=trust)
        return self._persist_dispatch(task, run, action, result, prepared, trust)

    def _persist_dispatch(
        self, task: AgentTask, run: AgentRun, action: AgentAction, result: dict[str, Any],
        prepared: PreparedCapability, trust: ToolTrustPolicy,
    ) -> str:
        # Broker 会 commit/reload 边界，重新绑定实体。
        refreshed_task = self.repo.get_task(task.id, for_update=True)
        if refreshed_task is None:
            from aiive.task_runtime.read_repository import TaskContentUnavailable

            raise TaskContentUnavailable("task_unavailable_after_dispatch")
        refreshed_action = self.db.get(AgentAction, action.id)
        if refreshed_action is None:
            raise TaskNotRunnableError("action_disappeared_after_dispatch")
        self.db.refresh(refreshed_task)
        self.db.refresh(refreshed_action)
        if (refreshed_task.current_run_id != run.id or refreshed_action.execution_run_id != run.id
                or refreshed_action.status not in {ActionStatus.DISPATCHED.value, ActionStatus.RUNNING.value}):
            raise TaskNotRunnableError("action_dispatch_owner_changed")
        task = refreshed_task
        action = refreshed_action
        path_parameters = prepared.registration.definition.path_parameters if prepared.registration else ()
        outcome = action_outcome(result)
        if outcome == "invalidated" and action.status == ActionStatus.RUNNING.value:
            outcome = "failed"
        error_type = str(result.get("error_type", ""))
        if action.capability_id in {"publish_task_pr", "get_task_pr_status"} and outcome == "succeeded":
            payload = result.get("result") or {}
            state = task.task_state or {}
            publication = dict(state.get("github_publication") or {})
            if action.capability_id == "publish_task_pr" and payload.get("head"):
                publication = {"hash": (action.arguments or {}).get("workspace_hash"), "head": payload["head"]}
            elif publication and payload.get("head"):
                publication["ci"] = payload.get("ci") if payload["head"] == publication["head"] else "head_changed"
                if payload.get("state") == "closed":
                    publication["ci"] = "pull_request_closed"
                publication["next_check"] = (utcnow() + timedelta(minutes=1)).isoformat()
            task.task_state = {**state, "github_publication": publication}
        if action.capability_id in {"promote_slot", "run_selfdev_repair"} and outcome == "succeeded":
            payload = result.get("result") or {}
            promotion = payload.get("promotion") if action.capability_id == "run_selfdev_repair" else payload
            if isinstance(promotion, dict) and promotion.get("ok"):
                digest = (payload.get("workspace_hash") if action.capability_id == "run_selfdev_repair"
                          else ((task.task_state or {}).get("workspace_delivery") or {}).get("hash"))
                if digest:
                    task.task_state = {**(task.task_state or {}), "promotion_workspace_hash": digest}
        if action.capability_id == "run_selfdev_repair":
            stage = result.get("result") or result.get("details") or {}
            if stage.get("workspace_hash"):
                task.task_state = {**(task.task_state or {}), "workspace_delivery": {
                    "hash": stage["workspace_hash"], "verified": outcome == "succeeded",
                    "action_id": action.id, "workspace_id": action.workspace_id,
                }}
        if outcome == "succeeded":
            evidence = self.evidence.capture_result(
                self.db, task_id=task.id, run_id=run.id, action=action, result=result,
            )
            self.repo.transition_action(
                action, ActionStatus.SUCCEEDED.value,
                payload={"evidence_id": evidence.id, "summary": evidence.summary},
            )
            self.repo.checkpoint(task.id, reason="action_succeeded")
            self.db.commit()
            return "continue"
        if outcome == "unknown":
            if action.capability_id == "run_shell":
                self.evidence.capture_result(
                    self.db, task_id=task.id, run_id=run.id, action=action, result=result,
                    kind="tool_error",
                )
            self.repo.transition_action(
                action, ActionStatus.UNKNOWN.value,
                error=str(result.get("error", "execution_unknown")),
                payload={"outcome": "execution_unknown", "classification": "unknown", "error_type": error_type},
            )
            if task.status == TaskStatus.CANCELLED.value:
                self.repo.finish_run(
                    run, status=RunStatus.INTERRUPTED.value,
                    summary={"cancelled_with_unknown_action": action.id},
                    error="task_cancelled",
                )
                self.repo.checkpoint(
                    task.id, reason="cancelled_execution_unknown", pending_action_refs=[action.id],
                )
                self.db.commit()
                return "terminal"
            self.repo.transition_task(
                task, TaskStatus.RECONCILING.value,
                event_type="task_reconciling",
                event_payload={"action_id": action.id, "node_id": action.target_node_id},
                visibility="conversation",
            )
            self.repo.finish_run(run, summary={"blocked": "reconciliation", "action_id": action.id})
            self.repo.checkpoint(task.id, reason="execution_unknown", pending_action_refs=[action.id])
            self.db.commit()
            return "blocked"
        if outcome == "cancelled":
            self.repo.transition_action(
                action, ActionStatus.CANCELLED.value,
                error=str(result.get("error") or "execution_cancelled"),
            )
        elif outcome == "invalidated":
            self._record_action_failure(task, action, "precondition_failed", str(result.get("error", "")),
                                        arguments=prepared.workspace_arguments, result=result, path_parameters=path_parameters)
            self.repo.transition_action(
                action, ActionStatus.INVALIDATED.value,
                error=str(result.get("error", "precondition_failed")),
                payload={"outcome": "precondition_failed", "error_type": error_type},
            )
        else:
            category = {
                "unknown_tool": "capability_unavailable", "capability_disabled": "capability_unavailable",
                "policy_denied": "policy_denied", "access_denied": "policy_denied",
                "invalid_tool_arguments": "invalid_tool_arguments", "precondition_failed": "precondition_failed",
                "descriptor_changed": "definition_changed",
            }.get(error_type, "precondition_failed" if error_type.startswith("precondition_") else "execution_failed")
            self._record_action_failure(
                task, action, category, str(result.get("error", error_type)),
                arguments=prepared.workspace_arguments, result=result,
                block_reason=prepared.decision.reason if prepared.decision.outcome == "block" else None,
                trust=trust, path_parameters=path_parameters,
            )
            evidence = self.evidence.capture_result(
                self.db, task_id=task.id, run_id=run.id, action=action, result=result,
                kind="tool_error",
            )
            self.repo.transition_action(
                action, ActionStatus.FAILED.value,
                error=str(result.get("error", "execution_failed")),
                payload={
                    "evidence_id": evidence.id,
                    "error_type": error_type,
                    "outcome": category,
                    # 失败与"是否已产生外部影响"是两个独立事实，事件里都要保留。
                    "outcome_known": bool(result.get("outcome_known", True)),
                    "side_effect_started": bool(result.get("side_effect_started", False)),
                },
            )
        self.repo.checkpoint(task.id, reason="action_failed")
        self.db.commit()
        return "continue"

    def _complete(
        self,
        task: AgentTask,
        run: AgentRun | None,
        *,
        status: Literal["succeeded", "partial", "failed"],
        summary: str,
        unresolved: list[str] | None = None,
        risks: list[str] | None = None,
        model: str | None = None,
        token_usage: dict[str, int] | None = None,
        failed_run: bool = False,
        stop_reason: str | None = None,
        budget_exhausted: bool | None = None,
        report_usage: dict[str, int] | None = None,
        report_incomplete: bool | None = None,
        verification: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        task = self.db.get(AgentTask, task.id) or task
        progress = (task.task_state or {}).get("attachment_processing") or {}
        images = (task.task_state or {}).get("attachment_image_receipts") or {}
        required = (task.task_state or {}).get("required_attachment_ids", [])
        if status == "succeeded" and any(
            aid not in images and (
                not isinstance(progress.get(aid), dict)
                or int(progress[aid].get("total_chunks", 0)) <= 0
                or progress[aid].get("next_chunk_index") != progress[aid].get("total_chunks")
                or progress[aid].get("processed_chunk_count") != progress[aid].get("total_chunks")
            )
            for aid in required
        ):
            status = "partial"
            summary = "附件全文处理尚未完成。" + summary
            unresolved = [*(unresolved or []), "attachment_processing_incomplete"]
        verified_promotion = None
        if status == "succeeded" and run is not None:
            from aiive.supervisor.promotion_status import promotion_status
            from aiive.task_runtime.watchers import WatcherService

            latest = self.db.query(AgentAction).filter(
                AgentAction.task_id == task.id, AgentAction.capability_id.in_(["promote_slot", "run_selfdev_repair"]),
                AgentAction.status == ActionStatus.SUCCEEDED.value,
            ).order_by(AgentAction.sequence.desc()).first()
            deployment = (latest.result_summary or {}) if latest else {}
            request = deployment.get("promotion_request_id")
            if deployment.get("deployment_confirmation_required"):
                status = "partial"
                summary = "发布槽位已切换，当前服务运行版本待确认。"
                unresolved = [*(unresolved or []), "active_process_requires_verification"]
            if isinstance(request, str) and latest is not None:
                promotion = promotion_status(request)
                if promotion in {"requested", "observing"}:
                    started = latest.completed_at or utcnow()
                    if started.tzinfo is None:
                        started = started.replace(tzinfo=timezone.utc)
                    deadline = started + timedelta(minutes=20)
                    if utcnow() < deadline:
                        WatcherService(self.db).wait_for_promotion(task, request, deadline)
                        self.repo.transition_task(task, TaskStatus.BLOCKED_USER.value, event_type="task_watching",
                                                  event_payload={"reason": "awaiting_promotion_result"}, visibility="conversation")
                        self.repo.finish_run(run, summary={"blocked": "promotion", "request_id": request},
                                             token_usage=token_usage, model=model)
                        self.repo.checkpoint(task.id, reason="awaiting_promotion_result")
                        self.db.commit()
                        return {"status": task.status, "task_id": task.id, "promotion": promotion}
                if promotion == "promoted":
                    verified_promotion = latest.id
                else:
                    status = "partial"
                    summary = {
                        "rolled_back": "部署已回滚。",
                        "failed": "部署未完成。",
                    }.get(promotion, "修复结果已保留，部署结果仍待确认。")
                    unresolved = [*(unresolved or []), f"promotion_{promotion}"]
        if run is not None and task.status == TaskStatus.QUEUED.value:
            self.repo.transition_task(task, TaskStatus.DISPATCHING.value)
            self.repo.transition_task(task, TaskStatus.RUNNING.value)
        evidence_ids = [row[0] for row in self.db.query(TaskEvidence.id).filter(TaskEvidence.task_id == task.id).all()]
        artifact_ids = [row[0] for row in self.db.query(TaskArtifact.id).filter(TaskArtifact.task_id == task.id).all()]
        succeeded = self.db.query(AgentAction).filter(
            AgentAction.task_id == task.id, AgentAction.status == ActionStatus.SUCCEEDED.value,
        ).count()
        report = TaskReport(
            status=status,
            summary=summary,
            completed_actions=succeeded,
            evidence_refs=evidence_ids,
            artifact_refs=artifact_ids,
            risks=list(dict.fromkeys(risks or [])),
            unresolved=list(dict.fromkeys(unresolved or [])),
            stop_reason=stop_reason,
            budget_exhausted=budget_exhausted,
            report_usage=report_usage,
            report_incomplete=report_incomplete,
            verification=verification or [],
        ).model_dump(mode="json", exclude_none=True)
        self.repo.transition_task(task, TaskStatus.VERIFYING.value)
        final_status = {
            "succeeded": TaskStatus.SUCCEEDED.value,
            "partial": TaskStatus.PARTIAL.value,
            "failed": TaskStatus.FAILED.value,
        }[status]
        self.repo.transition_task(
            task, final_status, report=report,
            event_type="task_completed",
            event_payload=report,
            visibility="conversation",
        )
        if run is not None:
            self.repo.finish_run(
                run,
                status=RunStatus.FAILED.value if status == "failed" or failed_run else RunStatus.COMPLETED.value,
                summary=report,
                token_usage=token_usage,
                model=model,
                error=summary if status == "failed" or failed_run else None,
            )
        if status == "succeeded" and verification:
            from aiive.task_runtime.verification import task_contract

            required = {c.id for c in task_contract(task).criteria if c.required}
            objective = {c["criterion_id"] for c in verification if c.get("refs") and c["method"] != "agent_judgment"}
            if required and required <= objective:
                self.repo.append_event(task.id, "task_outcome_verified", {
                    "method": "objective_acceptance", "criteria": sorted(required),
                }, run_id=run.id if run else None, visibility="internal")
        if status == "succeeded" and verified_promotion is not None:
            self.repo.append_event(
                task.id, "task_outcome_verified", {"method": "confirmed_promotion"},
                action_id=verified_promotion, run_id=run.id if run else None, visibility="internal",
            )
        self.repo.checkpoint(task.id, reason=f"completed_{status}")
        from aiive.experience.capture import enqueue_capture

        enqueue_capture(self.db, task=task, trace_id=task.id)
        self.db.commit()
        return {"status": task.status, "task_id": task.id, "report": report}

    @staticmethod
    def _merge_usage(left: dict[str, int], right: dict[str, int]) -> dict[str, int]:
        merged = dict(left)
        for key, value in right.items():
            merged[key] = int(merged.get(key, 0)) + int(value or 0)
        return merged

    @staticmethod
    def _action_execution_issue(task: AgentTask, budget: TaskBudget) -> str | None:
        now = utcnow()
        open_window(task, now)
        if deadline_exceeded(budget, now):
            return "deadline_exceeded"
        if budget.max_tool_failures is not None and consumed(task, "tool_failures") >= budget.max_tool_failures:
            return "tool_failure_budget_exhausted"
        return None

    def _wait_for_desktop(self, task: AgentTask, run: AgentRun, node_id: str) -> bool:
        from aiive.db.models import DesktopNode
        from aiive.desktop.connection_manager import desktop_connection_manager

        if node_id and desktop_connection_manager.is_connected(node_id):
            return False
        # Serialize the blocked transition with the hello transaction that wakes this node's tasks.
        self.db.query(DesktopNode.id).filter_by(id=node_id).with_for_update().first()
        if node_id and desktop_connection_manager.is_connected(node_id):
            return False
        self.repo.transition_task(task, TaskStatus.BLOCKED_NODE.value, event_type="task_blocked_node",
                                  event_payload={"node_id": node_id})
        self.repo.finish_run(run, summary={"waiting_for_node": node_id})
        self.repo.checkpoint(task.id, reason="waiting_for_node")
        self.db.commit()
        return True
