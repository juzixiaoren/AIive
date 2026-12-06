"""Worker context budgets, workspace scope and isolated child execution."""
import json

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from aiive.control.capability_broker import CapabilityBroker
from aiive.db.models import AgentTask, AgentTaskEvent, OutboxJob, Thread
from aiive.runtime.context_budget import ContextBudget
from aiive.runtime.token_models import TokenCount
from aiive.task_runtime.compaction import eligible_boundaries, fit_conversation, clear_tool_results
from aiive.task_runtime.conversation import ConversationStore
from aiive.task_runtime.read_repository import TaskReadRepository
from aiive.task_runtime.repository import TaskRepository
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.task_runtime.workspace import selected_workspace_brief
from tests.support import ScriptedWorkerAgent, worker_call


def task_for(db, *, brief=None):
    thread = Thread(title="Worker phase contracts")
    db.add(thread)
    db.flush()
    repo = TaskRepository(db)
    return repo, repo.create_task(thread_id=thread.id, goal="Parent task", task_brief=brief, enqueue=False)


def test_compaction_persists_incremental_summary_and_keeps_raw_events(db_session):
    from aiive.forget.concurrency import forget_revision

    repo, task = task_for(db_session)
    repo.start_run(task.id, trigger="test")
    store = ConversationStore(repo, task)
    for index in range(13):
        store.note(f"Observation {index} " + "detail " * 100)
    events = store.events()
    db_session.commit()

    def count(messages, with_tools):
        return TokenCount(sum(len(str(message.content)) for message in messages) // 4, 0)

    def summarize(messages, max_output, estimated_input):
        assert "Observation 0" in messages[-1].content
        assert "Observation 12" not in messages[-1].content
        return AIMessage(content="Observations 0 through 6 verified."), {"prompt_tokens": estimated_input}

    fitted, estimate, _ = fit_conversation(
        store, [], events, budget=ContextBudget(2000, 300), revision=forget_revision(db_session),
        count=count, summarize=summarize, model_id="test",
    )
    assert estimate.safe_tokens < 1700
    assert "Observations 0 through 6" in fitted[0].content and "Observation 12" in fitted[-1].content
    assert db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="user_message").count() == 13
    summary = db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="context_compacted").one()
    assert summary.payload["through_sequence"] == events[6].sequence


def test_compaction_boundary_and_tool_result_clearing_preserve_pairing(db_session):
    repo, task = task_for(db_session)
    store = ConversationStore(repo, task)
    store.note("Keep this goal")
    store.append(AIMessage(content="", tool_calls=[{"id": "unfinished", "name": "read_file", "args": {"path": "sample"}}]))
    for index in range(8):
        store.note(f"Note {index}")
    assert eligible_boundaries(store, store.events()) == [1]

    messages = [ToolMessage(content=json.dumps({"ok": True, "evidence_id": str(index), "summary": "x" * 1000}),
                            tool_call_id=f"call-{index}", name="read_file") for index in range(6)]
    cleared = clear_tool_results(messages)
    assert [message.tool_call_id for message in cleared] == [message.tool_call_id for message in messages]
    assert json.loads(cleared[0].content)["cleared"]
    assert cleared[-4:] == messages[-4:]
    assert "summary" in json.loads(messages[0].content)


def test_workspace_approval_and_default_resident_tools(db_session, tmp_path):
    root = tmp_path / "selected"
    root.mkdir()
    repo, task = task_for(db_session, brief={
        "scope": {"allowed_roots": [str(root)], "approve_outside_workspace": True},
        "workspace_requests": [selected_workspace_brief(str(root))],
    })
    worker = PersistentTaskRuntime(db_session)
    from aiive.task_runtime.workspace import WorkspaceManager

    _, run = repo.start_run(task.id, trigger="test")
    WorkspaceManager(db_session).ensure(task, run.id)
    broker = CapabilityBroker(db_session)
    inside = broker.prepare(task, "write_file", {"path": str(root / "inside.txt"), "content": "small"})
    outside = broker.prepare(task, "write_file", {"path": str(tmp_path / "outside.txt"), "content": "small"})
    assert inside.decision.outcome == "allow"
    assert outside.decision.reason == "outside_workspace_write_requires_approval"
    assert {"read_file", "list_files", "search_files", "apply_patch", "run_shell"} <= {
        item["function"]["name"] for item in worker._definitions(task, broker.registry_for(task))
    }


def test_long_line_pages_and_stale_edit_precondition(tmp_path):
    from aiive.context.run_context import RunContext
    from aiive.tools.workspace_files import EditFileTool, read_page
    from tests.tool_helpers import invoke_test_tool

    path = tmp_path / "sample.txt"
    path.write_bytes(b"x" * 65_535 + b"\r\nsecond\n")
    first = read_page(path, limit=8000)
    second = read_page(path, start_line=first["next_start_line"], char_offset=first["next_char_offset"], limit=100)
    assert (first["next_start_line"], first["next_char_offset"]) == (1, 8000)
    assert first["line_count"] == 2 and second["content"] == "x" * 100
    rejected = invoke_test_tool(EditFileTool, "sample.txt", "second", "updated",
                                expected_sha256="0" * 64,
                                ctx=RunContext(thread_id="thread", trace_id="test", task_workspace=str(tmp_path)))
    assert rejected["error_type"] == "edit_conflict" and path.read_bytes().endswith(b"second\n")


