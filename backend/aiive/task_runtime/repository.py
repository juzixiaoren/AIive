"""Persistent Task 的事务仓储、事件分配、checkpoint 与恢复入队。"""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import event as sa_event, func
from sqlalchemy.orm import Session, load_only

from aiive.core.message_time import as_utc
from aiive.db.models import (
    AgentAction,
    AgentRun,
    AgentTask,
    AgentTaskCheckpoint,
    AgentTaskEvent,
    ApprovalRequest,
    OutboxJob,
    TaskArtifact,
    TaskEvidence,
    Thread,
)
from aiive.task_runtime.schemas import ActionStatus, RunStatus, TaskReport, TaskStatus, WorkContinuation
from aiive.task_runtime.state_machine import ensure_transition
from aiive.task_runtime.errors import TaskNotFoundError, TaskTerminalError, TaskNotRunnableError


logger = logging.getLogger(__name__)
_TASK_BROADCASTS_KEY = "aiive_task_broadcasts_after_commit"
_TASK_BROADCAST_WATERMARKS_KEY = "aiive_task_broadcast_watermarks"


@sa_event.listens_for(Session, "after_transaction_create")
def _remember_nested_broadcast_watermark(
    session: Session, transaction: Any
) -> None:
    """记录 SAVEPOINT 进入时的队列长度，以便只撤销内层产生的广播。"""
    if transaction.nested:
        pending = session.info.get(_TASK_BROADCASTS_KEY, [])
        session.info.setdefault(_TASK_BROADCAST_WATERMARKS_KEY, {})[id(transaction)] = len(pending)


@sa_event.listens_for(Session, "after_commit")
def _broadcast_task_events_after_commit(
    session: Session,
) -> None:
    """只广播已经成为数据库事实的高层 Task 事件，避免回滚后出现幽灵消息。"""
    # SQLAlchemy 对 SAVEPOINT release 也触发 after_commit；此时外层事务仍可回滚。
    if session.in_nested_transaction():
        return
    pending = session.info.pop(_TASK_BROADCASTS_KEY, [])
    session.info.pop(_TASK_BROADCAST_WATERMARKS_KEY, None)
    if not pending:
        return
    try:
        from aiive.api.ws_manager import ws_manager
    except Exception:
        logger.exception("commit 后初始化广播失败")
        return

    work: dict[tuple[str, str], dict[str, Any]] = {}
    notification = False
    for entry in pending:
        if len(entry) == 2:
            thread_id, payload = entry
            try:
                ws_manager.broadcast_to_thread_sync(thread_id, "task_event", payload)
            except Exception:
                logger.exception("commit 后广播 Task 事件失败")
        else:
            thread_id, event_type, payload = entry
            if event_type == "notification_refresh":
                notification = True
            elif event_type == "work_changed":
                key = (thread_id, payload["task_id"])
                old = work.get(key)
                if old is None:
                    work[key] = dict(payload)
                else:
                    old["event_sequence"] = max(old["event_sequence"], payload["event_sequence"])
                    old["task_version"] = max(old["task_version"], payload["task_version"])
    for (thread_id, _), payload in work.items():
        try:
            ws_manager.broadcast_to_thread_sync(thread_id, "work_changed", payload)
        except Exception:
            logger.exception("commit 后广播工作变更失败")
    if notification:
        try:
            from aiive.runtime.notification_inbox import count_pending_notifications
            with Session(bind=session.get_bind()) as fresh:
                ws_manager.broadcast_notification_sync(count_pending_notifications(fresh))
        except Exception:
            logger.exception("commit 后广播通知角标失败")


def queue_work_changed(
    db: Session, task: AgentTask, sequence: int | None = None, *,
    visible: bool | None = None,
) -> None:
    try:
        if visible is None:
            from aiive.task_runtime.read_repository import TaskReadRepository
            visible = TaskReadRepository(db).task_visible(task)
        if not visible:
            return
    except Exception:
        logger.exception("工作变更可见性检查失败，跳过广播: task_id=%s", task.id)
        return
    if sequence is None:
        sequence = int(db.query(func.max(AgentTaskEvent.sequence)).filter_by(task_id=task.id).scalar() or 0)
    db.info.setdefault(_TASK_BROADCASTS_KEY, []).append((task.thread_id, "work_changed", {
        "task_id": task.id, "task_version": task.version, "event_sequence": sequence,
    }))


def queue_notification_refresh(db: Session) -> None:
    db.info.setdefault(_TASK_BROADCASTS_KEY, []).append(("__global__", "notification_refresh", {}))


@sa_event.listens_for(Session, "after_rollback")
def _discard_rolled_back_task_broadcasts(
    session: Session,
) -> None:
    nested = session.get_nested_transaction()
    if nested is None:
        session.info.pop(_TASK_BROADCASTS_KEY, None)
        session.info.pop(_TASK_BROADCAST_WATERMARKS_KEY, None)
        return
    watermarks = session.info.get(_TASK_BROADCAST_WATERMARKS_KEY, {})
    watermark = watermarks.get(id(nested))
    pending = session.info.get(_TASK_BROADCASTS_KEY)
    if watermark is not None and isinstance(pending, list):
        del pending[watermark:]


@sa_event.listens_for(Session, "after_transaction_end")
def _discard_nested_broadcast_watermark(
    session: Session, transaction: Any
) -> None:
    if not transaction.nested:
        return
    watermarks = session.info.get(_TASK_BROADCAST_WATERMARKS_KEY)
    if isinstance(watermarks, dict):
        watermarks.pop(id(transaction), None)
        if not watermarks:
            session.info.pop(_TASK_BROADCAST_WATERMARKS_KEY, None)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


TERMINAL_TASK_STATES = {
    TaskStatus.SUCCEEDED.value,
    TaskStatus.PARTIAL.value,
    TaskStatus.FAILED.value,
    TaskStatus.CANCELLED.value,
}


