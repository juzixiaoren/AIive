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

from aiive.control.approval_service import TaskApprovalService
from aiive.control.capability_broker import CapabilityBroker, PreparedCapability
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.db.models import AgentAction, AgentRun, AgentTask, TaskArtifact, TaskEvidence
from aiive.task_runtime.agent_executor import TaskAgentExecutor
from aiive.task_runtime.errors import AgentOutputValidationError, TaskModelBudgetError, TaskNotRunnableError
from aiive.tools.tool_validation import validate_tool_params
from aiive.core.function_calling import CallValidation, correction_allowed, output_error
from aiive.task_runtime.evidence import EvidenceStore
from aiive.task_runtime.goal_service import GoalService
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
from aiive.control.scope import TaskScope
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
        pending_report = None
        initial_budget_issue = None
        if candidate is not None and candidate.status == TaskStatus.QUEUED.value:
            budget = TaskBudget.from_stored(candidate.budgets)
            pending_report = (candidate.task_state or {}).get("pending_report")
            if budget.max_runs is not None and int((candidate.usage or {}).get("runs", 0)) >= budget.max_runs:
                initial_budget_issue = "run_budget_exhausted"
            else:
                initial_budget_issue = self._budget_issue(
                    candidate, budget, before_model=self.repo.ready_action(candidate.id) is None,
                )
        report_only = pending_report is not None or initial_budget_issue is not None
        task, run = self.repo.start_run(
            task_id, trigger="report" if report_only else trigger, count_toward_budget=not report_only,
        )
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
        if pending_report is not None:
            return self._finish_report(task, run, pending_report)
        if initial_budget_issue:
            return self._stop_for_budget(task, run, initial_budget_issue)
        from aiive.worker.outbox_execution_auth import require_execution_authorization
        from aiive.worker.job_source_guard import task_sources_visible

        require_execution_authorization()
        if not task_sources_visible(self.db, task.id):
            return self._complete(task, run, status="partial", summary="任务来源已被遗忘，停止执行。",
                                  unresolved=["forget_source_blocked"])
        WorkspaceManager(self.db).ensure(task, run.id)
        self.db.commit()
        budget = TaskBudget.from_stored(task.budgets)

        goals = GoalService(self.db) if GoalService.is_goal_task(task) else None
        if goals is not None and not goals.on_run_started(task, run):
            # 没有可执行的步骤（全部在等待/已完成）：不消耗 LLM，直接回到等待态。
            self.repo.finish_run(run, summary={"blocked": "goal_waiting"})
            self.repo.transition_task(
                task, TaskStatus.BLOCKED_USER.value,
                event_type="goal_waiting",
                event_payload={"reason": "no_runnable_step"},
                visibility="conversation",
            )
            self.repo.checkpoint(task.id, reason="goal_waiting")
            self.db.commit()
            return {"status": task.status, "task_id": task.id, "goal": "waiting"}
        self.db.commit()

        correction_failures = int((task.task_state or {}).get("validation_failures", 0))
        completed_this_run = 0
        last_model: str | None = None
        run_tokens: dict[str, int] = {}

        def run_step() -> dict[str, Any] | None:
            nonlocal correction_failures, completed_this_run, last_model, run_tokens

            from aiive.worker.outbox_execution_auth import require_execution_authorization
            from aiive.worker.job_source_guard import task_sources_visible

            require_execution_authorization()
            if not task_sources_visible(self.db, task.id):
                return self._complete(
                    task, run, status="partial", summary="任务来源已被遗忘，停止执行。",
                    unresolved=["forget_source_blocked"],
                )
            self.db.refresh(task)
            if goals is not None and goals.is_paused(task):
                # 暂停是用户显式意图：停止本轮推理，保留已完成步骤与证据。
                self.repo.finish_run(run, status=RunStatus.INTERRUPTED.value, error="goal_paused")
                self.repo.transition_task(
                    task, TaskStatus.BLOCKED_USER.value,
                    event_type="goal_paused", event_payload={}, visibility="conversation",
                )
                self.repo.checkpoint(task.id, reason="goal_paused")
                self.db.commit()
                return {"status": task.status, "task_id": task.id, "goal": "paused"}
            if task.status == TaskStatus.CANCELLED.value:
                self.repo.finish_run(run, status=RunStatus.INTERRUPTED.value, error="task_cancelled")
                self.db.commit()
                return {"status": task.status, "task_id": task.id}
            ready = self.repo.ready_action(task.id)
            if ready is not None and ready.target_node_id and self._wait_for_desktop(task, run, ready.target_node_id):
                return {"status": task.status, "task_id": task.id}
            budget_issue = self._budget_issue(task, budget, before_model=ready is None)
            if budget_issue:
                return self._stop_for_budget(task, run, budget_issue)
            if ready is not None:
                capacity = (budget.max_actions_per_run or 8) - completed_this_run
                if capacity >= 2 and ready.capability_id == "read_file":
                    parallel = self._dispatch_independent_reads(task, run)
                    if parallel:
                        completed_this_run += parallel
                        return None
                outcome = self._dispatch_ready(task, run, ready, token_usage=run_tokens, model=last_model)
                completed_this_run += 1
                if isinstance(outcome, dict):
                    return outcome
                if outcome in {"blocked", "terminal"}:
                    return {"status": task.status, "task_id": task.id, "action_id": ready.id}
                return None

            broker = CapabilityBroker(self.db)
            available = broker.available_registry(task)
            catalog = available.catalog()
            entries = {item["capability_id"]: item for item in catalog}
            resident = [entries[key] for key in WORKER_RESIDENT_CAPABILITIES if key in entries]
            deterministic = self._deterministic_proposal(task)
            if (deterministic is not None and task.target_node_id and deterministic.capability_id.startswith("desktop_")
                    and self._wait_for_desktop(task, run, task.target_node_id)):
                return {"status": task.status, "task_id": task.id}
            if deterministic is not None:
                brief = task.task_brief or {}
                scope = TaskScope.from_brief(brief)
                required = set(brief.get("required_capabilities") or [])
                required.add(deterministic.capability_id)
                missing = [
                    f"{'policy_denied' if key in entries else 'capability_unavailable'}:{key}"
                    for key in sorted(required) if key not in entries or not scope.allows_capability(key)
                ]
                for key in sorted(required & entries.keys()):
                    if not scope.allows_capability(key):
                        continue
                    registration = available.get(key)
                    if registration is not None and registration.safety.uses_network and not scope.allow_network:
                        missing.append(f"policy_denied:{key}:network_access_not_in_task_scope")
                if not missing and scope.allowed_capabilities and not (scope.allowed_capabilities & entries.keys()):
                    missing = [f"capability_unavailable:{key}" for key in sorted(scope.allowed_capabilities)]
                if missing or not catalog:
                    return self._complete(
                        task, run, status="partial", summary="启动任务所需的执行能力不可用。",
                        unresolved=missing or ["capability_unavailable:no_registered_tools"],
                        stop_reason="required_capability_unavailable",
                    )

            decision = None
            if deterministic is not None:
                proposal = deterministic
                proposals = (proposal,)
                state = dict(task.task_state or {})
                state["deterministic_action_proposed"] = True
                task.task_state = state
                run.input_snapshot = {
                    "task_id": task.id,
                    "executor_type": "deterministic",
                    "resident_capability_ids": [item["capability_id"] for item in resident],
                    "catalog_size": len(catalog),
                    "prompt_refs": [],
                }
            elif task.executor_type == "deterministic":
                latest = self.db.query(AgentAction).filter(
                    AgentAction.task_id == task.id,
                ).order_by(AgentAction.sequence.desc()).first()
                if latest is not None and latest.status == ActionStatus.SUCCEEDED.value:
                    from aiive.task_runtime.verification import deterministic_claims, verification_report, verify_finish

                    claims = deterministic_claims(self.db, task, latest)
                    issues = verify_finish(self.db, task, claims, succeeded=True)
                    if issues:
                        return self._complete(task, run, status="partial", summary="确定性 Action 已运行，验收条件仍待满足。",
                                              unresolved=issues)
                    return self._complete(
                        task, run, status="succeeded",
                        summary="确定性任务已执行并保存 Evidence。",
                        verification=verification_report(task, claims),
                    )
                return self._complete(
                    task, run, status="partial",
                    summary="确定性 Action 未能完成。",
                    unresolved=[
                        (latest.error_message or f"deterministic_action_{latest.status}")
                        if latest else "deterministic_action_missing"
                    ],
                )
            else:
                usage = dict(task.usage or {})
                usage["model_calls"] = int(usage.get("model_calls", 0)) + 1
                task.usage = usage
                remaining_batches = (budget.max_actions_per_run or 8) - completed_this_run
                if budget.max_actions is not None:
                    remaining_batches = min(remaining_batches, budget.max_actions - int(usage.get("actions", 0)))
                run.input_snapshot = {**(run.input_snapshot or {}), "action_batch_limit": remaining_batches}
                self.repo.renew_run(run, lease_seconds=180)
                self.db.commit()
                try:
                    decision = self.agent.decide(task, resident)
                except TaskModelBudgetError as error:
                    task.usage = {**(task.usage or {}), "model_calls": max(0, usage["model_calls"] - 1)}
                    return self._stop_for_budget(task, run, str(error))
                except AgentOutputValidationError as error:
                    last_model = error.model
                    run_tokens = self._merge_usage(run_tokens, error.token_usage)
                    self.repo.renew_run(run, lease_seconds=180)
                    self._record_tokens(task, error.token_usage)
                    run.token_usage = run_tokens
                    run.model = last_model
                    correction_failures += 1
                    payload = error.payload()
                    task.task_state = {**(task.task_state or {}), "validation_feedback": payload,
                                       "validation_failures": correction_failures, "validation_messages": error.feedback}
                    if not correction_allowed(correction_failures):
                        return self._validation_failed(task, run, run_tokens, last_model)
                    budget_issue = self._budget_issue(task, budget, before_model=True)
                    if budget_issue:
                        return self._stop_for_budget(task, run, budget_issue)
                    self.db.commit()
                    return None
                self.repo.renew_run(run, lease_seconds=180)
                last_model = decision.model
                run_tokens = self._merge_usage(run_tokens, decision.token_usage)
                self._record_tokens(task, decision.token_usage)
                run.token_usage = run_tokens
                run.model = last_model
                self.db.commit()
                require_execution_authorization()
                if not task_sources_visible(self.db, task.id):
                    return self._complete(task, run, status="partial", summary="任务来源已被遗忘，停止执行。",
                                          unresolved=["forget_source_blocked"])
                self.db.refresh(task)
                if task.status == TaskStatus.CANCELLED.value:
                    self.repo.finish_run(run, status=RunStatus.INTERRUPTED.value, error="task_cancelled")
                    self.db.commit()
                    return {"status": task.status, "task_id": task.id}
                run.input_snapshot = {
                    **decision.input_snapshot,
                    "prompt_refs": decision.prompt_refs,
                }
                proposals = decision.proposals
                proposal = proposals[0]
            progress_draft = "\n\n".join(item.progress_draft.strip() for item in proposals if item.progress_draft.strip())
            if len(proposals) > 1 or proposal.decision == "action":
                allowance = (budget.max_actions_per_run or 8) - completed_this_run
                if budget.max_actions is not None:
                    allowance = min(allowance, budget.max_actions - int((task.usage or {}).get("actions", 0)))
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
                    budget_issue = self._budget_issue(task, budget, before_model=False)
                    if budget_issue:
                        return self._stop_for_budget(task, run, budget_issue)
                    correction_failures += 1
                    payload = next(iter(errors.values()))
                    from langchain_core.messages import HumanMessage, message_to_dict

                    repair = [message_to_dict(HumanMessage(content=json.dumps(payload, ensure_ascii=False)))]
                    if decision is not None and decision.call_message is not None:
                        repair = CallValidation({
                            str(call["id"]): errors.get(index, {
                                "ok": False, "error_type": "batch_aborted_due_to_invalid_arguments", "retryable": True,
                                "instruction": "整批未执行，请重新提交完整调用。",
                            }) for index, call in enumerate(decision.call_message.tool_calls)
                        }).retry_turn(decision.call_message)
                    task.task_state = {**(task.task_state or {}), "validation_feedback": payload,
                                       "validation_failures": correction_failures, "validation_messages": repair}
                    if task.executor_type == "deterministic" or not correction_allowed(correction_failures):
                        return self._validation_failed(task, run, run_tokens, last_model)
                    self.db.commit()
                    return None
            if progress_draft:
                task.task_state = {**(task.task_state or {}), "progress_draft": progress_draft}
            if decision is not None:
                budget_issue = self._budget_issue(task, budget, before_model=False)
                if budget_issue:
                    return self._stop_for_budget(task, run, budget_issue)
            if proposal.decision == "watch":
                from aiive.task_runtime.watchers import WatcherService

                try:
                    WatcherService(self.db).create_from_proposal(task, proposal.watch)
                except (ValueError, OSError, RuntimeError) as error:
                    correction_failures += 1
                    budget_issue = self._budget_issue(task, budget, before_model=True)
                    if budget_issue:
                        return self._stop_for_budget(task, run, budget_issue)
                    payload = output_error("invalid_watch", path="watch", expected="valid watch and authorized target")
                    payload["issues"][0]["message"] = str(error)[:500]
                    from langchain_core.messages import HumanMessage, message_to_dict
                    repair = [message_to_dict(HumanMessage(content=json.dumps(payload, ensure_ascii=False)))]
                    if decision is not None and decision.call_message is not None:
                        call_id = str(decision.call_message.tool_calls[0]["id"])
                        repair = CallValidation({call_id: payload}).retry_turn(decision.call_message)
                    task.task_state = {**(task.task_state or {}), "validation_feedback": payload,
                                       "validation_failures": correction_failures, "validation_messages": repair}
                    self.db.commit()
                    return None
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
            state["last_decision"] = (proposal.model_dump(mode="json", exclude={"progress_draft"})
                                      if len(proposals) == 1 else decision_event)
            task.task_state = state
            self.repo.append_event(task.id, "agent_decision", decision_event, visibility="internal", run_id=run.id)

            if proposal.decision in {"search_capabilities", "describe_capability"}:
                self._record_discovery(task, run, proposal, broker, available, resident)
                completed_this_run += 1
                return None

            if proposal.decision in {"search_skills", "load_skill", "unload_skill", "update_handoff", "request_workspace", "read_handoff_message"}:
                self._context_decision(task, run, proposal)
                completed_this_run += 1
                return None

            if proposal.decision == "finish":
                from aiive.task_runtime.verification import verification_report, verify_finish

                issues = verify_finish(self.db, task, proposal.verification_claims,
                                       succeeded=proposal.report_status == "succeeded",
                                       require_acceptance=goals is None or goals.requires_final_verification(task))
                if issues:
                    self.repo.append_event(task.id, "verification_rejected", {"issues": issues},
                                           visibility="internal", run_id=run.id)
                    self.db.commit()
                    completed_this_run += 1
                    return None
                self.repo.append_event(task.id, "verification_submitted", {
                    "claims": [item.model_dump(mode="json") for item in proposal.verification_claims],
                    "status": proposal.report_status,
                }, visibility="internal", run_id=run.id)
                if goals is None:
                    return self._finish_report(task, run, {
                        "status": proposal.report_status,
                        "summary": proposal.summary or "任务已完成。",
                        "risks": proposal.risks,
                        "unresolved": proposal.unresolved,
                        "verification_claims": [item.model_dump(mode="json") for item in proposal.verification_claims],
                    })
                return self._complete(
                    task, run, status=proposal.report_status,
                    summary=proposal.summary or "任务已完成。",
                    risks=proposal.risks, unresolved=proposal.unresolved,
                    model=last_model, token_usage=run_tokens,
                    verification=verification_report(task, proposal.verification_claims),
                )
            if proposal.decision == "ask_user":
                if goals is not None:
                    # 只阻塞依赖该输入的步骤：还有独立步骤时继续推进，不冻结目标。
                    outcome = goals.on_step_awaiting_user(task, run, proposal.question)
                    if outcome == "advance":
                        self.repo.finish_run(
                            run,
                            summary={"blocked": "user", "question": proposal.question, "continued": True},
                            token_usage=run_tokens, model=last_model,
                        )
                        self.repo.transition_task(
                            task, TaskStatus.QUEUED.value,
                            event_type="goal_step_continued",
                            event_payload={"question": proposal.question},
                            visibility="conversation",
                        )
                        self.repo.enqueue_run(task, trigger="goal_step")
                        self.repo.checkpoint(task.id, reason="goal_step_continued")
                        self.db.commit()
                        return {"status": task.status, "task_id": task.id, "continued": True}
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
                return {"status": task.status, "task_id": task.id, "question": proposal.question}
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
                return {"status": task.status, "task_id": task.id}

            completed_this_run += self._plan_batch(task, run, proposals, broker)
            return None

        while completed_this_run < (budget.max_actions_per_run or 8):
            result = run_step()
            if result is not None:
                return result

        # 单 Run 的推理/执行步数耗尽，checkpoint 后以新 Run 继续。
        self.db.refresh(task)
        if task.status == TaskStatus.CANCELLED.value:
            # 已取消的任务不回到 QUEUED，也不再创建新 Run。
            self.repo.finish_run(run, status=RunStatus.INTERRUPTED.value, error="task_cancelled")
            self.db.commit()
            return {"status": task.status, "task_id": task.id}
        budget_issue = self._budget_issue(task, budget, before_model=self.repo.ready_action(task.id) is None)
        if budget_issue:
            return self._stop_for_budget(task, run, budget_issue)
        if budget.max_runs is not None and int((task.usage or {}).get("runs", 0)) >= budget.max_runs:
            return self._stop_for_budget(task, run, "run_budget_exhausted")
        self.repo.finish_run(
            run, summary={"continued": True}, token_usage=run_tokens, model=last_model,
        )
        self.repo.transition_task(task, TaskStatus.QUEUED.value)
        self.repo.checkpoint(task.id, reason="run_action_limit")
        self.repo.enqueue_run(task, trigger="continue")
        self.db.commit()
        return {"status": task.status, "task_id": task.id, "continued": True}

    def _plan_batch(
        self, task: AgentTask, run: AgentRun, proposals: tuple[ActionProposal, ...], broker: CapabilityBroker,
    ) -> int:
        from aiive.task_runtime.action_failures import operation_key, previous_failure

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
            failure = previous_failure(self.db, task, key, prepared.workspace_arguments or proposal.arguments, block_reason, trust=trust)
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
                    "capability_unavailable" if block_reason in {"unknown_capability", "capability_disabled"}
                    else "invalid_tool_arguments" if block_reason == "invalid_tool_arguments" else "policy_denied"
                )
                self._record_action_failure(task, action, outcome, block_reason,
                                            arguments=prepared.workspace_arguments, block_reason=block_reason, trust=trust)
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

    def _stop_for_budget(self, task: AgentTask, run: AgentRun, reason: str) -> dict[str, Any]:
        return self._finish_report(task, run, {
            "status": "partial", "summary": "", "stop_reason": reason,
            "budget_exhausted": reason.endswith("_budget_exhausted") or reason == "deadline_exceeded",
            "unresolved": [reason],
        })

    def _record_action_failure(
        self, task: AgentTask, action: AgentAction, outcome: str, reason: str, *,
        arguments: dict[str, Any] | None = None,
        block_reason: str | None = None, result: dict[str, Any] | None = None,
        trust: ToolTrustPolicy | None = None,
    ) -> None:
        from aiive.task_runtime.action_failures import record_failure

        record_failure(self.db, task, action, outcome, reason, arguments or action.arguments, block_reason, result, trust=trust)
        if outcome in {"policy_denied", "execution_failed"}:
            usage = dict(task.usage or {})
            usage["tool_failures"] = int(usage.get("tool_failures", 0)) + 1
            task.usage = usage

    def _context_decision(self, task: AgentTask, run: AgentRun, proposal: ActionProposal) -> None:
        from aiive.skills.catalog import SkillService, selected_skill_ids
        from aiive.task_runtime.handoff import bind_references, declared_reference, visible_message
        from aiive.task_runtime.schemas import HandoffReference

        state = dict(task.task_state or {})
        payload: dict[str, Any] = {"decision": proposal.decision}
        try:
            if proposal.decision == "search_skills":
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
            elif proposal.decision == "read_handoff_message":
                reference = HandoffReference(kind="message", id=proposal.reference_id)
                event = visible_message(self.db, task, reference) if declared_reference(task, "message", reference.id) else None
                if event is None:
                    raise ValueError("handoff_message_unavailable")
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
                self.repo.finish_run(run, summary={"verification_rejected": issues})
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
        if task.executor_type == "deterministic":
            return self._complete(task, run, status="partial", summary=summary,
                                  unresolved=unresolved, token_usage=tokens, model=model, failed_run=True)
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
        issues = broker.validate_preconditions(action)
        if issues:
            self._record_action_failure(task, action, "precondition_failed", ";".join(issues),
                                        arguments=prepared.workspace_arguments)
            self.repo.transition_action(
                action, ActionStatus.INVALIDATED.value,
                error=";".join(issues), payload={"issues": issues, "outcome": "precondition_failed"},
            )
            self.db.commit()
            return "continue"
        if (
            (prepared.decision.outcome == "approval" or (action.requires_approval and prepared.decision.outcome == "allow"))
            and prepared.registration is not None
            and prepared.registration.safety.descriptor_hash == action.descriptor_hash
            and not broker.has_approval(action)
        ):
            return self._request_approval(task, run, action, token_usage=token_usage, model=model)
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
                                        arguments=prepared.workspace_arguments, result=result)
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
                trust=trust,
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
        goals = GoalService(self.db) if GoalService.is_goal_task(task) else None
        if goals is not None:
            if status == "succeeded" and run is not None:
                decision = goals.on_step_finished(task, run, report)
                if decision in {"advance", "wait"}:
                    # 单步完成不等于目标完成：结算步骤后继续推进或进入等待。
                    self.repo.finish_run(
                        run, status=RunStatus.COMPLETED.value, summary=report,
                        token_usage=token_usage, model=model,
                    )
                    if decision == "advance":
                        self.repo.transition_task(
                            task, TaskStatus.QUEUED.value,
                            event_type="goal_step_completed",
                            event_payload={"progress": goals.detail(task)["summary"]["progress"]},
                            visibility="conversation",
                        )
                        self.repo.enqueue_run(task, trigger="goal_step")
                    else:
                        self.repo.transition_task(
                            task, TaskStatus.BLOCKED_USER.value,
                            event_type="goal_waiting",
                            event_payload={"reason": "waiting_next_step"},
                            visibility="conversation",
                        )
                    self.repo.checkpoint(task.id, reason=f"goal_{decision}")
                    self.db.commit()
                    return {"status": task.status, "task_id": task.id, "goal": decision}
            else:
                goals.on_goal_blocked(task, summary)
        # 目标钩子可能把任务重新排队/转入等待，因此 VERIFYING 只在真正收敛时进入。
        if run is not None and task.status == TaskStatus.QUEUED.value:
            self.repo.transition_task(task, TaskStatus.DISPATCHING.value)
            self.repo.transition_task(task, TaskStatus.RUNNING.value)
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
    def _record_tokens(task: AgentTask, usage: dict[str, int]) -> None:
        current = dict(task.usage or {})
        current["prompt_tokens"] = int(current.get("prompt_tokens", 0)) + int(usage.get("prompt_tokens", 0))
        current["completion_tokens"] = int(current.get("completion_tokens", 0)) + int(usage.get("completion_tokens", 0))
        task.usage = current

    @staticmethod
    def _deadline_exceeded(budget: TaskBudget) -> bool:
        if not budget.deadline_at:
            return False
        try:
            deadline = datetime.fromisoformat(budget.deadline_at.replace("Z", "+00:00"))
            if deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            return deadline <= utcnow()
        except ValueError:
            return True

    @classmethod
    def _budget_issue(
        cls, task: AgentTask, budget: TaskBudget, *, before_model: bool,
    ) -> str | None:
        usage = task.usage or {}
        if before_model:
            if budget.max_actions is not None and int(usage.get("actions", 0)) >= budget.max_actions:
                return "action_budget_exhausted"
            if budget.max_model_calls is not None and int(usage.get("model_calls", 0)) >= budget.max_model_calls:
                return "model_call_budget_exhausted"
        total_tokens = int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0))
        if budget.max_total_tokens is not None and total_tokens >= budget.max_total_tokens:
            return "token_budget_exhausted"
        if budget.max_tool_failures is not None and int(usage.get("tool_failures", 0)) >= budget.max_tool_failures:
            return "tool_failure_budget_exhausted"
        if budget.max_cost_usd is not None and float(usage.get("cost_usd", 0.0)) >= budget.max_cost_usd:
            return "cost_budget_exhausted"
        if budget.max_wall_time_seconds is not None:
            created_at = task.created_at
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
            if (utcnow() - created_at).total_seconds() >= budget.max_wall_time_seconds:
                return "wall_time_budget_exhausted"
        if cls._deadline_exceeded(budget):
            return "deadline_exceeded"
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

    @staticmethod
    def _deterministic_proposal(task: AgentTask) -> ActionProposal | None:
        if task.executor_type != "deterministic":
            return None
        if (task.task_state or {}).get("deterministic_action_proposed"):
            return None
        initial = (task.task_brief or {}).get("initial_input") or {}
        raw = initial.get("deterministic_action") if isinstance(initial, dict) else None
        if not isinstance(raw, dict):
            return None
        return ActionProposal.model_validate({"decision": "action", **raw})
