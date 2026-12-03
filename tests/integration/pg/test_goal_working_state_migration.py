"""Exercise a real pre-b76f4315e210 PostgreSQL database, including a post-upgrade wake."""
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from aiive.config import settings
from aiive.db.models import AgentAction, AgentRun, AgentTask, AgentTaskWatch, Thread
from aiive.task_runtime.repository import TaskRepository
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.task_runtime.schemas import ActionProposal
from tests.unit.backend.test_persistent_task_runtime import SequenceAgent


def test_goal_schema_upgrade_and_resume(pg_engine, monkeypatch):
    name = "migration_" + uuid4().hex
    url = pg_engine.url.set(database=name)
    with pg_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
        admin.execute(text(f"CREATE DATABASE {name}"))
    engine = create_engine(url)
    try:
        monkeypatch.setattr(settings, "database_url", url.render_as_string(hide_password=False))
        config = Config("alembic.ini")
        command.upgrade(config, "21c785dab4e9")
        plans = {}
        with Session(engine) as db:
            db.add(Thread(id="t"))
            db.flush()
            for key, status, step_status, kind in (
                ("active", "active", "running", "scheduled"), ("paused", "paused", "pending", "scheduled"),
                ("input", "active", "waiting_user", "question"), ("approval", "active", "pending", "approval_required"),
                ("unknown", "active", "running", "scheduled"),
            ):
                plans[key] = {"revision": 1, "status": status, "summary": "Track result", "timezone": "Asia/Shanghai",
                              "deadline": "2029-12-01", "reminder": {"time": "08:00"},
                              "steps": [{"id": "step1", "kind": kind, "status": step_status,
                                         "trigger": {"event_types": ["updated"]}, "next_due_at": "2028-01-01"}]}
                db.add(AgentTask(id=key, thread_id="t", goal="wait for results", title=key,
                                 status="queued" if key in {"active", "unknown"} else "blocked_user",
                                 task_state={"goal": plans[key], "plan": ["previous note"]},
                                 budgets={"max_actions": 7}, usage={"actions": 41}))
                db.flush()
                from aiive.forget.durable_sources import persist_sources
                from aiive.task_runtime.read_repository import record_input_source

                task = db.get(AgentTask, key)
                origin = record_input_source(db, task, {"goal": task.goal})
                persist_sources(db, "agent_task", key, {"source_event_id": origin})
                db.add(AgentTaskWatch(task_id=key, watch_type="time", status="active", config={"goal_step_id": "step1"}))
            run = AgentRun(task_id="unknown", run_index=1)
            db.add(run)
            db.flush()
            for idx, status in enumerate(("unknown", "ready"), 1):
                db.add(AgentAction(task_id="unknown", run_id=run.id, sequence=idx, capability_id="read_file",
                                   arguments_hash="args", descriptor_hash="def", idempotency_key=str(idx), status=status))
            db.commit()
        command.upgrade(config, "head")
        with Session(engine) as db:
            repo = TaskRepository(db)
            for key, plan in plans.items():
                task = db.get(AgentTask, key)
                assert task.task_state["plan"] == ["previous note"]
                assert task.task_state["imported_goal"] == plan
                assert task.task_state["quota_window"]["baseline"]["actions"] == task.usage["actions"] == 41
                assert task.budgets == {"period": "day", "max_actions": 7}
                assert db.query(AgentTaskWatch).filter_by(task_id=key).one().status == "paused"
            for key, required in (("input", "input:step1"), ("paused", "goal:paused"), ("approval", "approval:step1")):
                task = db.get(AgentTask, key)
                with pytest.raises(ValueError, match="migration_confirmations_required"):
                    repo.resume(key, task.version, [])
                repo.resume(key, task.version, [required])
            actor = SequenceAgent(ActionProposal(decision="update_plan", plan=["new notes"]),
                                  ActionProposal(decision="ask_user", question="ready?"))
            assert PersistentTaskRuntime(db, agent_executor=actor).run("active")["status"] == "blocked_user"
            task = db.get(AgentTask, "active")
            assert task.task_state["interrupted_goal_steps"] == ["step1"]
            assert task.task_state["plan"] == ["new notes"] and task.task_state["imported_goal"] == plans["active"]
            assert PersistentTaskRuntime(db, agent_executor=SequenceAgent()).run("unknown")["status"] == "reconciling"
            assert [a.status for a in db.query(AgentAction).order_by(AgentAction.sequence)] == ["unknown", "ready"]
    finally:
        engine.dispose()
        with pg_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as admin:
            admin.execute(text(f"DROP DATABASE {name} WITH (FORCE)"))
