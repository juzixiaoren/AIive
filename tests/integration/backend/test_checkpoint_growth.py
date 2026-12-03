import json

from aiive.db.models import AgentTaskCheckpoint
from aiive.task_runtime.evidence import EvidenceStore
from aiive.task_runtime.read_repository import TaskReadRepository
from aiive.task_runtime.repository import TaskRepository
from tests.unit.backend.test_persistent_task_runtime import _task, _thread


def test_checkpoint_growth_and_recovery_from_cursor(db_session):
    db = db_session
    repo = TaskRepository(db)
    task = _task(db, _thread(db))
    _, run = repo.start_run(task.id, trigger="test")
    audit = []
    sizes = []
    for index in range(80):
        action = repo.create_action(task=task, run=run, capability_id="read_file", arguments={"n": index},
                                    descriptor_hash="test", risk_level="low", requires_approval=False)
        for status in ("validated", "ready", "dispatched", "running"):
            repo.transition_action(action, status)
        evidence = EvidenceStore().capture_result(db, task_id=task.id, run_id=run.id, action=action,
                                                  result={"ok": True, "result": index})
        repo.transition_action(action, "succeeded", payload={"evidence_id": evidence.id})
        saved = repo.checkpoint(task.id, reason="action_succeeded")
        audit.append((action.id, evidence.id))
        sizes.append(len(json.dumps([saved.state, saved.plan, saved.evidence_refs, saved.pending_action_refs])))
        assert saved.evidence_refs == []
    assert sum(sizes[40:]) < sum(sizes[:40]) * 1.1
    last = repo.latest_checkpoint(task.id)
    marker = repo.append_event(task.id, "user_input_received", {"content": "wake"})
    db.commit()
    db.expire_all()
    reader = TaskReadRepository(db)
    assert [e.id for e in reader.events(task.id, after_sequence=last.event_sequence)] == [marker.id]
    assert {(e.action_id, e.id) for e in reader.evidence(task.id)} == set(audit)
    assert db.query(AgentTaskCheckpoint).filter_by(task_id=task.id).count() == 81
