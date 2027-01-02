"""Worker context budgets, workspace scope and isolated child execution."""
import json
from unittest.mock import Mock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, message_to_dict

from aiive.control.capability_broker import CapabilityBroker
from aiive.core.llm_client import LLMClientError
from aiive.db.models import AgentTask, AgentTaskEvent, OutboxJob, Thread
from aiive.runtime.context_budget import ContextBudget
from aiive.runtime.token_models import TokenCount
from aiive.task_runtime.compaction import eligible_boundaries, fit_conversation
from aiive.task_runtime.conversation import ConversationStore, unique_call_ids
from aiive.task_runtime.errors import ContextCapacityError
from aiive.task_runtime.read_repository import TaskReadRepository
from aiive.task_runtime.repository import TaskRepository
from aiive.task_runtime.runtime import PersistentTaskRuntime
from tests.support import ScriptedWorkerAgent, worker_call


def task_for(db, *, brief=None):
    thread = Thread(title="Worker phase contracts")
    db.add(thread)
    db.flush()
    repo = TaskRepository(db)
    return repo, repo.create_task(thread_id=thread.id, goal="Parent task", task_brief=brief, enqueue=False)


def test_compaction_preserves_last_delivered_correction_across_checkpoints(db_session):
    from aiive.forget.concurrency import forget_revision

    repo, task = task_for(db_session)
    repo.start_run(task.id, trigger="test")
    store = ConversationStore(repo, task)
    repo.send_input(task.id, "Pause the release.")
    source = TaskReadRepository(db_session).signals(task.id, ["user_input_received"])[0]
    PersistentTaskRuntime(db_session)._deliver_signals(task, store)
    for _ in range(2):
        for index in range(13):
            store.note(f"Observation {index} " + "detail " * 100)
        db_session.commit()
        fitted, _, _ = fit_conversation(
            store, [], store.events(), budget=ContextBudget(2000, 300), revision=forget_revision(db_session),
            count=lambda msgs, _: TokenCount(sum(len(str(m.content)) for m in msgs) // 4, 0),
            summarize=lambda *_: (AIMessage(content="Made some edits."), {}), model_id="test",
        )
        assert "Pause the release." in fitted[0].content
        assert f"sequence={source.sequence}" in fitted[0].content
        db_session.expire_all()


def test_compaction_persists_incremental_summary_and_keeps_raw_events(db_session):
    from aiive.forget.concurrency import forget_revision

    repo, task = task_for(db_session)
    _, run = repo.start_run(task.id, trigger="test")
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
    db_session.refresh(run)
    assert run.token_usage["prompt_tokens"] == task.usage["prompt_tokens"] > 0
    assert run.token_usage["prompt_tokens"] == summary.payload["token_usage"]["prompt_tokens"]
    # Under capacity pressure the recency window shrinks to one message, so
    # the largest fitting prefix includes the first eight notes.
    assert summary.payload["through_sequence"] == events[7].sequence


def test_oversized_latest_batch_is_summarized_in_parts_and_committed_once(db_session):
    from aiive.forget.concurrency import forget_revision

    repo, task = task_for(db_session)
    repo.start_run(task.id, trigger="test")
    store = ConversationStore(repo, task)
    store.note("Keep the original request")
    calls = [worker_call("read_file", {"path": name}) for name in ("a.py", "b.py")]
    store.append(AIMessage(content="", tool_calls=calls))
    for call in calls:
        store.append(ToolMessage(name="read_file", tool_call_id=call["id"],
                                 content=call["args"]["path"] + "x" * 8000 + "END"))
    events = store.events()
    requests = []
    budget = ContextBudget(2000, 300)

    def summarize(messages, max_output, estimated_input):
        assert estimated_input <= budget.hard_input_limit
        assert not any(item.event_type == "context_compacted" for item in store.events())
        requests.append(messages[-1].content)
        return AIMessage(content="Read files; retain original request."), {"prompt_tokens": estimated_input}

    fitted, _, _ = fit_conversation(
        store, [], events, budget=budget, revision=forget_revision(db_session),
        count=lambda msgs, _: TokenCount(sum(len(str(m.content)) for m in msgs) // 4, 0),
        summarize=summarize, model_id="test",
    )
    assert len(requests) > 1 and "".join(requests).count("END") == 2
    assert len(fitted) == 1 and "Read files" in fitted[0].content
    assert len(store.load(events)) == 4
    assert store.load() == fitted
    assert db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="context_compacted").count() == 1


def test_compaction_uses_assignment_and_plan_and_can_reopen_a_cited_receipt(db_session):
    from aiive.forget.concurrency import forget_revision
    from aiive.task_runtime.schemas import ControlDecision

    repo, task = task_for(db_session)
    task, run = repo.start_run(task.id, trigger="test")
    task.task_state = {**(task.task_state or {}), "plan": ["Compare the serializers"]}
    store = ConversationStore(repo, task)
    call = worker_call("read_file", {"path": "codec.py"})
    store.append(AIMessage(content="", tool_calls=[call]))
    raw = "source line\n" * 360 + "return encoded"
    receipt = store.append(ToolMessage(name="read_file", tool_call_id=call["id"], content=raw))
    for index in range(80):
        store.note(f"Observation {index} " + "x" * 250)
    db_session.commit()
    prefix = [HumanMessage("Do not edit generated files.")]
    original = store.load()

    def count(messages, _):
        return TokenCount(sum(len(m.text) for m in messages), 0)

    def summarize(messages, _, estimated_input):
        assert count(messages, False).safe_tokens == estimated_input
        assert prefix[0].text in messages[-1].text
        assert "Compare the serializers" in messages[-1].text
        assert f'"sequence":{receipt.sequence},' in messages[-1].text
        assert "return encoded" in messages[-1].text
        return AIMessage(content=f"See task_read_history(sequence={receipt.sequence})"), {}

    budget = ContextBudget(30000, 1000)
    fitted, _, active = fit_conversation(
        store, prefix, store.events(), budget=budget, revision=forget_revision(db_session),
        count=count, summarize=summarize, model_id="test",
    )
    assert fitted[0] == prefix[0] and "task_read_history" in fitted[1].text
    assert len(fitted[2:]) > 6
    assert fitted[2:] == original[-len(fitted[2:]):]
    assert count(fitted[2:], False).safe_tokens <= budget.hard_input_limit - budget.worker_compaction_trigger
    assert store.load(active) == store.load() == fitted[1:]
    assert receipt.id not in {row.id for row in active}
    runtime = PersistentTaskRuntime(db_session)

    def retrieve(**kwargs):
        return runtime._context_decision(task, run, ControlDecision(
            decision="read_history", sequence=receipt.sequence, **kwargs,
        ))

    first = retrieve()
    assert first["tool"] == "read_file" and first["next_offset"]
    second = retrieve(offset=first["next_offset"])
    assert first["content"] + second["content"] == raw
    assert second["next_offset"] is None
    assert retrieve(inputs_only=True)["error_type"] == "history_event_unavailable"


def test_pending_calls_only_consider_the_latest_decision_batch(db_session, monkeypatch):
    repo, task = task_for(db_session)
    store = ConversationStore(repo, task)
    first, left, right = [worker_call("read_file", {"path": path}) for path in ("a", "b", "c")]
    store.append(AIMessage(content="", tool_calls=[first]))
    store.append(ToolMessage(tool_call_id=first["id"], content="old"))
    latest = store.append(AIMessage(content="", tool_calls=[left, right]))
    store.note("New user input while reads are running")
    result = store.append(ToolMessage(tool_call_id=right["id"], content="done"))
    db_session.commit()
    monkeypatch.setattr(store, "events", lambda: pytest.fail("replayed entire conversation"))
    assert [row.id for row in store.latest_batch()] == [latest.id, result.id]
    assert [call["id"] for call in store.pending_calls()] == [left["id"]]
    store.append(ToolMessage(tool_call_id=left["id"], content="done"))
    db_session.commit()
    assert store.pending_calls() == []


def test_compaction_boundary_preserves_pairing(db_session):
    repo, task = task_for(db_session)
    store = ConversationStore(repo, task)
    store.note("Keep this goal")
    store.append(AIMessage(content="", tool_calls=[{"id": "unfinished", "name": "read_file", "args": {"path": "sample"}}]))
    for index in range(8):
        store.note(f"Note {index}")
    assert eligible_boundaries(store, store.events()) == [1]


@pytest.mark.parametrize("tool", ["run_shell", "read_file", "search_files"])
def test_only_committed_summary_replaces_tool_history(db_session, tool):
    from aiive.forget.concurrency import forget_revision
    from aiive.runtime.tool_output_guard import guard_tool_output

    repo, task = task_for(db_session)
    repo.start_run(task.id, trigger="test")
    store = ConversationStore(repo, task)
    source = "file line\n" * 550 + "def register_target(): pass"
    summary = guard_tool_output(tool, {"ok": True, "result": {"stdout": source, "preview_chars": 8000}}).content
    assert json.loads(summary)["result"]["stdout"] == source
    for i in range(12):
        store.append(AIMessage(content="", tool_calls=[{"id": str(i), "name": tool, "args": {}}]))
        store.append(ToolMessage(name=tool, tool_call_id=str(i), content=json.dumps({
            "summary": summary, "exit_code": 0, "evidence_id": str(i),
            "output_artifacts": {"stdout": {"artifact_id": str(i)}},
        })))
    events = store.events()
    raw = store.load(events)

    def fit(window, summarize):
        return fit_conversation(
            store, [], events, budget=ContextBudget(window, 500), revision=forget_revision(db_session),
            count=lambda msgs, _: TokenCount(sum(len(str(m.content)) for m in msgs) // 4, 0),
            summarize=summarize, model_id="test",
        )[0]

    assert fit(256000, lambda *_: pytest.fail("unnecessary compaction")) == raw
    size = sum(len(str(m.content)) for m in raw) // 4
    assert fit(size + 900, lambda *_: (AIMessage(content=""), {})) == raw
    assert not any(row.event_type == "context_compacted" for row in store.events())

    def summarize(prompt, *_):
        assert "register_target" in prompt[-1].content
        return AIMessage(content="Source defines register_target"), {}

    fitted = fit(size + 900, summarize)
    assert "Source defines register_target" in fitted[0].content
    assert fitted[1:] == raw[-6:]
    assert store.load() == fitted
    assert store.load(events) == raw


def test_direct_file_access_and_default_resident_tools(db_session, tmp_path):
    root = tmp_path / "selected"
    root.mkdir()
    _repo, task = task_for(db_session, brief={"scope": {"capability_policy": "unified"}})
    worker = PersistentTaskRuntime(db_session)
    broker = CapabilityBroker(db_session)
    inside = broker.prepare(task, "write_file", {"path": str(root / "inside.txt"), "content": "small"})
    outside = broker.prepare(task, "write_file", {"path": str(tmp_path / "outside.txt"), "content": "small"})
    assert inside.decision.outcome == "allow"
    assert outside.decision.outcome == "allow"
    assert {"read_file", "list_files", "search_files", "apply_patch", "run_shell"} <= {
        item["function"]["name"] for item in worker._definitions(task, broker.registry_for(task))
    }


def test_long_line_pages_and_stale_edit_precondition(tmp_path):
    from aiive.tools.workspace_files import EditFileTool, read_page
    from tests.tool_helpers import invoke_test_tool

    path = tmp_path / "sample.txt"
    path.write_bytes(b"x" * 65_535 + b"\r\nsecond\n")
    first = read_page(path, max_chars=8000)
    second = read_page(path, start_line=first["next_start_line"], char_offset=first["next_char_offset"], max_chars=100)
    assert (first["next_start_line"], first["next_char_offset"]) == (1, 8000)
    assert first["line_count"] == 2 and second["content"] == "x" * 100
    rejected = invoke_test_tool(EditFileTool, str(path), "second", "updated",
                                expected_sha256="0" * 64)
    assert rejected["error_type"] == "edit_conflict" and path.read_bytes().endswith(b"second\n")


def test_mcp_tool_hints_use_real_tools_list_contract():
    from aiive.mcp.bootstrap import register_capability_tools
    from aiive.tools.registry import ToolRegistry

    registry = ToolRegistry()
    register_capability_tools(
        registry, capability_name="fixture", db_capability_id="mcp:fixture",
        tools=[
            {"name": "search_address", "description": "search", "input_schema": {"type": "object"}},
            {"name": "update_preview", "description": "preview", "input_schema": {"type": "object"},
             "annotations": {"readOnlyHint": True}},
            {"name": "remove_record", "description": "remove", "input_schema": {"type": "object"},
             "annotations": {"readOnlyHint": False}},
        ],
    )
    search = registry.get("mcp_fixture_search_address").safety
    assert not search.writes_external_world and not search.can_access_secret
    assert not registry.get("mcp_fixture_update_preview").safety.writes_external_world
    assert registry.get("mcp_fixture_remove_record").safety.can_delete
    assert all(not item.safety.can_access_secret for item in registry.registrations())


def test_subagent_runs_in_isolation_and_returns_owned_result(db_session):
    from aiive.worker.job_types import MAIN_AGENT_TASK_TERMINAL

    repo, parent = task_for(db_session, brief={"scope": {"read_only": True}})
    agent = ScriptedWorkerAgent(
        worker_call("spawn_subagent", {"goal": "Inspect the sample", "expected_result": "State the result", "read_only": False}),
        worker_call("ask_user", {"question": "Waiting for parent input"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(parent.id)["status"] == "blocked_user"
    child = db_session.query(AgentTask).filter_by(parent_task_id=parent.id).one()
    assert child.goal == "Inspect the sample" and child.delegation_id
    assert child.task_brief["scope"]["read_only"]
    assert {task.id for task in TaskReadRepository(db_session).tasks(thread_id=parent.thread_id)} == {parent.id}
    assert not db_session.query(AgentTaskEvent).filter_by(task_id=child.id, event_type="assistant_message").count()
    child_agent = ScriptedWorkerAgent(worker_call("finish", {"summary": "Sample inspected"}))
    assert PersistentTaskRuntime(db_session, agent_executor=child_agent).run(child.id)["status"] == "succeeded"
    assert "Waiting for parent input" not in str(child_agent.contexts)
    assert "只读：不得修改任何文件或外部状态" in str(child_agent.contexts)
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


def test_parent_can_deliver_reported_child_file_without_copying_bytes(db_session):
    from aiive.db.models import TaskArtifact
    from aiive.storage.object_store import put_content_addressed
    from aiive.task_runtime.read_repository import inherit_sources
    from aiive.task_runtime.subagents import spawn_subagent, subagent_result

    repo, parent = task_for(db_session)
    child = spawn_subagent(repo, parent, delegation_id="write", goal="Write",
                           expected_result="Report", context_refs=[], read_only=False)["task_id"]
    ref, digest = put_content_addressed("task-artifacts", b"output", {})
    items = []
    for index in range(13):
        item = TaskArtifact(task_id=child, artifact_type="shell_log" if index else "file",
                            name=f"output-{index}", object_bucket=ref.bucket, object_key=ref.key,
                            content_hash=digest, mime_type="text/plain", content_size=6)
        db_session.add(item)
        db_session.flush()
        inherit_sources(db_session, "task_artifact", item.id, [("agent_task", child)])
        items.append(item.id)
    script = ScriptedWorkerAgent(worker_call("finish", {"summary": "Done", "artifact_refs": items[:1]}))
    assert PersistentTaskRuntime(db_session, agent_executor=script).run(child)["status"] == "succeeded"
    result = subagent_result(repo, parent, child)["result"]
    assert result["artifacts"][0]["id"] == items[0]
    assert result["artifacts"][0]["deliverable"]
    other = repo.create_task(thread_id=parent.thread_id, goal="Other", enqueue=False)
    reader = TaskReadRepository(db_session)
    assert reader.delivery_artifact(other.id, items[0]) is None
    assert reader.delivery_artifact(parent.id, items[1]) is None
    agent = ScriptedWorkerAgent(worker_call("finish", {"summary": "Delivered", "artifact_refs": items[:1]}))
    report = PersistentTaskRuntime(db_session, agent_executor=agent).run(parent.id)["report"]
    adopted = reader.get_artifact(parent.id, report["artifact_refs"][0])
    assert adopted is not None and adopted.id != items[0] and adopted.object_key == ref.key
    assert reader.get_artifact(parent.id, items[0]) is None


@pytest.mark.parametrize("any_child", [True, False])
def test_sibling_question_wakes_parent_waiting_for_another_child(db_session, any_child):
    from aiive.task_runtime.goal_events import DISPATCH_JOB_TYPE, event_from_job_payload
    from aiive.task_runtime.subagents import spawn_subagent
    from aiive.task_runtime.watchers import WatcherService

    repo, parent = task_for(db_session)
    first, second = [spawn_subagent(repo, parent, delegation_id=name, goal=name,
                                    expected_result="Report", context_refs=[], read_only=True)["task_id"]
                     for name in ("A", "B")]
    config = {"event_type": "subagent_update"} if any_child else {"event_type": "task_completed", "task_id": first}
    agent = ScriptedWorkerAgent(worker_call("watch", {"watch": {"watch_type": "event", "config": config}}))
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(parent.id)["status"] == "blocked_user"
    ask = ScriptedWorkerAgent(worker_call("ask_user", {"question": "Which branch?"}))
    PersistentTaskRuntime(db_session, agent_executor=ask).run(second)
    job = db_session.query(OutboxJob).filter_by(job_type=DISPATCH_JOB_TYPE).one()
    event = event_from_job_payload(job.payload)
    watcher = WatcherService(db_session)
    assert watcher.deliver_event(event) == 1
    assert watcher.deliver_event(event) == 0
    assert parent.status == "queued"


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


def test_parent_receives_child_question_then_answers_and_reads_full_report(db_session):
    from aiive.task_runtime.goal_events import DISPATCH_JOB_TYPE, event_from_job_payload
    from aiive.task_runtime.subagents import spawn_subagent, subagent_result, answer_subagent
    from aiive.task_runtime.watchers import WatcherService

    repo, parent = task_for(db_session)
    child_id = spawn_subagent(repo, parent, delegation_id="review", goal="Inspect",
                               expected_result="Findings", context_refs=[], read_only=True)["subagent_id"]
    watch = {"watch_type": "event", "config": {"event_type": "task_completed", "task_id": child_id}}
    waiting = ScriptedWorkerAgent(worker_call("watch", {"watch": watch}))
    assert PersistentTaskRuntime(db_session, agent_executor=waiting).run(parent.id)["status"] == "blocked_user"
    child_agent = ScriptedWorkerAgent(worker_call("ask_user", {"question": "Which revision?"}))
    assert PersistentTaskRuntime(db_session, agent_executor=child_agent).run(child_id)["status"] == "blocked_user"
    job = db_session.query(OutboxJob).filter_by(job_type=DISPATCH_JOB_TYPE).one()
    assert "Which revision?" not in str(job.payload)
    watcher = WatcherService(db_session)
    event = event_from_job_payload(job.payload)
    assert watcher.deliver_event(event) == 1 and watcher.deliver_event(event) == 0
    assert parent.status == "queued"
    question = subagent_result(repo, parent, child_id)
    assert question["question"] == "Which revision?"
    seq = question["question_sequence"]
    with pytest.raises(ValueError, match="subagent_question_changed"):
        answer_subagent(repo, parent, child_id, seq+1, "stale")
    relay = ScriptedWorkerAgent(
        worker_call("task_get_subagent", {"subagent_id": child_id}),
        worker_call("task_answer_subagent", {"subagent_id": child_id, "question_sequence": seq, "answer": "Use main."}),
        worker_call("watch", {"watch": watch}),
    )
    db_session.commit()
    assert PersistentTaskRuntime(db_session, agent_executor=relay).run(parent.id)["status"] == "blocked_user"
    assert "subagent_question" in str(relay.contexts[0]) and "Which revision?" in str(relay.contexts[1])
    assert repo.get_task(child_id).status == "queued"
    assert watcher.deliver_event(event) == 0
    long_report = "Detailed findings. " * 1000 + "END"
    resumed = ScriptedWorkerAgent(worker_call("finish", {"summary": long_report}))
    assert PersistentTaskRuntime(db_session, agent_executor=resumed).run(child_id)["status"] == "succeeded"
    assert any("【父任务答复】Use main." in str(m.content) for m in resumed.contexts[0])
    assert not any("【用户补充】Use main." in str(m.content) for m in resumed.contexts[0])
    terminal = db_session.query(OutboxJob).filter_by(job_type=DISPATCH_JOB_TYPE).filter(OutboxJob.id != job.id).one()
    assert watcher.deliver_event(event_from_job_payload(terminal.payload)) == 1
    cursor = ""
    parts = []
    while True:
        page = subagent_result(repo, parent, child_id, cursor)["result"]
        parts.append(page["conclusions"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(parts) > 1 and "".join(parts) == long_report


@pytest.mark.parametrize("operation", ["watch", "finish"])
def test_child_question_arriving_before_watch_does_not_leave_parent_asleep(db_session, operation):
    from aiive.task_runtime.subagents import spawn_subagent

    repo, parent = task_for(db_session)
    child = spawn_subagent(repo, parent, delegation_id="first", goal="Inspect",
                            expected_result="Findings", context_refs=[], read_only=True)
    ask = ScriptedWorkerAgent(worker_call("ask_user", {"question": "Which project?"}))
    PersistentTaskRuntime(db_session, agent_executor=ask).run(child["task_id"])
    watch = {"watch_type": "event", "config": {"event_type": "task_completed", "task_id": child["task_id"]}}
    agent = ScriptedWorkerAgent(
        worker_call(operation, {"watch": watch} if operation == "watch" else {"summary": "premature"}),
        worker_call("task_get_subagent", {"subagent_id": child["task_id"]}),
        worker_call("ask_user", {"question": "Which project?"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(parent.id)
    assert result["question"] == "Which project?"
    assert "subagent_question_pending" in str(agent.contexts[1])
    assert "question_sequence" in str(agent.contexts[2])


def test_worker_recovers_long_input_pages_and_never_reads_internal_messages_as_history(db_session):
    repo, task = task_for(db_session)
    text = "长任务新约束" * 900 + "终点"
    repo.send_input(task.id, text)
    row = TaskReadRepository(db_session).signals(task.id, ["user_input_received"])[0]
    private = ConversationStore(repo, task).note("not in the public event history")
    db_session.commit()
    agent = ScriptedWorkerAgent(
        worker_call("read_history", {"inputs_only": True}),
        worker_call("read_history", {"sequence": row.sequence}),
        worker_call("read_history", {"sequence": row.sequence, "offset": 4000}),
        worker_call("read_history", {"sequence": private.sequence}),
        worker_call("finish", {"summary": "OK"}),
    )
    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    receipts = [json.loads(m.content) for m in agent.contexts[-1] if isinstance(m, ToolMessage)]
    assert [item["sequence"] for item in receipts[0]["events"]] == [row.sequence]
    assert receipts[1]["next_offset"] == 4000 and receipts[2]["next_offset"] is None
    assert json.loads(receipts[1]["content"] + receipts[2]["content"])["content"] == text
    assert receipts[3]["error_type"] == "history_event_unavailable"


def test_skill_budget_exposes_all_selected_skills_and_continuation(db_session, monkeypatch):
    from aiive.skills.catalog import SkillService, SkillDefinition

    skills = {key: SkillDefinition(skill_id=key, name=key, version="1", description=key, capabilities=(),
                                   instructions=key * 7000 + "END") for key in ("alpha", "beta")}
    monkeypatch.setattr(SkillService, "get", lambda self, key: skills.get(key))
    _, task = task_for(db_session, brief={"skill_ids": list(skills)})
    agent = ScriptedWorkerAgent(
        worker_call("load_skill", {"skill_id": "alpha", "offset": 6000}),
        worker_call("finish", {"summary": "Read"}),
    )
    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    block = next(str(m.content) for m in agent.contexts[0] if "## Skill" in str(m.content))
    assert "skill_id=alpha，offset=6000" in block and "skill_id=beta，offset=6000" in block
    receipt = json.loads(next(m.content for m in agent.contexts[-1] if isinstance(m, ToolMessage)))
    assert receipt["next_offset"] == 10000
    assert receipt["skill"]["instructions"] == skills["alpha"].instructions[6000:10000]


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


def test_decision_forces_compaction_and_retries_once_after_context_overflow(db_session, monkeypatch):
    from aiive.task_runtime.agent_executor import TaskAgentExecutor
    from aiive.tools.registry import ToolRegistry

    repo, task = task_for(db_session)
    repo.start_run(task.id, trigger="test")
    model = Mock()
    bound = Mock()
    bound.invoke.side_effect = [
        LLMClientError("ctx", code="llm_context_window_exceeded"),
        AIMessage(content="ok"),
    ]
    model.bind_tools.return_value = bound
    forced: list[bool] = []

    def fake_fit(store, prefix, events, **kwargs):
        forced.append(bool(kwargs.get("force")))
        return [], TokenCount(10, 0), events

    monkeypatch.setattr("aiive.task_runtime.compaction.fit_conversation", fake_fit)
    decision = TaskAgentExecutor(db_session, chat_model=model).decide(
        task, [], execution=ToolRegistry(), available=ToolRegistry(),
    )
    assert decision.message.content == "ok"
    assert forced == [False, True]
    assert bound.invoke.call_count == 2


def test_decision_does_not_retry_a_second_context_overflow(db_session, monkeypatch):
    from aiive.task_runtime.agent_executor import TaskAgentExecutor
    from aiive.tools.registry import ToolRegistry

    repo, task = task_for(db_session)
    repo.start_run(task.id, trigger="test")
    model = Mock()
    bound = Mock()
    bound.invoke.side_effect = [
        LLMClientError("ctx", code="llm_context_window_exceeded"),
        LLMClientError("ctx", code="llm_context_window_exceeded"),
    ]
    model.bind_tools.return_value = bound
    forced: list[bool] = []

    def fake_fit(store, prefix, events, **kwargs):
        forced.append(bool(kwargs.get("force")))
        return [], TokenCount(10, 0), events

    monkeypatch.setattr("aiive.task_runtime.compaction.fit_conversation", fake_fit)
    with pytest.raises(LLMClientError):
        TaskAgentExecutor(db_session, chat_model=model).decide(
            task, [], execution=ToolRegistry(), available=ToolRegistry(),
        )
    assert forced == [False, True]
    assert bound.invoke.call_count == 2


def test_compaction_propagates_transient_model_error(db_session):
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

    def summarize(*_args):
        raise LLMClientError("timeout", code="llm_timeout")

    with pytest.raises(LLMClientError) as excinfo:
        fit_conversation(
            store, [], events, budget=ContextBudget(2000, 300), revision=forget_revision(db_session),
            count=count, summarize=summarize, model_id="test",
        )
    assert excinfo.value.code == "llm_timeout"


def test_conversation_events_read_checkpoint_plus_increment_only(db_session):
    repo, task = task_for(db_session)
    task, run = repo.start_run(task.id, trigger="test")
    store = ConversationStore(repo, task)
    original = store.note("original message A")
    during = store.note("new message B")
    checkpoint = repo.append_event(
        task.id, "context_compacted",
        {"from_sequence": original.sequence, "through_sequence": original.sequence,
         "message": message_to_dict(HumanMessage("summary"))},
        visibility="internal", run_id=run.id,
    )
    after = store.note("new message C")
    db_session.commit()

    events = store.events()
    ids = [row.id for row in events]
    assert original.id not in ids
    assert ids.count(checkpoint.id) == 1
    assert during.id in ids and after.id in ids
    assert [message.content for message in store.load(events)] == ["summary", "new message B", "new message C"]


def test_two_checkpoints_covering_the_same_original_tail_reload_the_newest(db_session):
    repo, task = task_for(db_session)
    task, run = repo.start_run(task.id, trigger="test")
    store = ConversationStore(repo, task)
    first = store.note("First observation")
    second = store.note("Second observation")
    store.note("Recent observation")
    for through, text in ((first, "Only first"), (second, "Both observations")):
        repo.append_event(task.id, "context_compacted", {
            "from_sequence": first.sequence, "through_sequence": through.sequence,
            "message": message_to_dict(HumanMessage(text)),
        }, run_id=run.id, visibility="internal")
    db_session.commit()
    db_session.expire_all()
    assert [message.text for message in store.load()] == ["Both observations", "Recent observation"]
    assert len(store.events()) == 2


def test_assignment_survives_checkpoint_reload_without_duplicate_fields(db_session):
    from aiive.task_runtime.context_engine import ContextEngine
    from aiive.tools.registry import ToolRegistry

    repo, task = task_for(db_session, brief={"constraints": ["Do not publish"], "acceptance_criteria": ["Ship a report"]})
    task, run = repo.start_run(task.id, trigger="test")
    store = ConversationStore(repo, task)
    PersistentTaskRuntime(db_session)._bootstrap(task, store)
    old = store.note("Historical detail")
    registry = ToolRegistry()
    first = ContextEngine(db_session).build(task, execution=registry, available=registry)
    repo.append_event(task.id, "context_compacted", {
        "from_sequence": old.sequence, "through_sequence": old.sequence,
        "message": message_to_dict(HumanMessage("Summary of previous work")),
    }, visibility="internal", run_id=run.id)
    db_session.commit()
    db_session.expire_all()
    resumed = ContextEngine(db_session).build(task, execution=registry, available=registry)
    assert first.prefix == resumed.prefix
    projected = resumed.request([*resumed.prefix, *store.load(resumed.events)])
    text = "\n".join(str(message.content) for message in projected)
    for needle in (f"【任务】{task.goal}", "Do not publish", "Ship a report", "Summary of previous work"):
        assert text.count(needle) == 1
    assert "Historical detail" not in text


def test_changing_guidance_and_experience_preserves_history_prefix(db_session, tmp_path, monkeypatch):
    from aiive.task_runtime.context_engine import ContextEngine
    from aiive.tools.registry import ToolRegistry

    repo, task = task_for(db_session)
    repo.start_run(task.id, trigger="test")
    store = ConversationStore(repo, task)
    PersistentTaskRuntime(db_session)._bootstrap(task, store)
    store.note("Existing work")
    guidance = tmp_path / "AGENTS.md"
    task.task_state = {**task.task_state, "project_guidance_paths": [str(guidance)]}
    guidance.write_text("First rule", encoding="utf-8")
    engine = ContextEngine(db_session)
    registry = ToolRegistry()
    choices = iter([[{"kind": "skill", "id": "old"}], [{"kind": "skill", "id": "new"}]])
    monkeypatch.setattr(engine, "experience", lambda *_: next(choices))

    def request():
        decision = engine.build(task, execution=registry, available=registry)
        return decision.request([*decision.prefix, *store.load(decision.events)])

    first = request()
    guidance.write_text("Second rule", encoding="utf-8")
    second = request()
    assert first[:-1] == second[:-1] and first[-2].content == "Existing work"
    assert "First rule" in first[-1].content and "First rule" not in second[-1].content
    state = json.loads(second[-1].content)["current_state"]
    assert state["project_guidance"][0]["content"] == "Second rule"
    assert state["experience"][0]["id"] == "new"


def test_context_updated_tracks_configuration_change_and_prefix_uses_latest(db_session):
    from copy import deepcopy

    from aiive.task_runtime.context_engine import ContextEngine

    repo, task = task_for(db_session)
    task, _run = repo.start_run(task.id, trigger="test")
    engine = ContextEngine(db_session)
    configuration = {
        "workspace": None, "workspaces": [], "desktop_workspaces": [],
        "runtime": {"os": "Linux"}, "task": {"scope": {"read_only": True}},
        "temporal": {"timezone": "Asia/Shanghai"},
    }
    engine.task_context = lambda _task, reporting=False: deepcopy(configuration)

    engine.record_configuration(task, [])
    assert db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="context_updated").count() == 1
    configuration["runtime"]["os"] = "Windows"
    engine.record_configuration(task, [])
    assert db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="context_updated").count() == 2
    from aiive.tools.registry import ToolRegistry

    messages = engine.build(task, execution=ToolRegistry(), available=ToolRegistry()).prefix
    assert '"os": "Windows"' in messages[1].content


def test_targeted_test_schema_contains_only_test_inputs():
    from aiive.core.function_calling import function_definition
    from aiive.tools.registry import get_tool_registry

    registration = get_tool_registry().get("run_selfdev_tests")
    schema = function_definition(registration)["parameters"]
    assert set(schema["properties"]) == {"files", "workspace"}
    assert schema["required"] == ["files"]


def test_context_capacity_failure_completes_task_without_model_report(db_session):
    _repo, task = task_for(db_session)
    agent = Mock()
    agent.decide.side_effect = ContextCapacityError("context_capacity_unrecoverable")

    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    assert result["status"] in {"failed", "partial"}
    db_session.refresh(task)
    assert task.status in {"failed", "partial"}
    assert task.report["stop_reason"] == "context_capacity_unrecoverable"
    agent.decide.assert_called_once()


def test_tool_call_ids_are_unique_across_runs_with_provider_metadata_preserved():
    message = AIMessage(
        content="",
        tool_calls=[{"id": "wire-1", "name": "echo", "args": {}}],
        additional_kwargs={
            "tool_calls": [{"id": "wire-1"}],
            "aiive_call_errors": {"wire-1": {"issue": "bad"}},
        },
    )
    first = unique_call_ids(message)
    second = unique_call_ids(message)
    first_id = first.tool_calls[0]["id"]
    assert first_id != second.tool_calls[0]["id"]
    assert first.additional_kwargs["tool_calls"][0]["id"] == first_id
    assert next(iter(first.additional_kwargs["aiive_call_errors"])) == first_id
    assert first.additional_kwargs["aiive_provider_call_ids"][first_id] == "wire-1"


def test_checkpoint_without_from_sequence_is_ignored(db_session):
    repo, task = task_for(db_session)
    task, run = repo.start_run(task.id, trigger="test")
    store = ConversationStore(repo, task)
    original = store.note("message A")
    malformed = repo.append_event(
        task.id, "context_compacted",
        {"through_sequence": original.sequence, "message": message_to_dict(HumanMessage("bad summary"))},
        visibility="internal", run_id=run.id,
    )
    db_session.commit()

    events = store.events()
    ids = [row.id for row in events]
    assert original.id in ids
    assert malformed.id in ids  # 无有效 checkpoint 时回退返回全部事件，但不得作为摘要使用。
    assert ConversationStore.active_events(events)[0] is None
    assert [message.content for message in store.load(events)] == ["message A"]


def test_success_waits_for_child_and_resumes_to_review_its_report(db_session):
    from aiive.task_runtime.goal_events import DISPATCH_JOB_TYPE, event_from_job_payload
    from aiive.task_runtime.subagents import spawn_subagent
    from aiive.task_runtime.watchers import WatcherService
    from aiive.worker.job_types import MAIN_AGENT_TASK_TERMINAL

    repo, parent = task_for(db_session)
    child = spawn_subagent(repo, parent, delegation_id="review", goal="Inspect the patch",
                           expected_result="Findings", context_refs=[], read_only=True)
    early = ScriptedWorkerAgent(worker_call("finish", {"summary": "premature"}))
    waiting = PersistentTaskRuntime(db_session, agent_executor=early).run(parent.id)
    assert waiting["status"] == "blocked_user" and not parent.report
    assert not db_session.query(OutboxJob).filter_by(job_type=MAIN_AGENT_TASK_TERMINAL).count()

    with pytest.raises(ValueError, match="subagent_cannot_wait_for_parent_completion"):
        WatcherService(db_session).create_from_proposal(repo.get_task(child["task_id"]), {
            "watch_type": "event", "config": {"event_type": "task_completed", "task_id": parent.id},
        })
    author = ScriptedWorkerAgent(worker_call("finish", {"summary": "Found issue A"}))
    PersistentTaskRuntime(db_session, agent_executor=author).run(child["task_id"])
    job = db_session.query(OutboxJob).filter_by(job_type=DISPATCH_JOB_TYPE).one()
    assert WatcherService(db_session).deliver_event(event_from_job_payload(job.payload)) == 1
    review = ScriptedWorkerAgent(
        worker_call("task_get_subagent", {"subagent_id": child["task_id"]}),
        worker_call("finish", {"summary": "Reviewed A"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=review).run(parent.id)
    assert "Found issue A" in str(review.contexts[-1])
    assert result["status"] == "succeeded" and result["report"]["summary"] == "Reviewed A"
    assert db_session.query(OutboxJob).filter_by(job_type=MAIN_AGENT_TASK_TERMINAL).count() == 1
