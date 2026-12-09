"""Exercise the Worker protocol, Broker and recovery with persisted Action batches."""
import json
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
from aiive.task_runtime.manual_reconciliation import resolve_unknown_action
from aiive.task_runtime.repository import TaskRepository, utcnow
from aiive.task_runtime.runtime import PersistentTaskRuntime
from tests.unit.backend.test_coding_workspace import _result


def make_task(db, roots=(), requests=(), **brief):
    """Worker tasks no longer carry workspace grants; legacy positional grants are ignored."""
    del roots, requests
    thread = Thread(title="Worker batch contract")
    db.add(thread)
    db.flush()
    return TaskRepository(db).create_task(
        thread_id=thread.id, goal="Run a Worker batch", enqueue=False,
        task_brief={"scope": {"capability_policy": "unified"}, **brief},
    )


def request(root, workspace_id, *, resource="directory", isolation="shared", access="read_write"):
    return {"root": str(root), "workspace_id": workspace_id, "resource": resource, "isolation": isolation,
            "access": access, "purpose": workspace_id}


def call(capability, **arguments):
    return capability, arguments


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
        return AIMessage(content="", additional_kwargs={"reasoning_content": "private model metadata"}, tool_calls=[
            {"name": name, "args": args, "id": f"call-{index}"} for index, (name, args) in enumerate(turn)
        ])


FINISH = [("task_finish", {"summary": "Batch delivered."})]


def describe(*capabilities):
    return [[("task_describe_capability", {"capability_id": key})] for key in capabilities]


def runtime(db, *turns):
    return PersistentTaskRuntime(db, agent_executor=TaskAgentExecutor(db, chat_model=ScriptedBatches(*turns)))


def actions(db, task_id):
    return db.query(AgentAction).filter_by(task_id=task_id).order_by(AgentAction.sequence).all()


def test_invalid_arguments_in_batch_get_field_level_feedback_without_execution(db_session, tmp_path):
    ToolTrustPolicy.save(db_session, "full_trust", None)
    task = make_task(db_session, (tmp_path,), (request(tmp_path, "files"),))
    malformed = call("write_file", path="missing-content.txt")
    result = runtime(db_session, *describe("write_file"), [malformed], FINISH).run(task.id)
    assert result["status"] == "succeeded"
    assert not actions(db_session, task.id)
    assert list(tmp_path.iterdir()) == []
    note = next(message for message in malformed_feedback(db_session, task) if message.name == "write_file")
    feedback = json.loads(note.content)
    assert feedback["error_type"] == "argument_validation_error"
    assert any(issue["path"] == "content" for issue in feedback["issues"])


def malformed_feedback(db, task):
    from langchain_core.messages import ToolMessage

    from aiive.task_runtime.conversation import ConversationStore

    return [message for message in ConversationStore(TaskRepository(db), task).load()
            if isinstance(message, ToolMessage)]


@pytest.mark.parametrize("choice", ["approve", "deny", "cancel"])
def test_batch_preserves_individual_approval_and_pending_work(db_session, tmp_path, monkeypatch, choice):
    original = ToolTrustPolicy.approval_reason

    def patched(self, tool, arguments, *, scoped=False, worker_local=False):
        if tool.safety.capability_id == "write_file":
            return "file_mutation_requires_approval"
        return original(self, tool, arguments, scoped=scoped, worker_local=worker_local)

    monkeypatch.setattr(ToolTrustPolicy, "approval_reason", patched)
    root = tmp_path / "selected"
    root.mkdir()
    task = make_task(db_session)
    (root / "readable.txt").write_text("remaining", encoding="utf-8")
    worker = runtime(db_session, *describe("write_file", "read_file"), [
        call("write_file", path=str(tmp_path / "first.txt"), content="approved"),
        call("read_file", path=str(root / "readable.txt")),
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
        call("write_file", path=str(tmp_path / "uncertain.txt"), content="side effect"),
        call("write_file", path=str(tmp_path / "remaining.txt"), content="still runs"),
    ], FINISH)
    real_dispatch = CapabilityBroker.dispatch
    dispatches = []

    def dispatch(self, task, run, action, **kwargs):
        dispatches.append(action.id)
        if action.arguments.get("path") == str(tmp_path / "uncertain.txt"):
            (tmp_path / "uncertain.txt").write_text("already happened", encoding="utf-8")
            return {"ok": False, "outcome_known": False, "error": "lost receipt"}
        return real_dispatch(self, task, run, action, **kwargs)

    monkeypatch.setattr(CapabilityBroker, "dispatch", dispatch)
    assert worker.run(task.id)["status"] == "reconciling"
    first, second = actions(db_session, task.id)
    assert (first.status, second.status) == ("unknown", "ready")
    assert first.tool_call_id not in {message.tool_call_id for message in malformed_feedback(db_session, task)}
    assert not (tmp_path / "remaining.txt").exists()
    resolve_unknown_action(db_session, task.id, first.id, "completed", "Checked the written file", first.execution_token)
    db_session.commit()
    assert worker.run(task.id)["status"] == "succeeded"
    assert dispatches == [first.id, second.id]
    assert (tmp_path / "remaining.txt").read_text() == "still runs"
    assert db_session.query(AgentRun).filter_by(task_id=task.id).count() == 2
    assert db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="action_unknown").count() == 1
    results = [message for message in malformed_feedback(db_session, task) if message.name == "write_file"]
    assert [message.tool_call_id for message in results] == [first.tool_call_id, second.tool_call_id]
    assert all(json.loads(message.content)["ok"] for message in results)



def test_batch_records_each_tool_call_in_the_persistent_conversation(db_session, tmp_path):
    for name in ("first", "second"):
        (tmp_path / f"{name}.txt").write_text(name, encoding="utf-8")
    task = make_task(db_session, (tmp_path,), (request(tmp_path, "files"),))
    first, second = [call("read_file", path=str(tmp_path / f"{name}.txt")) for name in ("first", "second")]

    outcome = runtime(db_session, *describe("read_file"), [first, second], FINISH).run(task.id)

    assert outcome["status"] == "succeeded"
    rows = actions(db_session, task.id)
    from langchain_core.messages import AIMessage, ToolMessage

    from aiive.task_runtime.conversation import ConversationStore

    messages = ConversationStore(TaskRepository(db_session), task).load()
    batch_index = next(index for index, message in enumerate(messages)
                       if isinstance(message, AIMessage) and len(message.tool_calls) == 2)
    batch = messages[batch_index]
    assert batch.additional_kwargs["reasoning_content"] == "private model metadata"
    assert [call["id"] for call in batch.tool_calls] == [row.tool_call_id for row in rows]
    assert [message.tool_call_id for message in messages[batch_index + 1:batch_index + 3]] == [
        row.tool_call_id for row in rows
    ]
    answers = [message for message in messages if isinstance(message, ToolMessage)]
    assert [message.name for message in answers] == ["task_describe_capability", "read_file", "read_file", "task_finish"]
    assert len({message.tool_call_id for message in answers}) == len(answers)
    assert task.task_state["last_decision"][0]["name"] == "task_finish"
    from aiive.task_runtime.read_repository import TaskReadRepository

    assert "private model metadata" not in str(TaskRepository(db_session).detail(task, include_events=True))
    assert not any(row.event_type in {"assistant_message", "tool_message"}
                   for row in TaskReadRepository(db_session).events(task.id))
