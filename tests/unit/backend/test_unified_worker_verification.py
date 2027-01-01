"""Verification and replay require durable, task-scoped facts."""
import json
from datetime import timedelta
from uuid import uuid4

import pytest

from aiive.db.models import DesktopActionReceipt, DesktopNode, TaskArtifact, TaskEvidence, Thread
from aiive.desktop.reconciliation import desktop_reconciliation_service
from aiive.storage.object_store import put_content_addressed
from aiive.task_runtime.evidence import EvidenceStore
from aiive.task_runtime.read_repository import TaskReadRepository, inherit_sources
from aiive.task_runtime.repository import TaskRepository, utcnow
from aiive.task_runtime.schemas import VerificationClaim, VerificationCriterion
from aiive.task_runtime.verification import task_contract, valid_verification_reference, verify_finish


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
            criterion("artifact", "artifact", index=2),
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

    def artifact(action=None):
        ref, digest = put_content_addressed("task-artifacts", b"verified file", {})
        row = TaskArtifact(task_id=task.id, action_id=action.id if action else None,
                           artifact_type="file" if action else "workspace_delta", name="result.txt",
                           object_bucket=ref.bucket, object_key=ref.key, content_hash=digest,
                           content_size=13, mime_type="text/plain")
        db.add(row)
        db.flush()
        inherit_sources(db, "task_artifact", row.id, [("agent_task", task.id)])
        return row

    for rejected in (invalid, forged_result, wrong_kind, user_confirmation, foreign_receipt):
        assert "invalid_verification_reference:read" in verify_finish(db, task, [claim("read", rejected)], succeeded=True)
    hidden = settled(repo, task, run, "read_file", {"path": "hidden"}, "succeeded")
    hidden.result_summary = {"evidence_id": str(uuid4())}
    reader = TaskReadRepository(db)
    assert not reader.visible_child("agent_action", hidden)
    deleted = settled(repo, task, run, "read_file", {"path": "deleted"}, "succeeded")
    without_source = artifact(deleted)
    db.delete(deleted)
    db.flush()
    db.expire(without_source)
    rejected = [artifact(), artifact(failed), artifact(hidden), artifact(foreign_success), without_source]
    for item in rejected:
        assert reader.get_artifact(task.id, item.id) is not None
        assert "invalid_verification_reference:artifact" in verify_finish(
            db, task, [claim("artifact", item)], succeeded=True,
        )
    valid = artifact(succeeded)
    for capability, expected in (("read_file", True), ("write_file", False)):
        typed = VerificationCriterion.model_validate(criterion("typed", "artifact", capability))
        assert valid_verification_reference(reader, task.id, typed, valid.id) is expected
    good = [claim("read", correct), claim("artifact", valid)]
    assert verify_finish(db, task, good, succeeded=True) == []
    assert len(task_contract(task).criteria) == 2
    assert verify_finish(db, task, good, succeeded=True, artifact_refs=[valid.id], evidence_refs=[correct.id]) == []
    assert verify_finish(db, task, good, succeeded=True, evidence_refs=[foreign_receipt.id]) == [
        f"invalid_evidence_ref:{foreign_receipt.id}"
    ]


def test_automatic_receipt_respects_task_scope_and_success_and_preserves_manual_claims(db_session):
    from aiive.task_runtime.verification import bind_tool_receipts

    db = db_session
    repo, task, run = task_run(db, verification_contract={"criteria": [
        {**criterion("auto", "tool_result", "read_file"), "auto_bind_receipt": True},
        criterion("manual", "tool_result", "read_file"),
    ]})
    _, other, other_run = task_run(db)
    foreign = settled(repo, other, other_run, "read_file", {}, "succeeded")
    receipt(db, other, other_run, foreign, {"ok": True})
    failed = settled(repo, task, run, "read_file", {}, "failed")
    receipt(db, task, run, failed, {"ok": True})
    wrong = settled(repo, task, run, "write_file", {}, "succeeded")
    receipt(db, task, run, wrong, {"ok": True})
    pending = settled(repo, task, run, "read_file", {"path": "pending"}, "succeeded")
    receipt(db, task, run, pending, {"ok": True, "result": {"status": "running"}})
    assert not bind_tool_receipts(db, task, [])
    valid = settled(repo, task, run, "read_file", {"path": "valid"}, "succeeded")
    item = receipt(db, task, run, valid, {"ok": True})
    assert bind_tool_receipts(db, task, []) == [claim("auto", item)]
    assert bind_tool_receipts(db, task, [claim("manual", item)]) == [claim("manual", item), claim("auto", item)]
    assert [c.id for c in task_contract(task).worker_criteria] == ["manual"]


