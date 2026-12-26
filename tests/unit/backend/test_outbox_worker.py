"""Phase 0.5B OutboxWorker 基础单元测试。"""
import uuid

import pytest
from aiive.db.models import OutboxJob
from aiive.worker.outbox_worker import OutboxWorker
from aiive.worker.handler_registry import HandlerRegistry
from aiive.worker.outbox_heartbeat import ActiveClaimRegistry
from aiive.worker.outbox_dto import HandlerResult, HandlerOutcome, ClaimedJob


def _make_worker(allow=None):
    reg = HandlerRegistry()
    reg.register("test_job", lambda cj: HandlerResult(outcome=HandlerOutcome.COMPLETED), frozenset([1]))
    reg.register("core_memory_refresh", lambda cj: HandlerResult(outcome=HandlerOutcome.COMPLETED), frozenset([1]))
    claims = ActiveClaimRegistry()
    w = OutboxWorker(worker_id=f"test-{uuid.uuid4().hex[:8]}", registry=reg, claims=claims)
    if allow is not None:
        w._enabled_types = allow
    else:
        w._enabled_types = frozenset(["test_job", "core_memory_refresh"])
    return w


class TestOutboxWorker:
    def test_enqueue_creates_pending_job(self, db_session):
        w = _make_worker()
        job = w.enqueue(db_session, "test_job", {"key": "value"}, trace_id="t1")
        db_session.flush()
        assert job.status == "pending"
        assert job.payload == {"key": "value"}

    def test_enqueue_with_operation_id(self, db_session):
        w = _make_worker()
        job = w.enqueue(db_session, "test_job", {}, operation_id="op-1")
        db_session.flush()
        assert job.operation_id == "op-1"

    def test_multiple_enqueue(self, db_session):
        w = _make_worker()
        for i in range(3):
            w.enqueue(db_session, "test_job", {"i": i})
        db_session.commit()
        assert db_session.query(OutboxJob).count() == 3

    def test_claim_one(self, db_session, monkeypatch):
        monkeypatch.setattr("aiive.worker.outbox_worker.SessionLocal", lambda: db_session)
        w = _make_worker(allow=frozenset(["test_job"]))
        w.enqueue(db_session, "test_job", {"msg": "hello"})
        db_session.commit()
        claimed = w.claim_one()
        assert claimed is not None
        assert claimed.job_type == "test_job"

    def test_enqueue_rejects_disabled(self, db_session):
        w = _make_worker(allow=frozenset(["allowed_only"]))
        with pytest.raises(ValueError, match="enabled allowlist"):
            w.enqueue(db_session, "test_job", {})

    def test_agent_task_retry_exhaustion_publishes_a_terminal_result(self, db_session, monkeypatch):
        from aiive.db.models import AgentTask, AgentTaskEvent, Thread
        from aiive.task_runtime.repository import TaskRepository, reconcile_queued_tasks
        from tests.support import persist_running_job

        thread = Thread(title="Retry exhaustion")
        db_session.add(thread)
        db_session.flush()
        task = TaskRepository(db_session).create_task(thread_id=thread.id, goal="Test retry exhaustion", enqueue=False)
        task_id = task.id
        claimed = persist_running_job(
            db_session, job_type="agent_task_run", payload={"task_id": task_id}, max_retries=1,
        )
        monkeypatch.setattr("aiive.worker.outbox_worker.SessionLocal", lambda: db_session)
        _make_worker()._retry_or_deadletter(claimed, "temporary service repeatedly failed")

        assert db_session.get(OutboxJob, claimed.id).status == "deadletter"
        task = db_session.get(AgentTask, task_id)
        assert task.status == "failed" and task.report["stop_reason"] == "run_retries_exhausted"
        terminal = db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="task_completed").one()
        assert terminal.visibility == "conversation"
        assert reconcile_queued_tasks(db_session) == 0


def test_late_outbox_poll_keeps_both_shards_scheduled(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from apscheduler.schedulers.background import BackgroundScheduler
    from aiive.worker import scheduler_daemon as daemon
    from aiive.worker.job_types import ENABLED_OUTBOX_JOB_TYPES

    scheduler = BackgroundScheduler()
    monkeypatch.setattr(daemon, "scheduler", scheduler)
    monkeypatch.setattr(daemon, "_outbox_worker", _make_worker())
    daemon.schedule_outbox_poll()
    jobs = {job.id: job for job in scheduler.get_jobs()}
    assert jobs["tool_operation_poll"].kwargs["only_types"] == {"tool_operation"}
    assert jobs["outbox_poll"].kwargs["only_types"] == ENABLED_OUTBOX_JOB_TYPES - {"tool_operation"}
    now = datetime.now(timezone.utc)
    for job in jobs.values():
        assert job.max_instances == 1 and job.coalesce and job.misfire_grace_time is None
        first = job.trigger.get_next_fire_time(None, now)
        # No callback ran at the first deadline. A one-shot trigger would return None.
        following = job.trigger.get_next_fire_time(first, first + timedelta(minutes=1))
        assert following is not None and following > first
