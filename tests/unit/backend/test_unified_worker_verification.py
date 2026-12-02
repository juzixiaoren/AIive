"""Verification and replay require durable, task-scoped facts."""
from datetime import timedelta
from uuid import uuid4

from aiive.db.models import DesktopNode, TaskArtifact, Thread
from aiive.storage.object_store import put_content_addressed
from aiive.task_runtime import action_failures
from aiive.task_runtime.evidence import EvidenceStore
from aiive.task_runtime.read_repository import inherit_sources
from aiive.task_runtime.repository import TaskRepository, utcnow
from aiive.task_runtime.schemas import VerificationClaim
from aiive.task_runtime.verification import task_contract, verification_report, verify_finish


def task_run(db, **brief):
    thread = Thread(title="Verification contracts")
    db.add(thread)
    db.flush()
    repo = TaskRepository(db)
    task = repo.create_task(thread_id=thread.id, goal="Verify claims", task_brief=brief, enqueue=False)
    return repo, *repo.start_run(task.id, trigger="test")


def settled(repo, task, run, capability, args, status, *, node=None):
    action = repo.create_action(task=task, run=run, capability_id=capability, arguments=args,
                                descriptor_hash="v1", risk_level="low", requires_approval=False, target_node_id=node)
    repo.transition_action(action, "validated")
    repo.transition_action(action, "ready")
    repo.transition_action(action, "dispatched")
    repo.transition_action(action, status)
    return action


def receipt(db, task, run, action, result, *, kind="tool_result"):
    return EvidenceStore().capture_result(db, task_id=task.id, run_id=run.id, action=action,
                                         result=result, kind=kind)


def criterion(identity, mode, capability="", index=None):
    return {"id": identity, "description": identity, "verification": mode,
            "capability_id": capability, "acceptance_index": index}


def claim(criterion_id, *refs):
    return VerificationClaim(criterion_id=criterion_id, refs=[item.id for item in refs])


def test_verification_rejects_failed_wrong_type_or_cross_task_evidence_and_artifacts(db_session):
    db = db_session
    repo, task, run = task_run(db, acceptance_criteria=["Read file", "Produce file", "Inspect content"],
        verification_contract={"criteria": [
            criterion("read", "evidence", "read_file", 1),
            criterion("artifact", "artifact", "read_file", 2),
        ]})
    failed = settled(repo, task, run, "read_file", {"path": "missing"}, "failed")
    succeeded = settled(repo, task, run, "read_file", {"path": "exists"}, "succeeded")
    invalid = receipt(db, task, run, failed, {"ok": False}, kind="tool_error")
    forged_result = receipt(db, task, run, failed, {"ok": True, "result": {}})
    wrong_kind = receipt(db, task, run, succeeded, {"ok": False}, kind="tool_error")
    user_confirmation = receipt(db, task, run, succeeded, {"ok": True}, kind="user_reconciliation")
    correct = receipt(db, task, run, succeeded, {"ok": True, "result": {"content": "verified"}})

    _, other, foreign_run = task_run(db)
    foreign_success = settled(repo, other, foreign_run, "read_file", {}, "succeeded")
    foreign_receipt = receipt(db, other, foreign_run, foreign_success, {"ok": True})

    def artifact(action):
        ref, digest = put_content_addressed("task-artifacts", b"verified file", {})
        row = TaskArtifact(task_id=task.id, action_id=action.id, artifact_type="file", name="result.txt",
                           object_bucket=ref.bucket, object_key=ref.key, content_hash=digest,
                           content_size=13, mime_type="text/plain")
        db.add(row)
        db.flush()
        inherit_sources(db, "task_artifact", row.id, [("agent_task", task.id), ("agent_action", action.id)])
        return row

    for rejected in (invalid, forged_result, wrong_kind, user_confirmation, foreign_receipt):
        assert "invalid_verification_reference:read" in verify_finish(db, task, [claim("read", rejected)], succeeded=True)
    for origin in (failed, foreign_success):
        assert "invalid_verification_reference:artifact" in verify_finish(
            db, task, [claim("artifact", artifact(origin))], succeeded=True,
        )
    good = [claim("read", correct), claim("artifact", artifact(succeeded))]
    assert verify_finish(db, task, good, succeeded=True) == ["required_criterion_missing:acceptance-3"]
    good.append(VerificationClaim(criterion_id="acceptance-3", rationale="The text answers the question."))
    assert verify_finish(db, task, good, succeeded=True) == []
    assert verification_report(task, good)[-1] == {
        "criterion_id": "acceptance-3", "acceptance_index": 3, "method": "agent_judgment",
        "rationale": "The text answers the question.",
    }


