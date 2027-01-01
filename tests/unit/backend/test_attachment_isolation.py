"""Explicit Worker grants, cache correctness and the real Vision transaction boundary."""

from tests.support import isolate_object_store, ScriptedWorkerAgent, worker_call
from tests.tool_helpers import invoke_test_tool

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace
import uuid

import pytest
from fastapi import HTTPException

from aiive.context.run_context import RunContext
from aiive.db.models import AgentTask, Attachment, Event, Thread, TurnRecord
from aiive.db.forget_models import ContentProvenanceRef
from aiive.forget.phase_a_shield import execute_phase_a_shield
from aiive.runtime import attachment_cache as cache
from aiive.storage import object_store
from aiive.task_runtime.repository import TaskRepository
from aiive.tools import attachment_tools as tools


@pytest.fixture
def files(db_session, tmp_path, monkeypatch):
    isolate_object_store(monkeypatch, tmp_path / "objects")
    monkeypatch.setattr(cache, "DOCUMENT_CACHE", cache.DocumentParseCache())

    @contextmanager
    def session():
        yield db_session

    monkeypatch.setattr(tools, "SessionLocal", session)
    thread = Thread(id=str(uuid.uuid4()))
    db_session.add(thread)
    db_session.flush()
    rows = []
    for name in ["A", "B"]:
        turn = TurnRecord(
            thread_id=thread.id, turn_id=str(uuid.uuid4()), status="completed"
        )
        event = Event(
            thread_id=thread.id,
            trace_id=str(uuid.uuid4()),
            event_type="user_message",
            turn_id=turn.turn_id,
            payload={"content": "process " + name},
        )
        db_session.add_all([turn, event])
        db_session.flush()
        data = (
            "# First\n\n"
            + "payment clause. " * 500
            + "\n\n# Second\n\n"
            + "liability clause. " * 500
        ).encode()
        ref, sha = object_store.put_content_addressed("chat-attachments", data, {})
        row = Attachment(
            thread_id=thread.id,
            event_id=event.id,
            turn_record_id=turn.id,
            filename=name + ".md",
            mime="text/markdown",
            size=len(data),
            sha256=sha,
            object_key=ref.key,
        )
        db_session.add(row)
        db_session.flush()
        rows.append(row)
    return rows, RunContext(thread_id=thread.id, trace_id="attachment-test")


def task_for(db, ctx, ids=None, skill="document_processing", goal="全文处理", full=False):
    initial = {"skill_id": skill}
    if ids is not None:
        initial["attachment_ids"] = ids
        if full:
            initial["full_read_attachment_ids"] = ids
    task = TaskRepository(db).create_task(
        thread_id=ctx.thread_id,
        goal=goal,
        task_brief={"initial_input": initial},
        enqueue=False,
    )
    return task, RunContext(thread_id=ctx.thread_id, trace_id="worker", task_id=task.id)


def test_explicit_allowlist_list_read_progress_and_main(files, db_session):
    (a, b), main = files
    task, worker = task_for(db_session, main, [a.id])
    assert task.task_state["required_attachment_ids"] == [a.id]
    assert task.task_brief["initial_input"]["attachment_ids"] == [a.id]
    assert [
        r["attachment_id"]
        for r in invoke_test_tool(tools.ListThreadAttachmentsTool, ctx=worker)["attachments"]
    ] == [a.id]
    with pytest.raises(ValueError, match="attachment_not_authorized"):
        invoke_test_tool(tools.ReadAttachmentTool, b.id, ctx=worker)
    page = invoke_test_tool(tools.ReadAttachmentTool, a.id, ctx=worker)
    assert page["chunks"] and task.task_state["attachment_read_receipts"][a.id]["ranges"] == [[0, 1]]
    assert {
        r["attachment_id"]
        for r in invoke_test_tool(tools.ListThreadAttachmentsTool, ctx=main)["attachments"]
    } == {a.id, b.id}
    assert invoke_test_tool(tools.ReadAttachmentTool, b.id, ctx=main)["chunks"]
    refs = (
        db_session.query(ContentProvenanceRef)
        .filter_by(owner_type="agent_task", owner_id=task.id)
        .all()
    )
    assert a.event_id in {r.source_id for r in refs}
    assert b.event_id not in {r.source_id for r in refs}


