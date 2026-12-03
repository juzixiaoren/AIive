"""Exercise the Worker protocol, Broker and recovery with persisted Action batches."""
from datetime import timedelta
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from aiive.config import settings
from aiive.control.approval_service import TaskApprovalService
from aiive.control.capability_broker import CapabilityBroker
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.db.models import AgentAction, AgentRun, AgentTaskEvent, TaskArtifact, Thread
from aiive.task_runtime.agent_executor import TaskAgentExecutor
from aiive.task_runtime.function_decisions import proposal_function_name
from aiive.task_runtime.manual_reconciliation import resolve_unknown_action
from aiive.task_runtime.repository import TaskRepository, utcnow
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.task_runtime.schemas import WorkspaceRequest
from aiive.task_runtime import workspace as workspace_module
from aiive.task_runtime.workspace import WorkspaceManager
from tests.unit.backend.test_coding_workspace import _git, _result


def make_task(db, roots=(), requests=(), *, budgets=None, **brief):
    thread = Thread(title="Worker batch contract")
    db.add(thread)
    db.flush()
    return TaskRepository(db).create_task(
        thread_id=thread.id, goal="Run a Worker batch", enqueue=False, budgets=budgets,
        task_brief={"scope": {"allowed_roots": list(map(str, roots))}, "workspace_requests": list(requests), **brief},
    )


def request(root, workspace_id, *, resource="directory", isolation="shared", access="read_write"):
    return {"root": str(root), "workspace_id": workspace_id, "resource": resource, "isolation": isolation,
            "access": access, "purpose": workspace_id}


def call(capability, workspace=None, **arguments):
    return proposal_function_name(capability), {"arguments": arguments, **({"workspace_id": workspace} if workspace else {})}


class ScriptedBatches:
    def __init__(self, *turns):
        self.turns = iter(turns)

    def bind_tools(self, tools, **kwargs):
        assert kwargs["parallel_tool_calls"] is True
        self.names = {item["function"]["name"] for item in tools}
        return self

    def invoke(self, messages, **kwargs):
        if kwargs["config"]["run_name"] == "task_report":
            return AIMessage(content="Batch delivered.")
        turn = next(self.turns)
        if callable(turn):
            turn = turn()
        assert all(name in self.names for name, _ in turn), (turn, self.names)
        return AIMessage(content="", tool_calls=[
            {"name": name, "args": args, "id": f"call-{index}"} for index, (name, args) in enumerate(turn)
        ])


FINISH = [("task_finish", {"summary": "Batch delivered."})]


def describe(*capabilities):
    return [[("task_describe_capability", {"capability_id": key})] for key in capabilities]


def runtime(db, *turns):
    return PersistentTaskRuntime(db, agent_executor=TaskAgentExecutor(db, chat_model=ScriptedBatches(*turns)))


def actions(db, task_id):
    return db.query(AgentAction).filter_by(task_id=task_id).order_by(AgentAction.sequence).all()