def test_verification_rejects_missing_contract_and_checks_actual_test_exit(db_session):
    db = db_session
    repo, task, run = task_run(db, acceptance_criteria=["Actual test"], verification_contract={"criteria": [
        criterion("tested", "test", "run_shell", 1),
        criterion("read", "tool_result", "read_file"),
    ]})
    original = task.task_brief
    assert task_contract(task).criteria[0].acceptance_index == 1
    task.task_brief = {key: value for key, value in original.items() if key != "verification_contract"}
    assert verify_finish(db, task, [], succeeded=True) == ["acceptance_contract_missing:1"]
    task.task_brief = original
    shell_args = {"command": "python -m pytest test_probe.py -q"}
    cat = settled(repo, task, run, "run_shell", {"command": "cat test_probe.py"}, "succeeded")
    tests = settled(repo, task, run, "run_shell", shell_args, "succeeded")
    collection = settled(repo, task, run, "run_shell", {"command": "pytest --collect-only"}, "succeeded")
    start = settled(repo, task, run, "run_shell", {**shell_args, "background": True}, "succeeded")
    read = settled(repo, task, run, "read_file", {"path": "test_probe.py"}, "succeeded")
    identity = str(uuid4())
    receipt(db, task, run, start, {"ok": True, "result": {"session_id": identity, "status": "starting"}})
    wrong_tool = receipt(db, task, run, cat, {"ok": True, "result": {"exit_code": 0}})
    failed_tests = receipt(db, task, run, tests, {"ok": True, "result": {"exit_code": 1}})
    list_only = receipt(db, task, run, collection, {"ok": True, "result": {"exit_code": 0}})
    read_result = receipt(db, task, run, read, {"ok": True, "result": {"content": "read"}})
    for bad in (wrong_tool, failed_tests, list_only, read_result):
        assert "invalid_verification_reference:tested" in verify_finish(db, task, [claim("tested", bad)], succeeded=True)
    assert "invalid_verification_reference:read" in verify_finish(db, task, [claim("read", wrong_tool)], succeeded=True)
    poll = settled(repo, task, run, "shell_session", {"session_id": identity}, "succeeded")
    unfinished = receipt(db, task, run, poll, {"ok": True, "result": {
        "session_id": identity, "status": "running", "exit_code": 0,
    }})
    assert "invalid_verification_reference:tested" in verify_finish(db, task, [claim("tested", unfinished)], succeeded=True)
    verified = receipt(db, task, run, poll, {"ok": True, "result": {
        "session_id": identity, "status": "finished", "command_ok": True, "exit_code": 0,
    }})
    assert verify_finish(db, task, [claim("tested", verified), claim("read", read_result)], succeeded=True) == []


def test_replay_distinguishes_transient_resources_and_changed_parameters(db_session, tmp_path, monkeypatch):
    db = db_session
    repo, task, run = task_run(db)
    path = tmp_path / "file.txt"
    args = {"path": str(path)}
    action = settled(repo, task, run, "read_file", args, "failed")
    key = action_failures.operation_key("read_file", args, "v1", {}, None)
    action_failures.record_failure(db, task, action, "execution_failed", "file missing", args, None, {})
    assert action_failures.previous_failure(db, task, key, args, None)["classification"] == "deterministic"
    path.write_text("changed", encoding="utf-8")
    assert action_failures.previous_failure(db, task, key, args, None) is None
    action_failures.record_failure(db, task, action, "execution_failed", "transport failed", args, None,
                                   {"error_type": "execution_failed", "details": {"exception_type": "ConnectError"}})
    for changed in (action_failures.operation_key("read_file", args, "v2", {}, None),
                    action_failures.operation_key("read_file", {**args, "offset": 1}, "v1", {}, None)):
        assert action_failures.previous_failure(db, task, changed, args, None) is None
    blocked = action_failures.previous_failure(db, task, key, args, None)
    assert blocked["classification"] == "transient" and blocked["retry_after"]
    later = utcnow() + timedelta(minutes=1)
    monkeypatch.setattr(action_failures, "utcnow", lambda: later)
    assert action_failures.previous_failure(db, task, key, args, None) is None


def test_replay_reconsiders_desktop_file_change_on_same_node(db_session):
    db = db_session
    repo, task, run = task_run(db)
    node = DesktopNode(id=str(uuid4()), name="desktop", platform="win32", arch="x64", app_version="1",
                       status="online", lease_expires_at=utcnow() + timedelta(hours=1), capabilities=[])
    db.add(node)
    db.flush()
    path = r"C:\Test\File.txt"
    args = {"path": path, "content": "next"}

    def observe(stamp):
        stat = settled(repo, task, run, "desktop_fs_stat", {"path": path.lower()}, "succeeded", node=node.id)
        receipt(db, task, run, stat, {"ok": True, "result": {"size": 1, "mtime_ns": stamp}})

    observe("1")
    failed = settled(repo, task, run, "desktop_fs_write_text", args, "failed", node=node.id)
    action_failures.record_failure(db, task, failed, "execution_failed", "write failed", args, None, {})
    key = action_failures.operation_key(failed.capability_id, args, failed.descriptor_hash, {}, node.id)
    assert action_failures.previous_failure(db, task, key, args, None)
    observe("1")
    assert action_failures.previous_failure(db, task, key, args, None)
    observe("2")
    assert action_failures.previous_failure(db, task, key, args, None) is None
