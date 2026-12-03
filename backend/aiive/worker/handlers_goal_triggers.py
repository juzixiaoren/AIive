"""Consume pre-upgrade trigger deliveries as idempotent wake signals."""
from __future__ import annotations

from aiive.db.base import SessionLocal
from aiive.db.models import AgentTaskEvent
from aiive.task_runtime.goal_decision import decision_id_for
from aiive.task_runtime.repository import TaskRepository
from aiive.worker.job_source_guard import guard_job_sources_visible
from aiive.worker.outbox_dto import ClaimedJob, HandlerOutcome, HandlerResult
from aiive.worker.outbox_execution_auth import with_execution_authorization
from aiive.worker.outbox_payload_contract import is_redacted_payload


@with_execution_authorization
def handle_goal_trigger_decision(claimed: ClaimedJob) -> HandlerResult:
    fresh, blocked = guard_job_sources_visible(claimed, SessionLocal)
    if blocked is not None:
        return blocked
    assert fresh is not None
    payload = fresh.payload or {}
    if is_redacted_payload(payload):
        return HandlerResult(HandlerOutcome.COMPLETED, "forget_content_redacted")
    task_id, step, trigger = (str(payload.get(k) or "") for k in ("task_id", "step_id", "trigger_key"))
    if not all((task_id, step, trigger)):
        return HandlerResult(HandlerOutcome.NON_RETRYABLE, "invalid_goal_trigger_payload")
    identity = decision_id_for(task_id, step, trigger)
    with SessionLocal() as db:
        repo = TaskRepository(db)
        task = repo.get_task(task_id, for_update=True)
        if task is None or task.status not in {"queued", "blocked_user"}:
            return HandlerResult(HandlerOutcome.COMPLETED, "inactive_trigger")
        applied = f"goal_decision_applied:{identity}"
        if db.query(AgentTaskEvent.id).filter_by(task_id=task_id, dedupe_key=applied).first():
            return HandlerResult(HandlerOutcome.COMPLETED, "trigger_already_consumed")
        state = task.task_state or {}
        if "legacy_goal_revision" not in state or state.get("resume_requirements"):
            return HandlerResult(HandlerOutcome.COMPLETED, "inactive_trigger")
        signal = repo.append_event(task.id, "legacy_trigger_received", {
            "step_id": step, "trigger_key": trigger, "reason": str(payload.get("reason") or "")[:240],
        }, dedupe_key=applied)
        from aiive.forget.durable_sources import persist_sources
        from aiive.task_runtime.read_repository import inherit_sources

        from aiive.task_runtime.goal_events import SUPPORTED_EVENT_TYPES
        proof = {"source_event_ids": payload.get("source_event_ids")}
        if payload.get("trigger_event_type") not in SUPPORTED_EVENT_TYPES:
            proof["trigger_event_id"] = payload.get("trigger_event_id")
        persist_sources(db, "agent_task_event", signal.id, proof)
        inherit_sources(db, "agent_task", task.id, [("agent_task_event", signal.id)])
        # Migration already queued this task. Never release a newer user or budget wait.
        if task.status == "queued":
            repo.enqueue_run(task, trigger="legacy_trigger")
        db.commit()
    return HandlerResult(HandlerOutcome.COMPLETED, "trigger_received")