@pytest.mark.parametrize("skill", ["document_processing", "web_research", ""])
def test_missing_grant_cannot_be_supplied_by_skill(files, db_session, skill):
    (a, _), main = files
    task, worker = task_for(db_session, main, skill=skill, goal="attachment " + a.id)
    assert task.task_state["required_attachment_ids"] == []  # Goal text grants nothing.
    assert invoke_test_tool(tools.ListThreadAttachmentsTool, ctx=worker)["attachments"] == []
    error = "attachment_not_authorized"
    with pytest.raises(ValueError, match=error):
        invoke_test_tool(tools.ReadAttachmentTool, a.id, ctx=worker)


def test_multiple_grants_and_forget_before_cache_access(files, db_session, monkeypatch):
    (a, b), main = files
    task, worker = task_for(db_session, main, [a.id, b.id])
    for row in [a, b]:
        page = invoke_test_tool(tools.ReadAttachmentTool, row.id, ctx=worker)
        assert page["chunks"]
    event_id, turn_id, aid, bid = a.event_id, a.turn_record_id, a.id, b.id
    # Sources are recorded at creation, even if no tool ever read this second task.
    unstarted, other = task_for(db_session, main, [aid])
    refs = (
        db_session.query(ContentProvenanceRef)
        .filter_by(owner_type="agent_task", owner_id=unstarted.id)
        .all()
    )
    assert event_id in {r.source_id for r in refs}
    execute_phase_a_shield(db_session, mode="everywhere", turn_ids=[turn_id])
    db_session.commit()
    monkeypatch.setattr(
        cache.DOCUMENT_CACHE,
        "get",
        lambda *args: pytest.fail("permissions must precede cache lookup"),
    )
    with pytest.raises(HTTPException):
        invoke_test_tool(tools.ReadAttachmentTool, aid, ctx=main)
    for context in [worker, other]:
        with pytest.raises(ValueError, match="task_unavailable"):
            invoke_test_tool(tools.ReadAttachmentTool, bid, ctx=context)


@pytest.mark.parametrize(
    "failure",
    [
        "missing",
        "cross_thread",
        "upload_event",
        "system",
        "forgotten",
        "duplicate",
    ],
)
def test_creation_rejects_invalid_grants_atomically(files, db_session, failure):
    (a, _), main = files
    ids, skill = [a.id], "document_processing"
    if failure == "missing":
        ids = ["not-found"]
    elif failure == "cross_thread":
        t = Thread(id=str(uuid.uuid4()))
        db_session.add(t)
        db_session.flush()
        main.thread_id = t.id
    elif failure == "upload_event":
        db_session.get(Event, a.event_id).event_type = "attachment_uploaded"
    elif failure == "system":
        db_session.get(TurnRecord, a.turn_record_id).source = "system_command"
    elif failure == "forgotten":
        execute_phase_a_shield(
            db_session, mode="everywhere", turn_ids=[a.turn_record_id]
        )
    elif failure == "duplicate":
        ids = [a.id, a.id]
    db_session.flush()
    count = db_session.query(AgentTask).count()
    with pytest.raises((ValueError, HTTPException)):
        task_for(db_session, main, ids, skill=skill)
    assert db_session.query(AgentTask).count() == count


def test_delegate_persists_structured_grant(files, db_session, monkeypatch):
    from aiive.task_runtime import tools as meta

    (a, _), main = files
    # Preserve the real test session for inspection after the service's finally.
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setattr(meta, "SessionLocal", lambda: db_session)
    result = invoke_test_tool(meta.DelegateTaskTool,
        goal="summarize this file",
        skill_id="document_processing",
        attachment_ids=[a.id],
        ctx=main,
    )
    task = db_session.get(AgentTask, result["task_id"])
    assert task.task_state["required_attachment_ids"] == [a.id]
    assert task.task_brief["initial_input"]["attachment_ids"] == [a.id]
    assert not task.task_brief["initial_input"]["full_read_attachment_ids"]


def test_query_zero_match_whitespace_and_eof(files):
    (a, _), main = files
    result = invoke_test_tool(tools.ReadAttachmentTool, a.id, query="zzzz_does_not_exist", ctx=main)
    assert result["chunks"] == [] and result["matched"] is False
    first = invoke_test_tool(tools.ReadAttachmentTool, a.id, query=" \n\t ", ctx=main)
    assert first["chunks"][0]["chunk_index"] == 0
    with pytest.raises(ValueError, match="invalid_chunk_index"):
        invoke_test_tool(tools.ReadAttachmentTool, a.id, chunk_index=first["total_chunks"], ctx=main)