class TaskRepository:
    """所有 Task 聚合写入均经由此类；调用方负责 commit/rollback。"""

    def __init__(self, db: Session):
        self.db: Session = db

    def create_task(
        self,
        *,
        thread_id: str,
        goal: str,
        title: str | None = None,
        source_turn_record_id: str | None = None,
        target_node_id: str | None = None,
        task_brief: dict[str, Any] | None = None,
        priority: int = 50,
        enqueue: bool = True,
        task_id: str | None = None,
        continuation: WorkContinuation | None = None,
        parent_task: AgentTask | None = None,
        delegation_id: str | None = None,
    ) -> AgentTask:
        from aiive.forget.concurrency import acquire_forget_shared_lock
        acquire_forget_shared_lock(self.db)
        if self.db.get(Thread, thread_id) is None:
            raise ValueError("thread_not_found")
        if parent_task is not None and (parent_task.thread_id != thread_id or not delegation_id):
            raise ValueError("invalid_subagent_parent")
        if source_turn_record_id:
            from aiive.forget.durable_sources import references_visible
            from aiive.db.models import TurnRecord

            source_turn = self.db.get(TurnRecord, source_turn_record_id)
            if (source_turn is None or source_turn.thread_id != thread_id
                    or not references_visible(self.db, {"turn_record": [source_turn_record_id]})):
                raise ValueError("task_source_unavailable")
        from aiive.task_runtime.router import normalize_task_brief
        from aiive.runtime.attachment_access import validate_task_attachments

        brief = normalize_task_brief(goal, task_brief)
        authorized_attachments = validate_task_attachments(self.db, thread_id, brief.initial_input)
        if brief.skill_ids:
            from aiive.skills.catalog import SkillService

            skills = SkillService(self.db)
            selected = [skills.get(key) for key in brief.skill_ids]
            if any(item is None for item in selected):
                raise ValueError("skill_not_found")
            brief.skill_ids = list(dict.fromkeys(item.skill_id for item in selected if item is not None))
        if brief.initial_input.get("publish_pr_requested") and brief.initial_input.get("promote_requested"):
            raise ValueError("publish_pr_requires_merge_before_promotion")

        from aiive.selfdev.development import managed_branch

        task = AgentTask(
            id=task_id,
            thread_id=thread_id,
            source_turn_record_id=source_turn_record_id,
            parent_task_id=parent_task.id if parent_task is not None else None,
            delegation_id=delegation_id,
            title=(title or goal.strip().splitlines()[0])[:255],
            goal=goal.strip(),
            status=TaskStatus.QUEUED.value,
            target_node_id=target_node_id,
            task_brief=brief.model_dump(mode="json"),
            task_state={"plan": [], "inputs": [], "last_decision": None,
                        **({"development_mode": "worktree"} if managed_branch() else {})},
            usage={
                "runs": 0,
                "model_calls": 0,
                "actions": 0,
                "control_calls": 0,
                "control_rejections": 0,
                "tool_failures": 0,
                "discovery_queries": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
            },
            priority=max(0, min(100, priority)),
        )
        task.task_state = {**(task.task_state or {}), "required_attachment_ids": [row.id for row in authorized_attachments]}
        if continuation is not None:
            task.task_state["work_continuation"] = continuation.model_dump()
        self.db.add(task)
        self.db.flush()
        from aiive.task_runtime.read_repository import record_input_source
        from aiive.forget.durable_sources import persist_sources
        if source_turn_record_id:
            persist_sources(self.db, "agent_task", task.id, {"source_turn_record_id": source_turn_record_id})
        else:
            input_id = record_input_source(self.db, task, {"goal": task.goal, "title": task.title, "task_brief": task.task_brief})
            persist_sources(self.db, "agent_task", task.id, {"source_event_id": input_id})
        persist_sources(self.db, "agent_task", task.id, {"source_event_ids": [row.event_id for row in authorized_attachments]})
        if parent_task is not None:
            from aiive.task_runtime.read_repository import inherit_sources

            inherit_sources(self.db, "agent_task", task.id, [("agent_task", parent_task.id)])
        if continuation is not None:
            from aiive.task_runtime.read_repository import inherit_sources

            source_id = continuation.source_task_id
            inherit_sources(self.db, "agent_task", task.id, [
                ("agent_task", source_id), ("goal_plan", source_id),
                *(("task_artifact", identity) for identity in continuation.artifact_ids),
                *(("task_evidence", identity) for identity in continuation.evidence_ids),
            ])
        from aiive.task_runtime.handoff import bind_references

        bind_references(self.db, task, brief.handoff_context)
        from aiive.task_runtime.handoff import bind_conversation_origin

        bind_conversation_origin(self.db, task)
        self.db.flush()
        self.append_event(
            task.id,
            "task_created",
            {"title": task.title, "goal": task.goal},
            visibility="conversation",
            dedupe_key="task_created",
        )
        self.checkpoint(task.id, reason="created")
        if enqueue:
            self.enqueue_run(task, trigger="dispatch")
        return task

    def get_task(self, task_id: str, *, for_update: bool = False) -> AgentTask | None:
        from aiive.task_runtime.read_repository import TaskReadRepository
        return TaskReadRepository(self.db).get_task(task_id, for_update=for_update)

    def get_raw_task(self, task_id: str, *, for_update: bool = False) -> AgentTask | None:
        """Internal control/recovery metadata access; never serialize this result directly."""
        query = self.db.query(AgentTask).filter(AgentTask.id == task_id)
        if for_update:
            query = query.with_for_update()
        return query.one_or_none()

    def transition_task(
        self,
        task: AgentTask,
        status: str,
        *,
        error: str | None = None,
        report: dict[str, Any] | None = None,
        event_type: str | None = None,
        event_payload: dict[str, Any] | None = None,
        visibility: str = "task",
    ) -> AgentTask:
        from aiive.forget.concurrency import acquire_forget_shared_lock
        acquire_forget_shared_lock(self.db)
        ensure_transition("task", task.status, status)
        entered_terminal = task.status != status and status in TERMINAL_TASK_STATES
        task.status = status
        task.version += 1
        task.updated_at = utcnow()
        if error is not None:
            task.last_error = error[:8000]
        if report is not None:
            from aiive.task_runtime.read_repository import inherit_sources
            parents = [("task_evidence", row.id) for row in self.db.query(TaskEvidence.id).filter_by(task_id=task.id)]
            parents.extend(("task_artifact", identity) for identity in report.get("artifact_refs") or [])
            inherit_sources(self.db, "agent_task", task.id, parents)
            task.report = report
        if status in TERMINAL_TASK_STATES:
            task.completed_at = utcnow()
            task.wake_at = None
            from aiive.db.models import AgentTaskWatch

            for watch in self.db.query(AgentTaskWatch).filter_by(task_id=task.id, status="active"):
                watch.status = "paused"
        self.db.flush()
        queue_work_changed(self.db, task)
        if event_type:
            self.append_event(
                task.id,
                event_type,
                event_payload or {"status": status},
                visibility=visibility,
            )
        if entered_terminal:
            self._publish_terminal_event(task, status)
        return task

    def _publish_terminal_event(self, task: AgentTask, status: str) -> None:
        """单独投递 Main Agent 事件，保留 Goal 订阅的原有语义。"""
        from aiive.worker.job_types import MAIN_AGENT_TASK_TERMINAL

        # 用户主动取消已有同步确认，Forget 取消也无需唤醒 Main Agent。
        if status != TaskStatus.CANCELLED.value and task.parent_task_id is None:
            completion = {"task_version": task.version} if (task.task_state or {}).get("reopened") else {}
            self.db.add(OutboxJob(
                operation_id=f"{MAIN_AGENT_TASK_TERMINAL}:{task.id}:{status}" + (
                    f":v{task.version}" if (task.task_state or {}).get("reopened") else ""
                ),
                job_type=MAIN_AGENT_TASK_TERMINAL,
                status="pending",
                payload={"task_id": task.id, "thread_id": task.thread_id, "status": status, **completion},
                max_retries=3,
            ))
            self.db.flush()
        try:
            from aiive.task_runtime.goal_events import publish_task_terminal_event

            with self.db.begin_nested():
                publish_task_terminal_event(self.db, task, status)
        except Exception:  # noqa: BLE001 - 事件投递失败不阻断任务终态
            logger.warning("任务终态事件投递失败: task_id=%s status=%s", task.id, status, exc_info=True)

    def append_event(
        self,
        task_id: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        visibility: str = "task",
        run_id: str | None = None,
        action_id: str | None = None,
        dedupe_key: str | None = None,
    ) -> AgentTaskEvent:
        from aiive.forget.concurrency import acquire_forget_shared_lock
        acquire_forget_shared_lock(self.db)
        # 锁 Task 行即可串行化 sequence 分配；SQLite 写事务也会序列化。
        self.db.query(AgentTask).filter(AgentTask.id == task_id).with_for_update().one()
        if dedupe_key:
            existing = self.db.query(AgentTaskEvent).filter(
                AgentTaskEvent.task_id == task_id,
                AgentTaskEvent.dedupe_key == dedupe_key,
            ).one_or_none()
            if existing is not None:
                return existing
        sequence = int(self.db.query(func.max(AgentTaskEvent.sequence)).filter(
            AgentTaskEvent.task_id == task_id,
        ).scalar() or 0) + 1
        from aiive.task_runtime.read_repository import TaskReadRepository
        source_task = self.db.get(AgentTask, task_id)
        task_visible = source_task is not None and TaskReadRepository(self.db).task_visible(source_task)
        if source_task is not None and source_task.parent_task_id is not None and visibility == "conversation":
            visibility = "task"
        if source_task is not None and not task_visible:
            payload = {"source_blocked": True}
        event = AgentTaskEvent(
            task_id=task_id,
            sequence=sequence,
            event_type=event_type,
            visibility=visibility,
            run_id=run_id,
            action_id=action_id,
            payload=payload or {},
            dedupe_key=dedupe_key,
        )
        self.db.add(event)
        self.db.flush()
        from aiive.task_runtime.read_repository import inherit_sources, TaskReadRepository
        from aiive.forget.durable_sources import persist_sources
        parents = [("agent_task", task_id), ("goal_plan", task_id)]
        if action_id:
            parents.append(("agent_action", action_id))
        inherit_sources(self.db, "agent_task_event", event.id, parents)
        persist_sources(self.db, "agent_task_event", event.id, payload or {})
        self.db.flush()
        if source_task is not None:
            queue_work_changed(self.db, source_task, sequence, visible=task_visible)
        if visibility == "conversation" and TaskReadRepository(self.db).visible_child("agent_task_event", event):
            task = self.db.get(AgentTask, task_id)
            if task is not None:
                self.db.info.setdefault(_TASK_BROADCASTS_KEY, []).append((task.thread_id, {
                    "task_id": task.id,
                    "title": task.title,
                    "status": task.status,
                    "sequence": event.sequence,
                    "event_type": event.event_type,
                    "payload": event.payload,
                }))
        return event

    def checkpoint(
        self,
        task_id: str,
        *,
        reason: str,
        plan: dict[str, Any] | list[Any] | None = None,
        pending_action_refs: list[str] | None = None,
    ) -> AgentTaskCheckpoint:
        from aiive.forget.concurrency import acquire_forget_shared_lock
        acquire_forget_shared_lock(self.db)
        task = self.get_task(task_id, for_update=True)
        if task is None:
            raise TaskNotFoundError("task_not_found")
        version = int(self.db.query(func.max(AgentTaskCheckpoint.version)).filter(
            AgentTaskCheckpoint.task_id == task_id,
        ).scalar() or 0) + 1
        event_sequence = int(self.db.query(func.max(AgentTaskEvent.sequence)).filter(
            AgentTaskEvent.task_id == task_id,
        ).scalar() or 0)
        # The task row lock serializes checkpoint writers. Receipts written after
        # this query stay unassigned until the next boundary (including legacy rows).
        from aiive.task_runtime.read_repository import TaskReadRepository, inherit_sources
        receipts = self.db.query(TaskEvidence).options(load_only(
            TaskEvidence.id, TaskEvidence.task_id, TaskEvidence.checkpoint_version,
        )).filter_by(task_id=task_id, checkpoint_version=None).all()
        visible = TaskReadRepository(self.db).filter_children("task_evidence", receipts)
        inherit_sources(self.db, "agent_task", task_id, [("task_evidence", e.id) for e in visible])
        for receipt in receipts:
            receipt.checkpoint_version = version
        state = task.task_state or {}
        # Audit only the working state needed to identify and resume this boundary.
        # The Task owns the edit, discovery, validation and attachment history.
        resume_state = {key: state[key] for key in ("attachment_processing", "resume_requirements") if key in state}
        snapshot = {
            "format_version": 2,
            "task_status": task.status,
            "task_state": resume_state,
            "usage": task.usage or {},
            "current_run_id": task.current_run_id,
            "event_sequence": event_sequence,
        }
        saved_plan = plan if plan is not None else (task.task_state or {}).get("plan", [])
        if not isinstance(saved_plan, (dict, list)):
            saved_plan = []
        checkpoint = AgentTaskCheckpoint(
            task_id=task_id,
            version=version,
            event_sequence=event_sequence,
            state=snapshot,
            plan=saved_plan,
            pending_action_refs=pending_action_refs or [],
            evidence_refs=[],
            reason=reason[:128],
            snapshot_hash=sha256_json(snapshot),
        )
        self.db.add(checkpoint)
        self.db.flush()
        inherit_sources(self.db, "agent_task_checkpoint", checkpoint.id,
                        [("agent_task", task_id), ("goal_plan", task_id)])
        self.db.flush()
        return checkpoint

    def enqueue_run(self, task: AgentTask, *, trigger: str, available_at: datetime | None = None) -> OutboxJob:
        # 同一 (task, version, trigger) 的唤醒是幂等的；但同名 Job 已进入终态（例如重试耗尽
        # 进入 deadletter）时必须换新 key，否则 queued Task 永远等不到唤醒。
        base = f"agent_task_run:{task.id}:v{task.version}:{trigger}"
        operation_id = base
        attempt = 0
        existing = self.db.query(OutboxJob).filter(OutboxJob.operation_id == operation_id).one_or_none()
        while existing is not None and existing.status not in {"pending", "running"}:
            attempt += 1
            operation_id = f"{base}:r{attempt}"
            existing = self.db.query(OutboxJob).filter(OutboxJob.operation_id == operation_id).one_or_none()
        if existing is not None:
            return existing
        job = OutboxJob(
            operation_id=operation_id,
            job_type="agent_task_run",
            status="pending",
            payload={"task_id": task.id, "trigger": trigger},
            trace_id=task.id,
            schema_version=1,
            max_retries=5,
            available_at=available_at,
        )
        self.db.add(job)
        self.db.flush()
        return job

    def start_run(
        self, task_id: str, *, trigger: str, lease_seconds: int = 120,
    ) -> tuple[AgentTask, AgentRun]:
        task = self.get_task(task_id, for_update=True)
        if task is None:
            raise TaskNotFoundError("task_not_found")
        if task.status in TERMINAL_TASK_STATES:
            raise TaskTerminalError("task_terminal")
        if task.status != TaskStatus.QUEUED.value:
            raise TaskNotRunnableError(f"task_not_runnable:{task.status}")
        self.transition_task(task, TaskStatus.DISPATCHING.value)
        checkpoint = self.latest_checkpoint(task.id)
        run_index = int(self.db.query(func.max(AgentRun.run_index)).filter(
            AgentRun.task_id == task.id,
        ).scalar() or 0) + 1
        run = AgentRun(
            task_id=task.id,
            run_index=run_index,
            trigger=trigger,
            status=RunStatus.CREATED.value,
            execution_id=str(uuid.uuid4()),
            lease_expires_at=utcnow() + timedelta(seconds=lease_seconds),
            input_snapshot={
                "task_id": task.id,
                "task_version": task.version,
                "checkpoint_id": checkpoint.id if checkpoint else None,
                "after_event_sequence": checkpoint.event_sequence if checkpoint else 0,
                "usage": task.usage or {},
            },
        )
        self.db.add(run)
        self.db.flush()
        ensure_transition("run", run.status, RunStatus.RUNNING.value)
        run.status = RunStatus.RUNNING.value
        run.started_at = utcnow()
        task.current_run_id = run.id
        self.transition_task(
            task,
            TaskStatus.RUNNING.value,
            event_type="run_started",
            event_payload={"run_id": run.id, "run_index": run_index, "trigger": trigger},
        )
        if trigger != "report":
            usage = dict(task.usage or {})
            usage["runs"] = int(usage.get("runs", 0)) + 1
            task.usage = usage
        self.db.flush()
        return task, run

    def finish_run(
        self,
        run: AgentRun,
        *,
        status: str = RunStatus.COMPLETED.value,
        summary: dict[str, Any] | None = None,
        error: str | None = None,
        token_usage: dict[str, Any] | None = None,
        model: str | None = None,
        preserve_lease: bool = False,
    ) -> None:
        from aiive.forget.concurrency import acquire_forget_shared_lock
        acquire_forget_shared_lock(self.db)
        ensure_transition("run", run.status, status)
        run.status = status
        from aiive.task_runtime.read_repository import inherit_sources
        parents = [("agent_task", run.task_id), ("goal_plan", run.task_id)] + [("task_evidence", row.id)
                    for row in self.db.query(TaskEvidence.id).filter_by(task_id=run.task_id)]
        inherit_sources(self.db, "agent_run", run.id, parents)
        run.output_summary = summary
        run.error_message = error[:8000] if error else None
        run.token_usage = token_usage or {}
        run.model = model
        run.completed_at = utcnow()
        if not preserve_lease:
            run.lease_expires_at = None
        self.db.flush()

    def renew_run(self, run: AgentRun, *, lease_seconds: int = 180) -> None:
        self.db.refresh(run)
        task = self.get_task(run.task_id, for_update=True)
        if run.status != RunStatus.RUNNING.value or task is None or task.current_run_id != run.id:
            raise TaskNotRunnableError(f"run_not_active:{run.status}")
        run.lease_expires_at = utcnow() + timedelta(seconds=lease_seconds)
        self.db.flush()

    def create_action(
        self,
        *,
        task: AgentTask,
        run: AgentRun,
        capability_id: str,
        arguments: dict[str, Any],
        descriptor_hash: str,
        risk_level: str,
        requires_approval: bool,
        preconditions: dict[str, Any] | None = None,
        effects: dict[str, Any] | None = None,
        target_node_id: str | None = None,
        summary: str = "",
        tool_call_id: str | None = None,
    ) -> AgentAction:
        from aiive.forget.concurrency import acquire_forget_shared_lock
        acquire_forget_shared_lock(self.db)
        from aiive.task_runtime.read_repository import TaskReadRepository, TaskContentUnavailable
        if not TaskReadRepository(self.db).task_visible(task):
            raise TaskContentUnavailable("task_unavailable")
        sequence = int(self.db.query(func.max(AgentAction.sequence)).filter(
            AgentAction.task_id == task.id,
        ).scalar() or 0) + 1
        action = AgentAction(
            task_id=task.id,
            run_id=run.id,
            sequence=sequence,
            tool_call_id=(tool_call_id or None),
            capability_id=capability_id,
            target_node_id=target_node_id,
            arguments=arguments,
            arguments_hash=sha256_json(arguments),
            descriptor_hash=descriptor_hash,
            idempotency_key=f"task:{task.id}:action:{sequence}",
            status=ActionStatus.PLANNED.value,
            risk_level=risk_level,
            requires_approval=requires_approval,
            preconditions=preconditions or {},
            effects=effects or {},
        )
        self.db.add(action)
        usage = dict(task.usage or {})
        usage["actions"] = int(usage.get("actions", 0)) + 1
        task.usage = usage
        self.db.flush()
        from aiive.task_runtime.read_repository import inherit_sources
        from aiive.forget.durable_sources import persist_sources
        inherit_sources(self.db, "agent_action", action.id, [("agent_task", task.id), ("goal_plan", task.id)])
        persist_sources(self.db, "agent_action", action.id, arguments)
        self.db.flush()
        self.append_event(
            task.id,
            "action_planned",
            {"capability_id": capability_id, "sequence": sequence, "risk_level": risk_level,
             **({"summary": summary} if summary else {})},
            run_id=run.id,
            action_id=action.id,
        )
        return action

    def mark_dispatched(self, action: AgentAction, run: AgentRun, *, local_read: bool) -> None:
        action.execution_run_id = run.id
        action.execution_token = str(uuid.uuid4())
        if local_read:
            action.effects = {**(action.effects or {}), "local_read": True}
        self.transition_action(action, ActionStatus.DISPATCHED.value)

    def interrupted_actions(self, task: AgentTask, reason: str) -> list[AgentAction]:
        """Settle lost read receipts under the task lock. Never infer safety from a reloaded registry."""
        actions = self.db.query(AgentAction).filter(
            AgentAction.task_id == task.id,
            AgentAction.status.in_([ActionStatus.DISPATCHED.value, ActionStatus.RUNNING.value, ActionStatus.UNKNOWN.value]),
        ).order_by(AgentAction.sequence).all()
        uncertain: list[AgentAction] = []
        for action in actions:
            if action.status == ActionStatus.UNKNOWN.value:
                uncertain.append(action)
            elif (action.effects or {}).get("local_read"):
                action.result_summary = {
                    "ok": False, "error_type": "read_receipt_unavailable", "retryable": True,
                    "side_effect_started": False, "outcome_known": True,
                    "instruction": "运行中断，未收到读取结果。仍需该内容时可重新读取。",
                }
                self.transition_action(action, ActionStatus.FAILED.value, error=reason, payload=action.result_summary)
            else:
                self.transition_action(action, ActionStatus.UNKNOWN.value, error=reason)
                uncertain.append(action)
        return uncertain

    def transition_action(
        self,
        action: AgentAction,
        status: str,
        *,
        payload: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        from aiive.forget.concurrency import acquire_forget_shared_lock
        acquire_forget_shared_lock(self.db)
        ensure_transition("action", action.status, status)
        action.status = status
        action.updated_at = utcnow()
        if status in {ActionStatus.DISPATCHED.value, ActionStatus.RUNNING.value} and action.started_at is None:
            action.started_at = utcnow()
        if status in {
            ActionStatus.SUCCEEDED.value, ActionStatus.FAILED.value,
            ActionStatus.CANCELLED.value, ActionStatus.INVALIDATED.value,
        }:
            action.completed_at = utcnow()
        if error:
            action.error_message = error[:8000]
            # No executor receipt exists for a rejected request. Persist the reason
            # with the action so both immediate delivery and restart use the same facts.
            if not action.result_summary and (status == ActionStatus.INVALIDATED.value or (
                action.started_at is None and status in {ActionStatus.FAILED.value, ActionStatus.CANCELLED.value}
            )):
                info = payload or {}
                action.result_summary = {
                    "ok": False, "side_effect_started": False, "outcome_known": True,
                    "error_type": info.get("error_type") or info.get("outcome") or error.partition(":")[0],
                    **{key: info[key] for key in ("issues", "error_code", "instruction") if key in info},
                }
        if status == ActionStatus.INVALIDATED.value and action.tool_call_id:
            payload = {**(payload or {}), "tool_call_id": action.tool_call_id}
        self.db.flush()
        self.append_event(
            action.task_id,
            f"action_{status}",
            payload or {"status": status, "capability_id": action.capability_id},
            run_id=action.execution_run_id or action.run_id,
            action_id=action.id,
        )

    def latest_checkpoint(self, task_id: str) -> AgentTaskCheckpoint | None:
        row = self.db.query(AgentTaskCheckpoint).filter(
            AgentTaskCheckpoint.task_id == task_id,
        ).order_by(AgentTaskCheckpoint.version.desc()).first()

        from aiive.task_runtime.read_repository import TaskReadRepository
        return row if row is not None and TaskReadRepository(self.db).visible_child("agent_task_checkpoint", row) else None

    def _ready_actions(self, task_id: str):
        return self.db.query(AgentAction).filter(
            AgentAction.task_id == task_id, AgentAction.status == ActionStatus.READY.value,
        ).order_by(AgentAction.sequence.asc())

    def ready_action(self, task_id: str) -> AgentAction | None:
        return self._ready_actions(task_id).first()

    def ready_actions(self, task_id: str, *, limit: int | None = None) -> list[AgentAction]:
        return self._ready_actions(task_id).limit(limit).all()

    def cancel_task(self, task_id: str, *, reason: str = "user_cancelled") -> AgentTask:
        task = self.get_task(task_id, for_update=True)
        if task is None:
            raise TaskNotFoundError("task_not_found")
        if task.status in TERMINAL_TASK_STATES:
            return task
        self.transition_task(
            task, TaskStatus.CANCELLED.value,
            event_type="task_cancelled",
            event_payload={"reason": reason},
            visibility="conversation",
        )
        pending_actions = self.db.query(AgentAction).filter(
            AgentAction.task_id == task.id,
            AgentAction.status.in_([
                ActionStatus.PLANNED.value, ActionStatus.VALIDATED.value,
                ActionStatus.AWAITING_APPROVAL.value, ActionStatus.READY.value,
            ]),
        ).order_by(AgentAction.sequence.asc()).all()
        for action in pending_actions:
            self.transition_action(
                action,
                ActionStatus.CANCELLED.value,
                payload={"reason": reason, "capability_id": action.capability_id},
                error=reason,
            )
        self.db.query(ApprovalRequest).filter(
            ApprovalRequest.task_id == task.id,
            ApprovalRequest.status == "pending",
        ).update({
            ApprovalRequest.status: "denied",
            ApprovalRequest.decision: "deny",
            ApprovalRequest.error_message: reason,
            ApprovalRequest.decided_at: utcnow(),
            ApprovalRequest.completed_at: utcnow(),
        }, synchronize_session=False)
        from aiive.tools.shell_sessions import cancel_task_sessions

        cancel_task_sessions(task.id)
        self._settle_cancelled_run(task, reason=reason)
        for (child_id,) in self.db.query(AgentTask.id).filter(
            AgentTask.parent_task_id == task.id, AgentTask.status.notin_(TERMINAL_TASK_STATES),
        ).order_by(AgentTask.id):
            if self.get_task(child_id) is not None:
                self.cancel_task(child_id, reason="parent_task_cancelled")
        self.checkpoint(task.id, reason="cancelled")
        from aiive.experience.capture import enqueue_capture

        enqueue_capture(self.db, task=task, trace_id=task.id)
        return task

    def _settle_cancelled_run(self, task: AgentTask, *, reason: str) -> None:
        """立即结束 Run；在途动作仍可在原租约内上报结果。"""
        run = self.db.get(AgentRun, task.current_run_id) if task.current_run_id else None
        if run is None or run.status != RunStatus.RUNNING.value:
            return
        in_flight = self.db.query(AgentAction.id).filter(
            AgentAction.task_id == task.id,
            AgentAction.status.in_((ActionStatus.DISPATCHED.value, ActionStatus.RUNNING.value)),
        ).first()
        self.finish_run(
            run, status=RunStatus.INTERRUPTED.value, error="task_cancelled",
            summary={"cancelled": reason}, token_usage=run.token_usage, model=run.model,
            preserve_lease=in_flight is not None,
        )

    def supersede_pending(self, task: AgentTask) -> bool:
        """Called under the task lock. Never touch a dispatched or uncertain operation."""
        pending = self.db.query(AgentAction).filter(
            AgentAction.task_id == task.id,
            AgentAction.status.in_((ActionStatus.READY.value, ActionStatus.AWAITING_APPROVAL.value)),
        ).order_by(AgentAction.sequence).all()
        if not pending:
            return False
        reason = "superseded_by_input"
        for action in pending:
            self.transition_action(action, ActionStatus.INVALIDATED.value, error=reason,
                                   payload={"reason": reason, "capability_id": action.capability_id})
        for approval in self.db.query(ApprovalRequest).filter(
            ApprovalRequest.task_id == task.id, ApprovalRequest.status == "pending",
            ApprovalRequest.action_id.in_([action.id for action in pending]),
        ).with_for_update():
            approval.status = "failed"
            approval.error_message = reason
            approval.decided_at = approval.completed_at = utcnow()
            self.append_event(task.id, "approval_invalidated", {"approval_id": approval.id, "reason": reason})
        return True

    def send_input(self, task_id: str, content: str, *, user_event_id: str = "") -> AgentTask:
        task = self.get_task(task_id, for_update=True)
        if task is None:
            raise TaskNotFoundError("task_not_found")
        if task.status in TERMINAL_TASK_STATES:
            raise TaskTerminalError("task_terminal")
        from aiive.task_runtime.read_repository import record_input_source
        from aiive.forget.durable_sources import persist_sources
        source_id = record_input_source(self.db, task, {"content": content}, user_event_id)
        persist_sources(self.db, "agent_task", task.id, {"source_event_id": source_id})
        self.db.flush()
        state = dict(task.task_state or {})
        inputs = list(state.get("inputs") or [])
        arrived_at = utcnow().isoformat()
        inputs.append({"content": content, "created_at": arrived_at})
        state["inputs"] = inputs[-50:]
        task.task_state = state
        self.append_event(
            task.id, "user_input_received", {"content": content}, visibility="task",
        )
        # A superseded operation no longer needs its device or approval. Unknown
        # outcomes still belong to reconciliation and cannot be resumed by text.
        if task.status in {TaskStatus.BLOCKED_APPROVAL.value, TaskStatus.BLOCKED_NODE.value} and self.supersede_pending(task):
            self.transition_task(task, TaskStatus.QUEUED.value)
            self.enqueue_run(task, trigger="user_input")
        elif task.status == TaskStatus.BLOCKED_USER.value and not state.get("resume_requirements"):
            from aiive.db.models import AgentTaskWatch

            for watch in self.db.query(AgentTaskWatch).filter_by(task_id=task.id, status="active"):
                watch.status = "paused"
                if watch.watch_type == "event":
                    watch.cursor = {**(watch.cursor or {}), "paused_by_input_at": arrived_at}
            task.wake_at = None
            self.transition_task(task, TaskStatus.QUEUED.value)
            self.enqueue_run(task, trigger="user_input")
        else:
            task.version += 1
        self.checkpoint(task.id, reason="user_input")
        return task

    def resume(self, task_id: str, version: int, confirmations: list[str]) -> AgentTask:
        task = self.get_task(task_id, for_update=True)
        if task is None:
            raise TaskNotFoundError("task_not_found")
        if task.version != version:
            raise ValueError("task_version_changed")
        if task.status not in {"failed", "partial", "blocked_user"}:
            raise ValueError("task_not_paused_or_failed")
        state = dict(task.task_state or {})
        if set(confirmations) != set(state.get("resume_requirements") or []):
            raise ValueError("migration_confirmations_required")
        from aiive.db.models import AgentTaskWatch
        for watch in self.db.query(AgentTaskWatch).filter_by(task_id=task.id, status="active"):
            watch.status = "paused"
        for key in ("resume_requirements", "budget_pause", "execution_pause", "quota_window"):
            state.pop(key, None)
        if task.status in {"failed", "partial"}:
            state["reopened"] = True
            for key in ("pending_report", "validation_failures", "validation_feedback", "validation_messages"):
                state.pop(key, None)
            task.completed_at = None
            task.last_error = None
            task.report = {}
        task.wake_at = None
        task.task_state = state
        self.transition_task(task, TaskStatus.QUEUED.value, event_type="task_resumed",
                             event_payload={"confirmed": confirmations, "previous_status": task.status},
                             visibility="conversation")
        self.enqueue_run(task, trigger="user_resume")
        self.checkpoint(task.id, reason="user_resume")
        return task

    def summary(self, task: AgentTask) -> dict[str, Any]:
        """Task 列表的轻量投影；避免对每张卡片查询完整时间线。"""
        from aiive.task_runtime.read_repository import TaskReadRepository, TaskContentUnavailable
        if not TaskReadRepository(self.db).task_visible(task):
            raise TaskContentUnavailable("task_unavailable")
        return {
            "id": task.id,
            "thread_id": task.thread_id,
            "title": task.title,
            "goal": task.goal,
            "status": task.status,
            "executor_type": task.executor_type,
            "target_node_id": task.target_node_id,
            "usage": task.usage or {},
            "report": task.report,
            "last_error": task.last_error,
            "created_at": task.created_at,
            "updated_at": task.updated_at,
            "completed_at": task.completed_at,
            "action_count": int((task.usage or {}).get("actions", 0)),
        }

    def detail(
        self,
        task: AgentTask,
        *,
        include_events: bool = True,
        event_limit: int = 500,
    ) -> dict[str, Any]:
        from aiive.task_runtime.read_repository import TaskReadRepository, TaskContentUnavailable
        from aiive.task_runtime.subagents import list_subagents
        reader = TaskReadRepository(self.db)
        if not reader.task_visible(task):
            raise TaskContentUnavailable("task_unavailable")
        result: dict[str, Any] = {
            "id": task.id,
            "thread_id": task.thread_id,
            "title": task.title,
            "goal": task.goal,
            "status": task.status,
            "executor_type": task.executor_type,
            "target_node_id": task.target_node_id,
            "task_brief": task.task_brief or {},
            "task_state": task.task_state or {},
            "usage": task.usage or {},
            "report": task.report,
            "last_error": task.last_error,
            "created_at": task.created_at,
            "updated_at": task.updated_at,
            "completed_at": task.completed_at,
            "parent_task_id": task.parent_task_id if task.parent_task_id and reader.get_task(task.parent_task_id) else None,
            "subagents": list_subagents(reader, task),
        }
        result["runs"] = [
            {
                "id": run.id, "run_index": run.run_index, "trigger": run.trigger,
                "status": run.status, "model": run.model, "token_usage": run.token_usage or {},
                "started_at": run.started_at, "completed_at": run.completed_at,
            }
            for run in reader.filter_children("agent_run", self.db.query(AgentRun).filter(AgentRun.task_id == task.id).order_by(AgentRun.run_index.asc()).all())
        ]
        result["actions"] = [
            {
                "id": action.id, "sequence": action.sequence,
                "run_id": action.run_id, "execution_run_id": action.execution_run_id,
                "capability_id": action.capability_id, "status": action.status,
                "risk_level": action.risk_level, "requires_approval": action.requires_approval,
                "arguments": action.arguments, "result_summary": action.result_summary,
                "evidence_refs": action.evidence_refs or [], "error": action.error_message,
                "created_at": action.created_at, "completed_at": action.completed_at,
            }
            for action in reader.filter_children("agent_action", self.db.query(AgentAction).filter(AgentAction.task_id == task.id).order_by(AgentAction.sequence.asc()).all())
        ]
        result["evidence"] = [
            {
                "id": item.id, "action_id": item.action_id, "kind": item.kind,
                "summary": item.summary, "mime_type": item.mime_type,
                "content_size": item.content_size, "content_hash": item.content_hash,
                "stored": bool(item.object_key), "created_at": item.created_at,
            }
            for item in reader.filter_children("task_evidence", self.db.query(TaskEvidence).filter(TaskEvidence.task_id == task.id).order_by(TaskEvidence.created_at.asc()).all())
        ]
        result["artifacts"] = [
            {
                "id": item.id, "action_id": item.action_id, "name": item.name,
                "artifact_type": item.artifact_type, "summary": item.summary,
                "mime_type": item.mime_type, "content_size": item.content_size,
                "content_hash": item.content_hash, "created_at": item.created_at,
            }
            for item in reader.filter_children("task_artifact", self.db.query(TaskArtifact).filter(TaskArtifact.task_id == task.id).order_by(TaskArtifact.created_at.asc()).all())
        ]
        visible_action_ids = {item["id"] for item in result["actions"] if isinstance(item["id"], str)}
        result["approvals"] = [
            {
                "id": item.id, "action_id": item.action_id, "tool_name": item.tool_name,
                "status": item.status, "risk_snapshot": item.risk_snapshot,
                "preconditions": item.preconditions, "effects": item.effects,
                "expires_at": item.expires_at, "created_at": item.created_at,
            }
            for item in self.db.query(ApprovalRequest).filter(ApprovalRequest.task_id == task.id).order_by(ApprovalRequest.created_at.asc()).all()
            if item.action_id in visible_action_ids
        ]
        if include_events:
            from aiive.task_runtime.conversation import CONVERSATION_EVENT_TYPES
            event_limit = max(1, min(2000, event_limit))
            events = self.db.query(AgentTaskEvent).filter(
                AgentTaskEvent.task_id == task.id,
                AgentTaskEvent.event_type.notin_(CONVERSATION_EVENT_TYPES),
            ).order_by(AgentTaskEvent.sequence.desc()).limit(event_limit).all()
            result["events"] = [
                {
                    "id": event.id, "sequence": event.sequence,
                    "event_type": event.event_type, "visibility": event.visibility,
                    "run_id": event.run_id, "action_id": event.action_id,
                    "payload": event.payload or {}, "created_at": event.created_at,
                }
                for event in reader.filter_children("agent_task_event", list(reversed(events)))
            ]
        return result


def recover_stale_tasks(db: Session, *, now: datetime | None = None) -> int:
    """服务重启/租约过期恢复：不重放未知 Action，只收敛到安全状态。

    活跃 Task 与已取消 Task 走不同分支：前者可以重新排队，后者必须保持
    cancelled 终态（见 recover_cancelled_execution）。
    """
    now = now or utcnow()
    return _recover_stale_active_tasks(db, now=now) + recover_cancelled_execution(db, now=now)


def _recover_stale_active_tasks(db: Session, *, now: datetime) -> int:
    """dispatching/running 的 Task：未知副作用进入对账，其余重新排队。"""
    recovered = 0
    candidates = db.query(AgentTask).filter(
        AgentTask.status.in_([
            TaskStatus.DISPATCHING.value, TaskStatus.RUNNING.value,
        ])
    ).with_for_update(skip_locked=True).all()
    repo = TaskRepository(db)
    for task in candidates:
        run = db.get(AgentRun, task.current_run_id) if task.current_run_id else None
        lease = run.lease_expires_at if run else None
        if lease is not None and lease.tzinfo is None:
            lease = lease.replace(tzinfo=timezone.utc)
        if run is not None and run.status == RunStatus.RUNNING.value and lease and lease > now:
            continue
        uncertain = repo.interrupted_actions(task, "worker_lease_expired")
        if run is not None and run.status == RunStatus.RUNNING.value:
            repo.finish_run(run, status=RunStatus.INTERRUPTED.value, error="worker_lease_expired",
                            preserve_lease=bool(uncertain))
        if uncertain:
            if task.status != TaskStatus.RECONCILING.value:
                if task.status == TaskStatus.DISPATCHING.value:
                    repo.transition_task(task, TaskStatus.RUNNING.value)
                repo.transition_task(task, TaskStatus.RECONCILING.value)
            repo.append_event(task.id, "task_reconciliation_required", {
                "action_id": uncertain[0].id, "action_ids": [action.id for action in uncertain],
            })
        else:
            # dispatching/running/reconciling -> queued；reconciling 可直接 queued。
            if task.status == TaskStatus.DISPATCHING.value:
                repo.transition_task(task, TaskStatus.QUEUED.value)
            elif task.status in {TaskStatus.RUNNING.value, TaskStatus.RECONCILING.value}:
                repo.transition_task(task, TaskStatus.QUEUED.value)
            repo.enqueue_run(task, trigger="recovery")
            repo.append_event(task.id, "task_recovered", {"reason": "worker_lease_expired"})
        repo.checkpoint(task.id, reason="recovery")
        recovered += 1
    return recovered


def recover_cancelled_execution(db: Session, *, now: datetime | None = None) -> int:
    """取消后的 Worker 崩溃恢复：Task 保持 cancelled，只收敛 Run 与 Action。

    取消后 Worker 可能在工具执行期间崩溃，留下 running Run 与 dispatched /
    running Action。只读文件操作可以结算为读取失败，其余未确认操作进入
    unknown。Task 不回到 queued/reconciling，也不重新创建执行 Job、不重放
    任何未知副作用。已有 UNKNOWN Action 保持 UNKNOWN；重复执行不会重复
    产生终态事件（Run 已收敛且没有未完成 Action 时直接跳过）。
    """
    now = now or utcnow()
    recovered = 0
    # 已取消任务会保留 current_run_id 作为历史。只有运行或动作还在途时才需要恢复。
    running = db.query(AgentRun.id).filter(
        AgentRun.id == AgentTask.current_run_id,
        AgentRun.status == RunStatus.RUNNING.value,
    ).exists()
    in_flight = db.query(AgentAction.id).filter(
        AgentAction.task_id == AgentTask.id,
        AgentAction.status.in_([ActionStatus.DISPATCHED.value, ActionStatus.RUNNING.value]),
    ).exists()
    candidates = db.query(AgentTask).filter(
        AgentTask.status == TaskStatus.CANCELLED.value,
        AgentTask.current_run_id.isnot(None),
        running | in_flight,
    ).with_for_update(skip_locked=True).all()
    from aiive.task_runtime.read_repository import TaskReadRepository

    reader = TaskReadRepository(db)
    repo = TaskRepository(db)
    for task in candidates:
        if not reader.task_visible(task):
            # 已遗忘的 Task 由 Forget 级联清理，恢复流程不读取隐藏内容。
            continue
        run = db.get(AgentRun, task.current_run_id) if task.current_run_id else None
        active_run = (
            run if run is not None and run.status == RunStatus.RUNNING.value else None
        )
        if run is not None and run.lease_expires_at is not None and as_utc(run.lease_expires_at) > now:
            # 已取消的 Run 可处于 interrupted，但在途动作仍可在租约内回报。
            continue
        uncertain = repo.interrupted_actions(task, "cancelled_worker_lease_expired")
        unknown_ids = [action.id for action in uncertain]
        if active_run is not None:
            repo.finish_run(
                active_run,
                status=RunStatus.INTERRUPTED.value,
                summary={"cancelled_with_unconfirmed_actions": unknown_ids},
                error="cancelled_worker_lease_expired",
                preserve_lease=bool(uncertain),
            )
        repo.append_event(
            task.id,
            "cancelled_execution_recovered",
            {
                "reason": "cancelled_worker_lease_expired",
                "run_id": run.id if run is not None else None,
                "action_ids": unknown_ids,
                "task_status": task.status,
            },
            visibility="conversation",
        )
        repo.checkpoint(
            task.id, reason="cancelled_execution_recovery",
            pending_action_refs=unknown_ids,
        )
        recovered += 1
    return recovered


def reconcile_queued_tasks(db: Session, *, limit: int = 100) -> int:
    """为没有活跃 Outbox 唤醒的 queued Task 补发新 Job。"""
    candidates = db.query(AgentTask.id).filter(
        AgentTask.status == TaskStatus.QUEUED.value,
    ).order_by(AgentTask.priority.desc(), AgentTask.updated_at.asc()).limit(limit).all()
    repo = TaskRepository(db)
    enqueued = 0
    for (task_id,) in candidates:
        task = repo.get_task(task_id, for_update=True)
        if task is None or task.status != TaskStatus.QUEUED.value:
            continue
        active = db.query(OutboxJob.id).filter(
            OutboxJob.job_type == "agent_task_run",
            OutboxJob.status.in_(["pending", "running"]),
            OutboxJob.operation_id.like(f"agent_task_run:{task.id}:%"),
        ).first()
        if active is not None:
            continue
        repo.enqueue_run(task, trigger=f"reconcile_v{task.version}")
        # 每个版本只留一条补发记录，避免同一 Task 的事件流被重复唤醒淹没。
        repo.append_event(task.id, "task_wakeup_reconciled", {"version": task.version},
                          dedupe_key=f"task_wakeup_reconciled:v{task.version}")
        enqueued += 1
    return enqueued


def fail_exhausted_task(db: Session, task_id: str, *, error: str, job_id: str) -> AgentTask | None:
    """唤醒重试耗尽：任务进入失败终态，并走正常的终态通知（Main Agent 唤醒）。

    只有仍处于可执行状态的任务会被终止；已阻塞、已终结或来源不可见的任务保持原状。
    """
    repo = TaskRepository(db)
    task = repo.get_task(task_id, for_update=True)
    if task is None or task.status not in {
        TaskStatus.QUEUED.value, TaskStatus.DISPATCHING.value, TaskStatus.RUNNING.value,
    }:
        return None
    run = db.get(AgentRun, task.current_run_id) if task.current_run_id else None
    if (run is not None and run.status == RunStatus.RUNNING.value
            and run.lease_expires_at is not None and as_utc(run.lease_expires_at) > utcnow()):
        return None
    if db.query(OutboxJob.id).filter(
        OutboxJob.id != job_id, OutboxJob.job_type == "agent_task_run",
        OutboxJob.status.in_(("pending", "running")), OutboxJob.payload["task_id"].as_string() == task_id,
    ).first():
        return None
    unsettled = db.query(AgentAction).filter(
        AgentAction.task_id == task.id,
        AgentAction.status.in_([
            ActionStatus.DISPATCHED.value, ActionStatus.RUNNING.value, ActionStatus.UNKNOWN.value,
        ]),
    ).first()
    if unsettled is not None:
        # 存在副作用未确认的动作：不能宣布失败终态，交给对账流程。
        return None
    for action in db.query(AgentAction).filter(
        AgentAction.task_id == task.id,
        AgentAction.status.in_([
            ActionStatus.PLANNED.value, ActionStatus.VALIDATED.value,
            ActionStatus.AWAITING_APPROVAL.value, ActionStatus.READY.value,
        ]),
    ).all():
        repo.transition_action(action, ActionStatus.CANCELLED.value, error="run_retries_exhausted")
    if run is not None and run.status == RunStatus.RUNNING.value:
        repo.finish_run(run, status=RunStatus.FAILED.value, error=error[:8000])
    report = TaskReport(
        status="failed",
        summary="任务唤醒连续失败，已停止自动重试。",
        unresolved=["run_retries_exhausted"],
        stop_reason="run_retries_exhausted",
    ).model_dump(mode="json", exclude_none=True)
    if task.status == TaskStatus.DISPATCHING.value:
        repo.transition_task(task, TaskStatus.RUNNING.value)
    repo.transition_task(task, TaskStatus.VERIFYING.value)
    repo.transition_task(
        task, TaskStatus.FAILED.value, report=report, error=error[:8000],
        event_type="task_completed", event_payload=report, visibility="conversation",
    )
    repo.append_event(task.id, "run_retries_exhausted", {"job_id": job_id, "error": error[:1000]},
                      visibility="conversation")
    repo.checkpoint(task.id, reason="run_retries_exhausted")
    return task
