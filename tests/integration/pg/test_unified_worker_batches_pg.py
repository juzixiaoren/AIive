"""PostgreSQL contract for atomic staging and independent execution sessions."""
from threading import Barrier

from aiive.db.models import AgentAction, TaskEvidence
from aiive.tools.workspace_files import ReadFileTool
from aiive.worker import outbox_execution_auth as auth
from tests.integration.backend.test_unified_worker_batches import FINISH, call, describe, make_task, request, runtime


def test_parallel_workspace_reads_observe_committed_intents_before_any_execution(
    pg_sessionmaker, pg_engine, tmp_path, monkeypatch,
):
    roots = [tmp_path / name for name in ("alpha", "beta")]
    for root in roots:
        root.mkdir()
        (root / "item.txt").write_text(root.name, encoding="utf-8")
    barrier = Barrier(2, timeout=10)
    original = ReadFileTool._run

    def synchronize(self, path, ctx=None, **ranges):
        action_id = ctx.action_id
        with pg_sessionmaker() as verifier:
            action = verifier.get(AgentAction, action_id)
            rows = verifier.query(AgentAction).filter_by(task_id=action.task_id).order_by(AgentAction.sequence).all()
            assert [(row.workspace_id, row.status) for row in rows] == [("alpha", "dispatched"), ("beta", "dispatched")]
            assert len({row.execution_token for row in rows}) == 2
        barrier.wait()
        return original(self, path, ctx=ctx, **ranges)

    monkeypatch.setattr(ReadFileTool, "_run", synchronize)
    monkeypatch.setattr(auth, "get_engine", lambda: pg_engine)
    with auth.shared_execution_authorization(), pg_sessionmaker() as db:
        task = make_task(db, roots, [request(root, root.name) for root in roots])
        worker = runtime(db, *describe("read_file"), [
            call("read_file", "alpha", path="item.txt"),
            call("read_file", "beta", path="item.txt"),
        ], FINISH)
        result = worker.run(task.id)
        task_id = task.id
        assert result["status"] == "succeeded"
    with pg_sessionmaker() as db:
        rows = db.query(AgentAction).filter_by(task_id=task_id).order_by(AgentAction.sequence).all()
        assert [(row.workspace_id, row.status) for row in rows] == [("alpha", "succeeded"), ("beta", "succeeded")]
        evidence = db.query(TaskEvidence).filter_by(task_id=task_id).all()
        assert {item.action_id for item in evidence} == {row.id for row in rows}
        assert {item.inline_payload["result"]["content"].strip() for item in evidence} == {"alpha", "beta"}


def test_postgres_redacts_derived_capability_and_its_version(pg_session):
    from aiive.db.models import Capability, CapabilityVersion, Event, Thread
    from aiive.forget.content_scope import ContentScope
    from aiive.forget.durable_sources import persist_sources
    from aiive.task_runtime.repository import utcnow
    from aiive.tools.derived_capabilities import load_json_transforms, scrub_derived_capabilities
    from aiive.tools.registry import ToolRegistry, compute_descriptor_hash

    thread = Thread(title="Derived tool")
    pg_session.add(thread)
    pg_session.flush()
    event = Event(thread_id=thread.id, trace_id=thread.id, event_type="user_message", payload={"content": "counts"})
    definition = {"description": "Count items", "expression": "length(items)", "language": "jmespath"}
    digest = compute_descriptor_hash(definition)
    name = f"json_transform:count_items:{digest}"
    capability = Capability(capability_id=name, name="count_items", definition=definition,
                            state="active", descriptor_hash=digest)
    pg_session.add_all([event, capability])
    pg_session.flush()
    version = CapabilityVersion(capability_id=capability.id, version=digest, descriptor_hash=digest,
                                definition_snapshot=definition, state="active")
    pg_session.add(version)
    persist_sources(pg_session, "capability", capability.id, {"source_event_id": event.id})
    pg_session.commit()
    registry = ToolRegistry()
    load_json_transforms(pg_session, registry)
    assert registry.get(name) is not None

    scope = ContentScope("operation", "history_only", "event", utcnow(), event_ids={event.id})
    assert scrub_derived_capabilities(pg_session, scope) == 1
    pg_session.commit()
    registry = ToolRegistry()
    load_json_transforms(pg_session, registry)
    assert registry.get(name) is None
    assert capability.definition == {} and version.definition_snapshot == {}