def test_batch_isolates_workspaces_and_persists_partial_policy_failures(db_session, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    for root in (a, b):
        root.mkdir()
        (root / "value.txt").write_text(root.name, encoding="utf-8")
    ToolTrustPolicy.save(db_session, "full_trust", None)
    task = make_task(db_session, (a, b), (request(a, "docs"), request(b, "reference", access="read_only")))
    outcome = runtime(db_session, *describe("read_file", "write_file"), [
        call("read_file", "docs", path="value.txt"),
        call("read_file", "reference", path="value.txt"),
        call("read_file", path="value.txt"),
        call("write_file", "reference", path="value.txt", content="forbidden"),
        call("read_file", "docs", path="value.txt"),
    ], FINISH).run(task.id)
    rows = actions(db_session, task.id)
    assert outcome["status"] == "succeeded"
    assert [(row.workspace_id, row.status) for row in rows] == [
        ("docs", "succeeded"), ("reference", "succeeded"), (None, "failed"),
        ("reference", "failed"), ("docs", "failed"),
    ]
    assert [row.error_message for row in rows[2:]] == [
        "workspace_id_required", "workspace_is_read_only", "duplicate_action_in_batch",
    ]
    assert [_result(db_session, row)["content"].strip() for row in rows[:2]] == ["a", "b"]
    assert (b / "value.txt").read_text(encoding="utf-8") == "b"


def test_failed_workspace_is_replaced_without_touching_independent_git_copies(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "aiive_data_dir", str(tmp_path / "data"))
    repo_a, repo_b, missing = (tmp_path / name for name in ("canonical-a", "canonical-b", "missing"))
    for repo in (repo_a, repo_b):
        repo.mkdir()
        (repo / "item.txt").write_text(repo.name, encoding="utf-8")
        _git(repo, "init", "-q")
        _git(repo, "add", "item.txt")
        _git(repo, "-c", "user.name=AIive Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
    task = make_task(db_session, (repo_a, repo_b, missing, tmp_path), (
        request(repo_a, "main", resource="git_repository", isolation="git_worktree"),
        request(repo_b, "plugin", resource="git_repository", isolation="git_worktree"),
        request(missing, "docs", isolation="snapshot"),
    ))
    repo = TaskRepository(db_session)
    task, run = repo.start_run(task.id, trigger="test")
    manager = WorkspaceManager(db_session)
    manager.ensure(task, run.id)
    records = task.task_state["workspaces"]
    assert [records[name]["status"] for name in ("main", "plugin", "docs")] == ["ready", "ready", "failed"]
    a, b = (Path(records[name]["path"]) for name in ("main", "plugin"))
    assert a != b and (a / "item.txt").read_text() != (b / "item.txt").read_text()
    (b / "item.txt").write_text("retained change", encoding="utf-8")
    # Simulate an interrupted snapshot creation under the failed request's stable ID.
    from aiive.task_runtime.worktree import WorktreeIsolation
    residue = WorktreeIsolation.path_for(task.id, "docs")
    residue.mkdir()
    (residue / "incomplete.txt").touch()
    replacement = tmp_path / "working-docs"
    replacement.mkdir()
    manager.register_request(task, WorkspaceRequest(root=str(replacement), resource="directory"), replace_id="docs")
    db_session.commit()
    assert "docs" not in task.task_state["workspaces"]
    # A different Run can recreate the registered request after interruption.
    WorkspaceManager(db_session).ensure(task, run.id)
    assert not residue.exists()
    assert task.task_state["workspaces"]["docs"]["path"] == str(replacement)
    assert [item["root"] for item in task.task_brief["workspace_requests"]] == [str(repo_a), str(repo_b), str(replacement)]
    manager.ensure(task, run.id)
    assert (b / "item.txt").read_text() == "retained change"
    prior = repo.create_action(task=task, run=run, capability_id="write_file", arguments={"path": "item.txt"},
                               descriptor_hash="definition", risk_level="low", requires_approval=False,
                               workspace_id="plugin")
    for status in ("validated", "ready", "dispatched", "succeeded"):
        repo.transition_action(prior, status)
    healthy = task.task_state["workspaces"]
    task.task_state = {**task.task_state, "workspaces": {
        **healthy, "plugin": {**healthy["plugin"], "status": "failed"},
    }}
    with pytest.raises(ValueError, match="failed_unused"):
        manager.register_request(task, WorkspaceRequest(root=str(replacement), resource="directory"), replace_id="plugin")
    manager.ensure(task, run.id)
    (a / "item.txt").write_text("first change to archive", encoding="utf-8")
    task.status = "succeeded"
    task.completed_at = utcnow() - timedelta(days=settings.aiive_coding_workspace_retention_days + 1)
    db_session.commit()
    monkeypatch.setattr(workspace_module, "_last_scan", 0)
    workspace_module.reap_workspaces(db_session)
    assert not a.exists() and not b.exists() and replacement.exists()
    assert [task.task_state["workspaces"][name]["status"] for name in ("main", "plugin", "docs")] == [
        "released", "released", "ready",
    ]
    assert {item.name for item in db_session.query(TaskArtifact).filter_by(task_id=task.id).all()} == {
        "workspace-main-changes.tar.gz", "workspace-plugin-changes.tar.gz",
    }


def test_invalid_or_over_budget_batch_never_dispatches_any_members(db_session, tmp_path):
    ToolTrustPolicy.save(db_session, "full_trust", None)
    task = make_task(db_session, (tmp_path,), (request(tmp_path, "files"),), budgets={"max_actions": 1})
    first = call("write_file", path="never.txt", content="never")
    second = call("write_file", path="also-never.txt", content="never")
    mixed = [first, *FINISH]
    worker = runtime(db_session, *describe("write_file"), mixed, [first, second], FINISH)
    result = worker.run(task.id)
    assert result["status"] == "blocked_user" and result["reason"] == "action_budget_exhausted"
    assert not actions(db_session, task.id)
    assert list(tmp_path.iterdir()) == []
    TaskRepository(db_session).resume(task.id, task.version, [], {})
    assert worker.run(task.id)["status"] == "succeeded"


def test_late_invalid_arguments_do_not_allow_earlier_write(db_session, tmp_path):
    ToolTrustPolicy.save(db_session, "full_trust", None)
    task = make_task(db_session, (tmp_path,), (request(tmp_path, "files"),))
    malformed = [call("write_file", path="early.txt", content="never"), call("write_file", path="missing-content.txt")]
    result = runtime(db_session, *describe("write_file"), malformed, FINISH).run(task.id)
    assert result["status"] == "succeeded"
    assert not actions(db_session, task.id)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("choice", ["approve", "deny", "cancel"])
def test_batch_preserves_individual_approval_and_pending_work(db_session, tmp_path, choice):
    task = make_task(db_session, (tmp_path,), (request(tmp_path, "files"),))
    (tmp_path / "readable.txt").write_text("remaining", encoding="utf-8")
    worker = runtime(db_session, *describe("write_file", "read_file"), [
        call("write_file", path="first.txt", content="approved"),
        call("read_file", path="readable.txt"),
    ], FINISH)
    pending = worker.run(task.id)
    assert pending["status"] == "blocked_approval"
    rows = actions(db_session, task.id)
    assert [item.status for item in rows] == ["awaiting_approval", "ready"]
    assert not (tmp_path / "first.txt").exists()
    if choice == "cancel":
        TaskRepository(db_session).cancel_task(task.id)
        db_session.commit()
        assert [item.status for item in actions(db_session, task.id)] == ["cancelled", "cancelled"]
    else:
        assert TaskApprovalService(db_session).decide(pending["approval_id"], choice)["ok"]
        db_session.commit()
        assert worker.run(task.id)["status"] == "succeeded"
        assert [item.status for item in actions(db_session, task.id)] == [
            "succeeded" if choice == "approve" else "cancelled", "succeeded",
        ]
        assert (tmp_path / "first.txt").is_file() == (choice == "approve")


def test_unknown_action_holds_other_actions_until_reconciled(db_session, tmp_path, monkeypatch):
    ToolTrustPolicy.save(db_session, "full_trust", None)
    task = make_task(db_session, (tmp_path,), (request(tmp_path, "files"),))
    worker = runtime(db_session, *describe("write_file"), [
        call("write_file", path="uncertain.txt", content="side effect"),
        call("write_file", path="remaining.txt", content="still runs"),
    ], FINISH)
    real_dispatch = CapabilityBroker.dispatch
    dispatches = []

    def dispatch(self, task, run, action, **kwargs):
        dispatches.append(action.id)
        if action.arguments.get("path") == "uncertain.txt":
            (tmp_path / "uncertain.txt").write_text("already happened", encoding="utf-8")
            return {"ok": False, "outcome_known": False, "error": "lost receipt"}
        return real_dispatch(self, task, run, action, **kwargs)

    monkeypatch.setattr(CapabilityBroker, "dispatch", dispatch)
    assert worker.run(task.id)["status"] == "reconciling"
    first, second = actions(db_session, task.id)
    assert (first.status, second.status) == ("unknown", "ready")
    assert not (tmp_path / "remaining.txt").exists()
    resolve_unknown_action(db_session, task.id, first.id, "completed", "Checked the written file", first.execution_token)
    db_session.commit()
    assert worker.run(task.id)["status"] == "succeeded"
    assert dispatches == [first.id, second.id]
    assert (tmp_path / "remaining.txt").read_text() == "still runs"
    assert db_session.query(AgentRun).filter_by(task_id=task.id).count() == 2
    assert db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="action_unknown").count() == 1



def test_worker_can_replace_failed_request_and_immediately_use_it(db_session, tmp_path):
    missing, good = tmp_path / "missing", tmp_path / "good"
    good.mkdir()
    (good / "item.txt").write_text("replacement data", encoding="utf-8")
    task = make_task(db_session, (missing, good), (request(missing, "files"),))

    def propose_replacement():
        assert task.task_state["workspaces"]["files"]["status"] == "failed"
        return [("task_request_workspace", {
            "replace_workspace_id": "files",
            "workspace_request": request(good, "files"),
        })]

    result = runtime(db_session, propose_replacement, *describe("read_file"), [
        call("read_file", "files", path="item.txt"),
    ], FINISH).run(task.id)
    assert result["status"] == "succeeded"
    row, = actions(db_session, task.id)
    assert _result(db_session, row)["content"] == "replacement data"
    assert task.task_brief["workspace_requests"] == [request(good, "files")]



def test_batch_keeps_each_summary_and_combines_checkpoint_fragments_in_order(db_session, tmp_path):
    for name in ("first", "second"):
        (tmp_path / f"{name}.txt").write_text(name, encoding="utf-8")
    task = make_task(db_session, (tmp_path,), (request(tmp_path, "files"),))
    first, second = [call("read_file", "files", path=f"{name}.txt") for name in ("first", "second")]
    first[1].update(summary="Read the input", progress_draft="Beginning of draft")
    second[1].update(summary="Read the comparison", progress_draft="Later findings")

    def finish():
        assert task.task_state["last_decision"]["summaries"] == ["Read the input", "Read the comparison"]
        return FINISH

    outcome = runtime(db_session, *describe("read_file"), [first, second], finish).run(task.id)
    assert outcome["status"] == "succeeded"
    rows = actions(db_session, task.id)
    plans = db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="action_planned").all()
    assert {plan.action_id: plan.payload["summary"] for plan in plans} == {
        rows[0].id: "Read the input", rows[1].id: "Read the comparison",
    }
    assert task.task_state["progress_draft"] == "Beginning of draft\n\nLater findings"


def test_oversized_combined_draft_rejects_batch_with_feedback_before_dispatch(db_session, tmp_path):
    ToolTrustPolicy.save(db_session, "full_trust", None)
    task = make_task(db_session, (tmp_path,), (request(tmp_path, "files"),))
    first, second = [call("write_file", "files", path=name, content=name) for name in ("first", "second")]
    for item in (first, second):
        item[1]["progress_draft"] = "a" * 4000

    def finish():
        assert task.task_state["validation_feedback"]["issues"][0]["code"] == "action_batch_progress_draft_too_long"
        return FINISH

    assert runtime(db_session, *describe("write_file"), [first, second], finish).run(task.id)["status"] == "succeeded"
    assert not actions(db_session, task.id)
    assert list(tmp_path.iterdir()) == []