def test_optional_contract_checks_command_completion_and_exit_when_specified(db_session):
    db = db_session
    repo, task, run = task_run(db, acceptance_criteria=["Actual test"], verification_contract={"criteria": [
        criterion("tested", "test", "run_shell", 1),
        criterion("read", "tool_result", "read_file"),
    ]})
    original = task.task_brief
    assert task_contract(task).criteria[0].acceptance_index == 1
    task.task_brief = {key: value for key, value in original.items() if key != "verification_contract"}
    assert verify_finish(db, task, [], succeeded=True) == []
    task.task_brief = {**original, "verification_contract": {"criteria": [
        criterion("legacy", "agent_judgment", index=1),
    ]}}
    assert verify_finish(db, task, [], succeeded=True) == []
    task.task_brief = original
    shell_args = {"command": "python -m pytest test_probe.py -q"}
    cat = settled(repo, task, run, "run_shell", {"command": "cat test_probe.py"}, "succeeded")
    tests = settled(repo, task, run, "run_shell", shell_args, "succeeded")
    collection = settled(repo, task, run, "run_shell", {"command": "make test"}, "succeeded")
    start = settled(repo, task, run, "run_shell", {**shell_args, "background": True}, "succeeded")
    read = settled(repo, task, run, "read_file", {"path": "test_probe.py"}, "succeeded")
    identity = str(uuid4())
    receipt(db, task, run, start, {"ok": True, "result": {"session_id": identity, "status": "starting"}})
    wrong_tool = receipt(db, task, run, cat, {"ok": True, "result": {"exit_code": 0}})
    failed_tests = receipt(db, task, run, tests, {"ok": True, "result": {"exit_code": 1}})
    list_only = receipt(db, task, run, collection, {"ok": True, "result": {"exit_code": 0, "timed_out": True}})
    read_result = receipt(db, task, run, read, {"ok": True, "result": {"content": "read"}})
    for command in ("uv run pytest tests/", "make test", "./scripts/check.sh", "cd backend && pytest"):
        action = settled(repo, task, run, "run_shell", {"command": command}, "succeeded")
        result = receipt(db, task, run, action, {"ok": True, "result": {"exit_code": 0}})
        assert verify_finish(db, task, [claim("tested", result), claim("read", read_result)], succeeded=True) == []
    for bad in (failed_tests, list_only, read_result):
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


@pytest.mark.parametrize("capability", ["run_selfdev_tests", "run_selfdev_repair"])
def test_verification_accepts_worker_targeted_test_receipt_without_gate(db_session, capability):
    db = db_session
    repo, task, run = task_run(db, acceptance_criteria=["Targeted tests"], verification_contract={
        "criteria": [criterion("tested", "test", capability, 1)],
    })
    passed_rows = [{"file": "tests/unit/backend/test_x.py", "result": "passed"}]
    report = {"ok": True, "tests_run": ["tests/unit/backend/test_x.py"],
              "total": 1, "passed": 1, "failed": 0, "results": passed_rows}
    args = {"files": ["backend/aiive/x.py"]}

    def worker_receipt(result):
        action = settled(repo, task, run, capability, args, "succeeded")
        return receipt(db, task, run, action, {"ok": True, "result": result})

    real_tests = worker_receipt({
        "ok": True, "status": "tests_passed", "changed_files": args["files"],
        "targeted_test_report": report,
    })
    assert verify_finish(db, task, [claim("tested", real_tests)], succeeded=True) == []

    legacy = worker_receipt({
        "ok": True, "targeted_test_report": report, "gate": {"ok": True},
    })
    assert verify_finish(db, task, [claim("tested", legacy)], succeeded=True) == []
    for rejected in (
        worker_receipt({"ok": True, "targeted_test_report": report, "gate": {"ok": False}}),
        worker_receipt({"ok": True, "targeted_test_report": {
            "ok": False, "status": "tests_skipped", "tests_run": [], "results": [],
            "reason": "No tests mapped, skipped"}}),
        worker_receipt({"ok": True, "targeted_test_report": {
            "ok": False, "degraded": True, "results": []}}),
        worker_receipt({"ok": True, "targeted_test_report": {
            "ok": True, "results": [{"file": "t.py", "result": "skipped"}]}}),
    ):
        assert "invalid_verification_reference:tested" in verify_finish(
            db, task, [claim("tested", rejected)], succeeded=True,
        )


@pytest.mark.parametrize(("code", "reason", "expected_code"), [
    ("ENOENT", "the timeout directory is missing", "ENOENT"),
    ("EACCES", "access denied", "EACCES"),
    ("invalid_tool_arguments", "a malformed value", "invalid_tool_arguments"),
    ("", "ENOENT: missing from old journal", "ENOENT"),
    ("", "legacy operation failed", "execution_failed"),
    ("ETIMEDOUT", "transport timed out", "ETIMEDOUT"),
    ("desktop_node_offline", "remote unavailable", "desktop_node_offline"),
    ("rate_limited", "upstream rejected request", "rate_limited"),
])
def test_reconciled_desktop_failure_uses_the_receipt_not_node_identity(
    db_session, monkeypatch, code, reason, expected_code,
):
    db = db_session
    repo, task, run = task_run(db)
    node = DesktopNode(id=str(uuid4()), name="desktop", platform="linux", arch="x64",
                       status="online", lease_expires_at=utcnow() + timedelta(hours=1), capabilities=[])
    db.add(node)
    db.flush()
    args = {"path": "/demo/file"}
    action = settled(repo, task, run, "desktop_fs_read_text", args, "unknown", node=node.id)
    identity = {"action_id": action.id, "idempotency_key": action.idempotency_key,
                "arguments_hash": action.arguments_hash}
    service = desktop_reconciliation_service
    assert service.apply_entry(db, node.id, {**identity, "status": "unknown", "error_type": code})
    assert service.apply_entry(db, node.id, {**identity, "status": "failed", "error_type": "desktop_operation_timeout"})
    assert action.status == "unknown" and not task.task_state.get("action_failures")
    assert service.apply_entry(db, node.id, {**identity, "status": "failed", "error": reason,
                                             **({"error_type": code} if code else {})})
    assert action.status == "failed"
    assert db.get(DesktopActionReceipt, action.id).result_payload["error_type"] == expected_code
    evidence = db.query(TaskEvidence).filter_by(action_id=action.id, kind="tool_error").one()
    data, _ = EvidenceStore.read(db, evidence, 0, 4096)
    assert json.loads(data)["error_type"] == expected_code
