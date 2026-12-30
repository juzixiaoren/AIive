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
    from aiive.config import settings

    monkeypatch.setattr(settings, "db_pool_size", 6)
    (roots[0] / "item.txt").write_text("alpha\ngamma\n", encoding="utf-8")
    barrier = Barrier(3, timeout=10)
    original = ReadFileTool.execute

    def synchronize(self, context, arguments):
        action_id = context.run_context.action_id
        with pg_sessionmaker() as verifier:
            action = verifier.get(AgentAction, action_id)
            rows = verifier.query(AgentAction).filter_by(task_id=action.task_id).order_by(AgentAction.sequence).all()
            assert [(row.arguments["path"], row.status) for row in rows] == [
                (str(roots[0] / "item.txt"), "dispatched"), (str(roots[1] / "item.txt"), "dispatched"),
                (str(roots[0] / "item.txt"), "dispatched"),
            ]
            assert len({row.execution_token for row in rows}) == 3
        barrier.wait()
        return original(self, context, arguments)

    monkeypatch.setattr(ReadFileTool, "execute", synchronize)
    monkeypatch.setattr(auth, "get_engine", lambda: pg_engine)
    with auth.shared_execution_authorization(), pg_sessionmaker() as db:
        task = make_task(db, roots, [request(root, root.name) for root in roots])
        worker = runtime(db, *describe("read_file"), [
            call("read_file", path=str(roots[0] / "item.txt"), start_line=1, end_line=1),
            call("read_file", path=str(roots[1] / "item.txt")),
            call("read_file", path=str(roots[0] / "item.txt"), start_line=2, end_line=2),
        ], FINISH)
        result = worker.run(task.id)
        task_id = task.id
        assert result["status"] == "succeeded"
    with pg_sessionmaker() as db:
        rows = db.query(AgentAction).filter_by(task_id=task_id).order_by(AgentAction.sequence).all()
        assert [(row.arguments["path"], row.status) for row in rows] == [
            (str(roots[0] / "item.txt"), "succeeded"), (str(roots[1] / "item.txt"), "succeeded"),
            (str(roots[0] / "item.txt"), "succeeded"),
        ]
        evidence = db.query(TaskEvidence).filter_by(task_id=task_id).all()
        assert {item.action_id for item in evidence} == {row.id for row in rows}
        assert {item.inline_payload["result"]["content"].strip() for item in evidence} == {"alpha", "beta", "gamma"}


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



def test_simultaneous_approval_and_policy_wake_dispatch_once(pg_sessionmaker, pg_engine, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from aiive.control.approval_service import TaskApprovalService
    from aiive.control.tool_trust import ToolTrustPolicy
    from aiive.db.models import ApprovalRequest
    from aiive.task_runtime.runtime import PersistentTaskRuntime
    from tests.support import ScriptedWorkerAgent, worker_call
    from tests.unit.backend.test_persistent_task_runtime import _task, _thread

    original_approval = ToolTrustPolicy.approval_reason

    def require_write_approval(self, tool, arguments, *, scoped=False, worker_local=False):
        if self.mode != "full_trust" and tool.safety.capability_id == "write_file":
            return "file_mutation_requires_approval"
        return original_approval(self, tool, arguments, scoped=scoped, worker_local=worker_local)

    monkeypatch.setattr(ToolTrustPolicy, "approval_reason", require_write_approval)
    monkeypatch.setattr(auth, "get_engine", lambda: pg_engine)
    selected = tmp_path / "selected"
    selected.mkdir()
    with auth.shared_execution_authorization(), pg_sessionmaker() as db:
        task = _task(db, _thread(db), task_brief={"scope": {"capability_policy": "unified"}})
        task_id = task.id
        pending = PersistentTaskRuntime(db, agent_executor=ScriptedWorkerAgent(worker_call("write_file", {"path": str(tmp_path / "only.txt"), "content": "once"}))).run(task_id)
        assert pending["status"] == "blocked_approval"
        ToolTrustPolicy.save(db, "full_trust", None)
        db.commit()

    barrier = Barrier(2, timeout=10)

    def resolve(manually):
        with pg_sessionmaker() as db:
            service = TaskApprovalService(db)
            barrier.wait()
            if manually:
                try:
                    service.decide(pending["approval_id"], "approve")
                except ValueError as error:
                    assert str(error) == "task_not_waiting_approval:queued"
            else:
                service.wake_for_full_trust()
            db.commit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        for future in [pool.submit(resolve, True), pool.submit(resolve, False)]:
            future.result(timeout=15)

    with auth.shared_execution_authorization(), pg_sessionmaker() as db:
        assert TaskApprovalService(db).wake_for_full_trust() == 0
        result = PersistentTaskRuntime(db, agent_executor=ScriptedWorkerAgent(worker_call('finish', {'summary': "Completed"}))).run(task_id)
        assert result["status"] == "succeeded"
        actions = db.query(AgentAction).filter_by(task_id=task_id).all()
        assert len(actions) == 1 and actions[0].status == "succeeded"
        approval = db.query(ApprovalRequest).filter_by(task_id=task_id).one()
        assert approval.status == "succeeded" and approval.decision in {"approve", "policy"}
        assert (tmp_path / "only.txt").read_text(encoding="utf-8") == "once"