def test_cache_hit_sha_and_versions_invalidate(files, monkeypatch):
    (a, _), main = files
    reads = []
    parses = []
    original_read, original_parse = (
        object_store.get_verified,
        cache.blocks.parse_document_blocks,
    )

    def read(*args):
        reads.append(1)
        return original_read(*args)

    def parse(*args):
        parses.append(1)
        return original_parse(*args)

    monkeypatch.setattr(object_store, "get_verified", read)
    monkeypatch.setattr(cache.blocks, "parse_document_blocks", parse)
    invoke_test_tool(tools.ReadAttachmentTool, a.id, ctx=main)
    invoke_test_tool(tools.ReadAttachmentTool, a.id, chunk_index=1, ctx=main)
    assert len(reads) == len(parses) == 1
    monkeypatch.setattr(cache.blocks, "PARSER_VERSION", "next-parser")
    invoke_test_tool(tools.ReadAttachmentTool, a.id, ctx=main)
    monkeypatch.setattr(cache.chunker, "CHUNKER_VERSION", "next-chunker")
    invoke_test_tool(tools.ReadAttachmentTool, a.id, ctx=main)
    assert len(reads) == len(parses) == 3
    data = b"new document payment terms"
    ref, sha = object_store.put_content_addressed("chat-attachments", data, {})
    a.object_key, a.sha256 = ref.key, sha
    invoke_test_tool(tools.ReadAttachmentTool, a.id, ctx=main)
    assert len(reads) == len(parses) == 4
    a.sha256 = "0" * 64
    with pytest.raises(ValueError, match="attachment_bytes_unavailable"):
        invoke_test_tool(tools.ReadAttachmentTool, a.id, ctx=main)


def test_cache_memory_eviction_oversized_and_singleflight():
    lru = cache.DocumentParseCache(max_bytes=1800, max_entry_bytes=1800, max_entries=2)
    calls = []

    def load():
        calls.append(1)
        return ()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda _: lru.get(("same",), load), range(50)))
    assert len(calls) == 1
    for i in range(20):
        lru.get((str(i),), load)
        assert lru.bytes_used <= lru.max_bytes
        assert len(lru._entries) <= 2
    lru.get(("same",), load)
    assert len(calls) == 22
    lru.get(("x" * 10000,), load)
    assert len(lru._entries) <= 2 and lru.bytes_used <= 1800
    lru.clear()
    assert lru.bytes_used == 0


@pytest.mark.parametrize("change", ["none", "forget", "revision"])
def test_vision_has_no_transaction_and_discards_changed_sources(
    files, db_session, monkeypatch, change
):
    from aiive.config import settings
    from aiive.core.llm_client import LLMClient
    from PIL import Image
    import io

    (a, _), main = files
    image = io.BytesIO()
    Image.new("RGB", (5, 5), "red").save(image, format="PNG")
    ref, sha = object_store.put_content_addressed(
        "chat-attachments", image.getvalue(), {}
    )
    a.object_key, a.sha256, a.mime, a.filename = ref.key, sha, "image/png", "red.png"
    aid, turn_id = a.id, a.turn_record_id
    monkeypatch.setattr(settings, "aiive_vision_model", "vision-test")

    def chat(self, messages, **kwargs):
        assert not db_session.in_transaction(), (
            "network must not hold a DB transaction/Forget transaction lock"
        )
        assert "base64," in str(messages)
        if change == "forget":
            execute_phase_a_shield(db_session, mode="everywhere", turn_ids=[turn_id])
            db_session.commit()
        elif change == "revision":
            monkeypatch.setattr(tools, "forget_revision", lambda db: 9999)
        return SimpleNamespace(content="red image", model="vision-test")

    monkeypatch.setattr(LLMClient, "chat", chat)
    if change == "none":
        result = invoke_test_tool(tools.ReadAttachmentTool, aid, ctx=main)
        assert result["analysis"] == "red image" and "base64" not in str(result)
    else:
        with pytest.raises(ValueError, match="attachment_source_changed"):
            invoke_test_tool(tools.ReadAttachmentTool, aid, ctx=main)