def test_mcp_tool_hints_distinguish_auth_from_tool_level_secret_access():
    from aiive.mcp.bootstrap import register_capability_tools
    from aiive.tools.registry import ToolRegistry

    registry = ToolRegistry()
    register_capability_tools(
        registry, capability_name="fixture", db_capability_id="mcp:fixture", uses_credentials=True,
        tools=[
            {"name": "search_address", "input_schema": {"type": "object"}},
            {"name": "update_preview", "annotations": {"readOnlyHint": True}},
            {"name": "remove_record", "annotations": {"readOnlyHint": False}},
            {"name": "get_secret", "can_access_secret": True},
        ],
    )
    search = registry.get("mcp_fixture_search_address").safety
    assert not search.writes_external_world and not search.can_access_secret
    assert not registry.get("mcp_fixture_update_preview").safety.writes_external_world
    assert registry.get("mcp_fixture_remove_record").safety.can_delete
    assert registry.get("mcp_fixture_get_secret").safety.can_access_secret


def test_subagent_runs_in_isolation_and_returns_owned_result(db_session):
    from aiive.worker.job_types import MAIN_AGENT_TASK_TERMINAL

    repo, parent = task_for(db_session, brief={"scope": {"read_only": True}})
    agent = ScriptedWorkerAgent(
        worker_call("spawn_subagent", {"goal": "Inspect the sample", "expected_result": "State the result", "read_only": False}),
        worker_call("ask_user", {"question": "Waiting for parent input"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(parent.id)["status"] == "blocked_user"
    child = db_session.query(AgentTask).filter_by(parent_task_id=parent.id).one()
    assert child.task_brief["scope"]["read_only"] and child.delegation_id
    assert {task.id for task in TaskReadRepository(db_session).tasks(thread_id=parent.thread_id)} == {parent.id}
    assert not db_session.query(AgentTaskEvent).filter_by(task_id=child.id, event_type="assistant_message").count()
    child_agent = ScriptedWorkerAgent(worker_call("finish", {"summary": "Sample inspected"}))
    assert PersistentTaskRuntime(db_session, agent_executor=child_agent).run(child.id)["status"] == "succeeded"
    assert "Waiting for parent input" not in str(child_agent.contexts)
    assert not db_session.query(OutboxJob).filter(
        OutboxJob.job_type == MAIN_AGENT_TASK_TERMINAL,
        OutboxJob.payload["task_id"].as_string() == child.id,
    ).count()
    repo.send_input(parent.id, "Continue")
    db_session.commit()
    resumed = ScriptedWorkerAgent(
        worker_call("task_get_subagent", {"subagent_id": child.id}),
        worker_call("finish", {"summary": "Parent complete"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=resumed).run(parent.id)["status"] == "succeeded"
    assert "Sample inspected" in str(resumed.contexts[-1])
    assert repo.detail(parent)["subagents"][0]["task_id"] == child.id


def test_child_terminal_event_wakes_only_the_parent_watch(db_session):
    from aiive.task_runtime.goal_events import DISPATCH_JOB_TYPE, event_from_job_payload
    from aiive.task_runtime.subagents import spawn_subagent
    from aiive.task_runtime.watchers import WatcherService

    repo, parent = task_for(db_session)
    other = repo.create_task(thread_id=parent.thread_id, goal="Other task", enqueue=False)
    _, run = repo.start_run(parent.id, trigger="test")
    child = spawn_subagent(repo, parent, delegation_id="inspect", goal="Inspect",
                           expected_result="Finding", context_refs=[], read_only=True)
    watcher = WatcherService(db_session)
    watcher.create_from_proposal(parent, {"watch_type": "event",
                                 "config": {"event_type": "task_completed", "task_id": child["task_id"]}})
    watcher.create_from_proposal(other, {"watch_type": "event", "config": {"event_type": "task_completed"}})
    repo.finish_run(run)
    repo.transition_task(parent, "blocked_user")
    repo.transition_task(other, "blocked_user")
    db_session.commit()

    agent = ScriptedWorkerAgent(worker_call("finish", {"summary": "Finding"}))
    PersistentTaskRuntime(db_session, agent_executor=agent).run(child["task_id"])
    job = db_session.query(OutboxJob).filter_by(job_type=DISPATCH_JOB_TYPE).one()
    assert watcher.deliver_event(event_from_job_payload(job.payload)) == 1
    assert parent.status == "queued" and other.status == "blocked_user"


def test_child_cannot_read_a_sibling_result_and_parent_cancel_stops_children(db_session):
    from aiive.task_runtime.subagents import spawn_subagent, subagent_result

    repo, parent = task_for(db_session)
    args = {"goal": "Explore", "expected_result": "Summary", "context_refs": [], "read_only": True}
    first = spawn_subagent(repo, parent, delegation_id="one", **args)
    assert spawn_subagent(repo, parent, delegation_id="one", **args)["task_id"] == first["task_id"]
    second = spawn_subagent(repo, parent, delegation_id="two", **args)
    child = repo.get_task(first["task_id"])
    with pytest.raises(ValueError, match="subagent_unavailable"):
        subagent_result(repo, child, second["task_id"])
    repo.cancel_task(parent.id)
    assert all(row.status == "cancelled" for row in db_session.query(AgentTask).filter_by(parent_task_id=parent.id))