@pytest.mark.parametrize("finish_all", [False, True])
def test_structured_required_ids_drive_full_completion(files, db_session, finish_all):
    from aiive.task_runtime.runtime import PersistentTaskRuntime

    (a, b), main = files
    task, worker = task_for(
        db_session, main, [a.id, b.id], goal="完整分析所有已授权文档", full=True
    )
    for row in [a, b] if finish_all else [a]:
        total = invoke_test_tool(tools.ReadAttachmentTool, row.id, ctx=worker)["total_chunks"]
        for i in range(total):
            invoke_test_tool(tools.ReadAttachmentTool, row.id, chunk_index=i, ctx=worker)
    result = PersistentTaskRuntime(
        db_session,
        agent_executor=ScriptedWorkerAgent(worker_call('finish', {'report_status': "succeeded", 'summary': "完整分析"}), worker_call('finish', {'report_status': "partial", 'summary': "还有附件待处理。"})),
    ).run(task.id)
    assert result["status"] == ("succeeded" if finish_all else "partial")



def test_goal_only_delegation_discovers_visible_material_and_delivers(files, db_session, tmp_path, monkeypatch):
    from aiive.config import settings
    from aiive.control.tool_trust import ToolTrustPolicy
    from aiive.task_runtime import tools as meta
    from aiive.task_runtime.conversation import ConversationStore
    from aiive.task_runtime.runtime import PersistentTaskRuntime

    (earlier, current), main = files
    turn = db_session.get(TurnRecord, current.turn_record_id)
    turn.request_event_id = current.event_id
    main.turn_record_id = turn.id
    previous = db_session.get(Event, earlier.event_id)
    anchor = db_session.get(Event, current.event_id)
    previous.payload = {"content": "Keep the heading in English."}
    anchor.payload = {"content": "Use B and save a one-line result."}
    question = Event(thread_id=main.thread_id, trace_id="clarification", event_type="llm_response",
                     payload={"content": "Use A or B?"}, created_at=previous.created_at + (anchor.created_at - previous.created_at) / 2)
    extra = Attachment(
        thread_id=main.thread_id, event_id=current.event_id, turn_record_id=turn.id,
        filename="unrelated.md", mime=current.mime, size=current.size, sha256=current.sha256,
        object_key=current.object_key,
    )
    foreign = Thread()
    db_session.add_all([extra, foreign, question])
    db_session.flush()
    hidden = Event(thread_id=foreign.id, trace_id="other", event_type="user_message", payload={"content": "private"})
    db_session.add(hidden)
    db_session.commit()
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setattr(meta, "SessionLocal", lambda: db_session)
    monkeypatch.setattr(settings, "aiive_task_local_roots", [str(tmp_path)])
    ToolTrustPolicy.save(db_session, "full_trust", None)
    result = invoke_test_tool(meta.DelegateTaskTool, goal="Complete the file request", ctx=main)
    task = db_session.get(AgentTask, result["task_id"])
    assert task.task_state["source_message_id"] == anchor.id
    assert task.task_state["required_attachment_ids"] == []
    attachment_tools = {"list_thread_attachments", "read_attachment"}
    agent = ScriptedWorkerAgent(
        worker_call("load_skill", {"skill_id": "document_processing"}),
        worker_call("find_sources", {"query": "heading"}),
        worker_call("read_handoff_message", {"reference_id": earlier.event_id}),
        worker_call("read_handoff_message", {"reference_id": hidden.id}),
        [worker_call("describe_capability", {"capability_id": name}) for name in sorted(attachment_tools)],
        worker_call("read_attachment", {"attachment_id": current.id}),
        worker_call("write_file", {"path": str(tmp_path / "result.txt"), "content": "Result"}),
        worker_call("finish", {"summary": "Result saved"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    assert attachment_tools.isdisjoint(entry["function"]["name"] for entry in agent.tools[4])
    assert attachment_tools <= {entry["function"]["name"] for entry in agent.tools[5]}
    assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "Result"
    messages = ConversationStore(TaskRepository(db_session), task).load()
    handoff, instruction = messages[:2]
    assert handoff.content.index(previous.id) < handoff.content.index(question.id)
    assert anchor.id not in handoff.content and anchor.id in instruction.content
    assert "Use B and save a one-line result." in instruction.content
    assert sum(str(m.content).count("Use B and save a one-line result.") for m in agent.contexts[0]) == 1
    assert "Use A or B?" in handoff.content
    assert all(attachment.id in instruction.content for attachment in (earlier, current, extra))
    from aiive.db.models import AgentAction, AgentTaskEvent, ApprovalRequest

    assert db_session.query(ApprovalRequest).filter_by(task_id=task.id).count() == 0
    assert {row.capability_id for row in db_session.query(AgentAction).filter_by(task_id=task.id, status="succeeded")} == {
        "read_attachment", "write_file",
    }
    events = db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="worker_context").all()
    assert any(item.payload.get("content") == "Keep the heading in English." for item in events)
    assert not any("private" in str(item.payload) for item in events)


@pytest.mark.parametrize("standalone", [True, False])
def test_turn_handoff_keeps_current_material_and_only_preloads_needed_history(
    files, db_session, monkeypatch, standalone,
):
    import json

    from aiive.runtime.turn_tool_surface import build_turn_tool_registry
    from aiive.task_runtime import tools as meta
    from aiive.task_runtime.conversation import ConversationStore
    from aiive.task_runtime.handoff import find_sources
    from aiive.task_runtime.runtime import PersistentTaskRuntime
    from aiive.tools.langchain_adapter import build_langchain_tools

    (previous, current), main = files
    turn = db_session.get(TurnRecord, current.turn_record_id)
    turn.request_event_id = current.event_id
    main.turn_record_id = turn.id
    db_session.get(Event, previous.event_id).payload = {"content": "Exclude refunds. Keep the original currency."}
    request = "Summarize the attached note." if standalone else "Use the same rules for this one."
    db_session.get(Event, current.event_id).payload = {"content": request}
    db_session.commit()
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setattr(meta, "SessionLocal", lambda: db_session)

    delegate, = build_langchain_tools(build_turn_tool_registry(), main, ["delegate_task"])
    reply = json.loads(delegate.invoke({
        "goal": "Summarize the file", "standalone": standalone, "tool_access": "default",
    }))
    repo = TaskRepository(db_session)
    task, _ = repo.start_run(reply["task_id"], trigger="test")
    store = ConversationStore(repo, task)
    PersistentTaskRuntime(db_session)._bootstrap(task, store)
    text = "\n".join(str(message.content) for message in store.load())
    assert text.count(request) == 1 and current.id in text
    assert ("Exclude refunds." in text) == (not standalone)
    assert (previous.id in text) == (not standalone)
    match, = find_sources(db_session, task, kind="message", query="refunds", offset=0)["items"]
    assert match["id"] == previous.event_id


@pytest.mark.parametrize(("choice", "allowlist"), [
    ("default", None), ("none", []),
    ({"only": ["run_shell"]}, ["run_shell"]), ({"only": ["read_attachment"]}, ["read_attachment"]),
])
def test_chat_delegation_preloads_selected_reference_within_tool_scope(
    files, db_session, monkeypatch, choice, allowlist,
):
    import json

    from aiive.config import settings
    from aiive.control.capability_broker import CapabilityBroker
    from aiive.runtime.turn_tool_surface import build_turn_tool_registry
    from aiive.task_runtime import tools as meta
    from aiive.task_runtime.conversation import ConversationStore
    from aiive.task_runtime.runtime import PersistentTaskRuntime
    from aiive.task_runtime.tool_injection import bound_capabilities
    from aiive.tools.langchain_adapter import build_langchain_tools

    (previous, current), main = files
    turn = db_session.get(TurnRecord, current.turn_record_id)
    turn.request_event_id = current.event_id
    main.turn_record_id = turn.id
    db_session.get(Event, current.event_id).payload = {"content": "Use the earlier file."}
    db_session.commit()
    monkeypatch.setattr(settings, "aiive_worker_handoff_messages", 1)
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setattr(meta, "SessionLocal", lambda: db_session)
    delegate, = build_langchain_tools(build_turn_tool_registry(), main, ["delegate_task"])
    reply = json.loads(delegate.invoke({
        "goal": "Summarize the earlier file", "standalone": False, "tool_access": choice,
        "attachment_ids": [previous.id], "read_only": True,
    }))
    assert reply["execution_scope"]["tool_allowlist"] == allowlist
    repo = TaskRepository(db_session)
    task, _ = repo.start_run(reply["task_id"], trigger="test")
    store = ConversationStore(repo, task)
    PersistentTaskRuntime(db_session)._bootstrap(task, store)
    text = "\n".join(str(message.content) for message in store.load())
    assert previous.id in text and previous.filename in text and current.id not in text
    assert "Use the earlier file." in text and "payment clause" not in text
    assert task.task_state["required_attachment_ids"] == [previous.id]
    assert not task.task_brief["initial_input"]["full_read_attachment_ids"]
    execution = CapabilityBroker(db_session).registry_for(task)
    names = {tool.safety.capability_id for tool in bound_capabilities(execution, {}, task=task)}
    assert ("read_attachment" in names) == (allowlist is None or "read_attachment" in allowlist)


def test_standalone_delegation_keeps_current_message_and_attachment_and_can_recall_prior_turn(files, db_session):
    from aiive.task_runtime.conversation import ConversationStore
    from aiive.task_runtime.handoff import find_sources
    from aiive.task_runtime.runtime import PersistentTaskRuntime

    (previous, current), main = files
    turn = db_session.get(TurnRecord, current.turn_record_id)
    turn.request_event_id = current.event_id
    db_session.get(Event, previous.event_id).payload = {"content": "Unrelated earlier report"}
    db_session.get(Event, current.event_id).payload = {"content": "Review the attached note"}
    db_session.commit()
    repo = TaskRepository(db_session)
    task = repo.create_task(thread_id=main.thread_id, source_turn_record_id=turn.id, goal="Check note",
                            task_brief={"initial_input": {"standalone": True}}, enqueue=False)
    repo.start_run(task.id, trigger="test")
    store = ConversationStore(repo, task)
    PersistentTaskRuntime(db_session)._bootstrap(task, store)
    initial = str(store.load())
    assert "Review the attached note" in initial and current.id in initial
    assert "Unrelated earlier report" not in initial and previous.id not in initial
    match, = find_sources(db_session, task, kind="message", query="Unrelated", offset=0)["items"]
    assert match["id"] == previous.event_id


def test_delegation_keeps_user_request_after_compaction_and_filters_wakeups(files, db_session):
    from langchain_core.messages import HumanMessage, message_to_dict
    from aiive.task_runtime.context_engine import ContextEngine
    from aiive.task_runtime.conversation import ConversationStore
    from aiive.task_runtime.handoff import find_sources, visible_message
    from aiive.task_runtime.runtime import PersistentTaskRuntime
    from aiive.task_runtime.schemas import HandoffReference
    from aiive.tools.registry import ToolRegistry

    (previous, current), main = files
    turn = db_session.get(TurnRecord, current.turn_record_id)
    turn.request_event_id = current.event_id
    db_session.get(Event, current.event_id).payload = {"content": "Keep the original numbers.", "message_source": "user"}
    wake = db_session.get(Event, previous.event_id)
    wake.payload = {"content": "internal-wakeup", "message_source": "runtime_event"}
    db_session.commit()
    repo = TaskRepository(db_session)
    task = repo.create_task(thread_id=main.thread_id, source_turn_record_id=turn.id, goal="Write report", enqueue=False)
    task, run = repo.start_run(task.id, trigger="test")
    store = ConversationStore(repo, task)
    PersistentTaskRuntime(db_session)._bootstrap(task, store)
    assert "internal-wakeup" not in str(store.load())
    assert not find_sources(db_session, task, kind="message", query="internal-wakeup", offset=0)["items"]
    assert visible_message(db_session, task, HandoffReference(kind="message", id=wake.id)) is None
    past = store.note("temporary note")
    repo.append_event(task.id, "context_compacted", {
        "from_sequence": past.sequence, "through_sequence": past.sequence,
        "message": message_to_dict(HumanMessage("Summary omitted user wording")),
    }, visibility="internal", run_id=run.id)
    db_session.commit()
    db_session.expire_all()
    context = ContextEngine(db_session).build(task, execution=ToolRegistry(), available=ToolRegistry())
    assert sum(str(m.content).count("Keep the original numbers.") for m in context.prefix) == 1
    assert "temporary note" not in str(store.load(context.events))
