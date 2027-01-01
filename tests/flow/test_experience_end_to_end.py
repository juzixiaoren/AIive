"""Experience through the real finalize, Outbox, context and review entry points."""
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from aiive.api.routes_experience import router
from aiive.core.action_planner import MemorySignalDecision
from aiive.db.base import get_db
from aiive.db.models import Base, Event, ExperienceEpisode, OutboxJob, Thread, TurnRecord
from aiive.experience.capture import JOB_CAPTURE, build_episode, discovery_classification, visible_signals
from aiive.experience.effects import ExperienceEffectEvaluator
from aiive.experience.families import stable_id
from aiive.experience.feedback import analyze_follow_ups, classify_follow_up, record_feedback
from aiive.experience.reflector import Reflector
from aiive.runtime.agent_graph import AgentGraphResult, TurnCancelled
from aiive.runtime.context_assembler import ContextAssembler
from aiive.runtime.token_models import ModelProfile
from aiive.runtime.token_counter import LiteLLMTokenCounter
from aiive.runtime.turn_execution import TurnExecutionService
from aiive.runtime.working_state import WorkingStateService
from aiive.memory.extraction_policy import MessageSource
from aiive.skills.catalog import SkillService
from aiive.task_runtime.agent_executor import TaskAgentExecutor
from langchain_core.messages import AIMessage
from aiive.task_runtime.context_engine import ContextEngine
from aiive.task_runtime.repository import TaskRepository
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.tools.registry import ToolRegistry
from tests.support import ScriptedWorkerAgent, worker_call
from aiive.tool_discovery.service import DiscoveryService
from aiive.tools.registry import get_tool_registry
from aiive.worker.handler_registry import HandlerRegistry
from aiive.worker.outbox_heartbeat import ActiveClaimRegistry
from aiive.worker.outbox_handlers import register_all
from aiive.worker.outbox_worker import OutboxWorker


def _thread(db):
    thread = Thread(title="Experience test")
    db.add(thread)
    db.flush()
    return thread


def _turn(db, thread, seq, text, *, at=None):
    at = at or datetime.now(UTC)
    event = Event(thread_id=thread.id, trace_id="", turn_id=f"{thread.id}-{seq}", event_type="user_message",
                  turn_event_index=0, payload={"content": text}, created_at=at)
    db.add(event)
    db.flush()
    turn = TurnRecord(thread_id=thread.id, turn_id=event.turn_id, turn_sequence=seq,
                      status="running", execution_id="owned", request_event_id=event.id, created_at=at)
    db.add(turn)
    db.commit()
    return turn


def _finalize(turn):
    service = TurnExecutionService.__new__(TurnExecutionService)
    service._profile = ModelProfile.from_config("deepseek", "deepseek-chat")
    service._ws_service = WorkingStateService()
    service._message_source = MessageSource.USER
    service._finalize_turn(
        turn, "owned", AgentGraphResult(
            reply="This is the response", trace_id=turn.id,
            memory_signal=MemorySignalDecision(action="skip", confidence=1.0, reason="fixture"),
        ),
        SimpleNamespace(lease_lost=False),
    )


def _poll():
    registry = HandlerRegistry()
    register_all(registry)
    return OutboxWorker("test", registry, ActiveClaimRegistry()).poll(only_types=frozenset({JOB_CAPTURE}))


def _Finish(status="succeeded"):
    return ScriptedWorkerAgent(worker_call(
        "finish", {"summary": "Done", "report_status": status},
    ))


def _worker_context(db, task):
    engine = ContextEngine(db)
    decision = engine.build(task, execution=ToolRegistry(), available=ToolRegistry())
    return decision.request(decision.prefix), {"experience": decision.experience}


@pytest.fixture
def experience_db(tmp_path, monkeypatch):
    from aiive.runtime import turn_execution
    from aiive.worker import handlers_experience, outbox_worker
    from tests import support

    engine = create_engine(f"sqlite:///{tmp_path / 'experience.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(support, "_real_session_local", factory)
    # A lazy handler import would retain a temporary base.SessionLocal after teardown.
    for module in (turn_execution, handlers_experience, outbox_worker):
        monkeypatch.setattr(module, "SessionLocal", factory)
    with factory() as db:
        db.info["session_factory"] = factory
        yield db
    engine.dispose()


@pytest.fixture
def api(experience_db):
    factory = experience_db.info["session_factory"]

    def session():
        with factory() as db:
            yield db

    app = FastAPI()
    app.dependency_overrides[get_db] = session
    app.include_router(router)
    with TestClient(app) as client:
        yield client


def test_atomic_turn_and_task_capture_and_cancel(experience_db, api):
    db = experience_db
    thread = _thread(db)
    turn = _turn(db, thread, 1, "Summarize a PDF document")
    task = TaskRepository(db).create_task(
        thread_id=thread.id, source_turn_record_id=turn.id,
        goal="Summarize the PDF", enqueue=False,
    )
    db.commit()
    assert PersistentTaskRuntime(db, agent_executor=_Finish()).run(task.id)["status"] == "succeeded"
    assert _poll() == 1  # Task may finish before its parent Turn exists.
    child = db.query(ExperienceEpisode).filter_by(kind="task").one()
    assert child.parent_id == stable_id("turn", turn.id)
    assert child.outcome == "agent_reported_success"
    # One scripted decision. The task and its episode must each count it exactly once.
    assert task.usage["prompt_tokens"] == 10 and task.usage["completion_tokens"] == 5
    assert child.metrics["tokens"] == 15
    assert api.get("/api/experience").json()["episodes"][0]["title"] == task.title
    detail = api.get(f"/api/experience/episodes/{child.id}").json()
    assert detail["result_preview"] == task.report["summary"]

    _finalize(turn)
    assert _poll() == 1
    parent = db.get(ExperienceEpisode, child.parent_id)
    assert parent is not None and parent.outcome == "unknown"
    assert parent.refs["context_snapshot_id"]
    retry = db.query(OutboxJob).filter_by(job_type=JOB_CAPTURE).all()
    for job in retry:
        assert build_episode(db, job.payload)
    assert db.query(ExperienceEpisode).count() == 2

    cancelled = _turn(db, thread, 2, "Cancelled message")
    cancelled.cancel_requested_at = datetime.now(UTC)
    db.commit()
    with pytest.raises(TurnCancelled):
        _finalize(cancelled)
    assert db.query(OutboxJob).filter_by(job_type=JOB_CAPTURE).count() == 2
    assert build_episode(db, {"turn_record_id": cancelled.id}) is None


def test_follow_up_targets_immediate_visible_episode(experience_db, api):
    db = experience_db
    thread = _thread(db)
    first = _turn(db, thread, 1, "请总结 PDF 文档")
    _finalize(first)
    second = _turn(db, thread, 2, "不对，我要总结附录")
    _finalize(second)
    third = _turn(db, thread, 3, "另一个问题：如何整理知识库？")
    _finalize(third)
    assert _poll() == 3
    now = datetime.now(UTC)
    assert analyze_follow_ups(db, now) == 2
    db.commit()
    assert analyze_follow_ups(db, now) == 0
    episodes = {row["source_id"]: row for row in api.get("/api/experience").json()["episodes"]}
    assert episodes[first.id]["outcome"] == "corrected"
    assert episodes[second.id]["outcome"] == "unknown"
    assert episodes[third.id]["outcome"] == "unknown"
    detail = api.get(f"/api/experience/episodes/{episodes[second.id]['id']}").json()
    assert any(signal["kind"] == "new_request" for signal in detail["signals"])
    assert classify_follow_up("请重新生成摘要", "请总结") == "rework"
    assert classify_follow_up("继续展开", "请总结") == "continuation"


def test_follow_up_scan_advances_past_ineligible_page(experience_db, monkeypatch):
    from aiive.experience import feedback

    monkeypatch.setattr(feedback, "_BATCH_SIZE", 1)
    db = experience_db
    now = datetime.now(UTC)
    for _ in range(5):
        thread = _thread(db)
        old = _turn(db, thread, 1, "Summarize the PDF", at=now - timedelta(days=5))
        _finalize(old)
        old.updated_at = now - timedelta(days=5)
        db.commit()
        _turn(db, thread, 2, "不对", at=now - timedelta(days=2))

    thread = _thread(db)
    eligible = _turn(db, thread, 1, "Summarize the PDF")
    _finalize(eligible)
    db.refresh(eligible)
    at = eligible.updated_at.replace(tzinfo=UTC) + timedelta(seconds=1)
    _turn(db, thread, 2, "不对，我要总结附录", at=at)
    assert _poll() == 6

    assert analyze_follow_ups(db, at) == 1
    db.commit()
    signals = visible_signals(db, stable_id("turn", eligible.id))
    assert [row.kind for row in signals if row.details.get("method") == "follow_up"] == ["corrected"]
    assert analyze_follow_ups(db, at) == 0


def test_episode_history_cursor_and_feedback_preview(experience_db, api):
    db = experience_db
    stamp = datetime.now(UTC)
    thread = _thread(db)
    titles = {}
    for i in range(3):
        title = f"Summarize document {i}"
        turn = _turn(db, thread, i + 1, title)
        _finalize(turn)
        titles[stable_id("turn", turn.id)] = title
    assert _poll() == 3
    db.query(ExperienceEpisode).update({ExperienceEpisode.completed_at: stamp})
    # Old projections whose sources disappeared must not exhaust the visible page.
    for i in range(18):
        db.add(ExperienceEpisode(id=stable_id("missing", str(i)), kind="turn", source_id=str(i),
                                 thread_id=thread.id, task_type="chat", family="general", outcome="unknown",
                                 completed_at=stamp + timedelta(minutes=1)))
    db.commit()
    ids = sorted(titles)
    home = api.get("/api/experience", params={"limit": 1}).json()
    assert [row["id"] for row in home["episodes"]] == ids[:1]
    assert home["episodes"][0]["title"] == titles[ids[0]]
    assert "result_preview" not in home["episodes"][0]

    # A deleted page anchor must not invalidate the next request.
    db.delete(db.get(ExperienceEpisode, ids[0]))
    db.commit()
    older = api.get("/api/experience/episodes", params={"cursor": home["episodes_next_cursor"], "limit": 2}).json()
    assert [row["id"] for row in older["items"]] == ids[1:]
    assert older["next_cursor"] is None
    assert api.get("/api/experience/episodes", params={"cursor": "bad"}).status_code == 422

    path = f"/api/experience/episodes/{ids[1]}"
    assert api.get(path).json()["result_preview"] == "This is the response"
    episode = db.get(ExperienceEpisode, ids[1])
    reply = db.get(Event, episode.refs["assistant_event_id"])
    reply.payload = {**reply.payload, "content": "答" * 2001}
    db.commit()
    feedback = api.post(f"{path}/feedback", json={"kind": "rework"}).json()
    assert feedback["outcome"] == "rework"
    assert feedback["result_truncated"] and feedback["result_preview"] == "答" * 2000


class _Curator:
    def __init__(self):
        self.calls = 0

    def chat(self, messages, **kwargs):
        self.calls += 1
        prompt = json.loads(messages[-1]["content"])
        traces = prompt["cohorts"]["document"]
        assert {row["outcome"] for row in traces} >= {"explicit_positive", "corrected"}
        current = next((row for row in prompt["insights"] if row["kind"] == "skill"), None)
        evidence = [{"episode_id": row["episode_id"], "source_id": row["source_ids"][0]} for row in traces]
        op = {
            "op": "EDIT" if current else "ADD",
            "insight_id": current["id"] if current else None,
            "family": "document", "kind": "skill", "title": "Check PDF coverage",
            "conditions": "Use when asked to summarize a PDF document",
            "match_terms": ["summarize", "pdf"], "steps": ["Extract headings", "Compare section coverage"],
            "required_capabilities": [], "expected_result": "Summary with all requested sections",
            "verification": "Confirm each requested section has a matching paragraph",
            "recovery": "Ask which sections to include when ambiguous",
            "root_cause": "Unclear section coverage", "evidence": evidence,
        }
        if current:
            op["steps"].append("Check the appendix")
        forged = {**op, "evidence": [*evidence, {"episode_id": "fake", "source_id": "unknown"}]}
        return SimpleNamespace(content=json.dumps({"operations": [forged, op]}))


def test_reflector_selects_independent_positive_examples(experience_db):
    db = experience_db
    independent = _turn(db, _thread(db), 1, "Summarize a PDF document")
    _finalize(independent)
    independent_id = stable_id("turn", independent.id)
    thread = _thread(db)
    parent = _turn(db, thread, 1, "Summarize a separate PDF document")
    _finalize(parent)
    for _ in range(5):
        task = TaskRepository(db).create_task(
            thread_id=thread.id, source_turn_record_id=parent.id,
            goal="Summarize a PDF document", enqueue=False,
        )
        db.commit()
        assert PersistentTaskRuntime(db, agent_executor=_Finish()).run(task.id)["status"] == "succeeded"
    assert _poll() == 7
    for episode in db.query(ExperienceEpisode).filter(
        (ExperienceEpisode.id == independent_id) | (ExperienceEpisode.parent_id == stable_id("turn", parent.id)),
    ):
        record_feedback(db, episode, "explicit_positive")
    db.commit()

    class InspectBatch:
        def chat(self, messages, **kwargs):
            group = json.loads(messages[-1]["content"])["cohorts"]["document"]
            positives = [row["independent_key"] for row in group if row["outcome"] == "explicit_positive"]
            assert len(positives) == 2
            assert set(positives) == {independent_id, stable_id("turn", parent.id)}
            return SimpleNamespace(content='{"operations": []}')

    assert Reflector(InspectBatch(), session_factory=db.info["session_factory"]).run()["llm_called"]


def test_partial_delivery_reuses_only_receipted_steps(experience_db):
    from aiive.experience.episodes import recall
    from aiive.retrieval.retrieval_index import RetrievalIndexManager

    db = experience_db
    RetrievalIndexManager().create_generation(db, 1, status="active")
    repo = TaskRepository(db)
    task = repo.create_task(thread_id=_thread(db).id, goal="Check heliotrope inventory", enqueue=False)
    _, run = repo.start_run(task.id, trigger="test")
    repo.append_event(task.id, "verification_submitted", {
        "status": "partial", "verified_steps": ["test"], "claims": [],
    }, run_id=run.id, visibility="internal")
    task.status = "partial"
    task.completed_at = datetime.now(UTC)
    task.report = {"summary": "Unverified report"}
    db.flush()
    episode = build_episode(db, {"task_id": task.id})
    db.commit()
    item, = recall(db, task.goal, "general")
    assert json.loads(item["text"]) == {"episode_id": episode.id, "outcome": "partial", "verified_steps": ["test"]}
    assert episode.trajectory["result"] == "Unverified report"
    assert recall(db, task.goal, "general", exclude_task=task.id) == []


def test_recall_selects_one_source_and_respects_revised_feedback(experience_db):
    from aiive.experience.episodes import recall
    from aiive.retrieval.retrieval_index import RetrievalIndexManager

    db = experience_db
    RetrievalIndexManager().create_generation(db, 1, status="active")
    parent = _turn(db, _thread(db), 1, "Inspect heliotrope inventory")
    _finalize(parent)
    _poll()
    turn = db.get(ExperienceEpisode, stable_id("turn", parent.id))
    repo = TaskRepository(db)
    episodes = []
    for status in ("cancelled", "failed", "partial", "succeeded"):
        task = repo.create_task(thread_id=parent.thread_id, source_turn_record_id=parent.id,
                                goal="Inspect heliotrope inventory", enqueue=False)
        task.status = status
        task.completed_at = datetime.now(UTC)
        task.report = {"summary": "Unverified report"}
        db.flush()
        episodes.append(build_episode(db, {"task_id": task.id}))
    db.commit()
    query = "Inspect heliotrope inventory"
    assert recall(db, query, "general") == []
    assert not Reflector(None, session_factory=db.info["session_factory"]).run()["llm_called"]
    record_feedback(db, turn, "explicit_positive")
    record_feedback(db, episodes[-1], "explicit_positive")
    db.commit()
    assert len(recall(db, query, "general")) == 1
    assert recall(db, query, "general", covered={turn.id}) == []
    assert recall(db, "Inspect unrelated deliveries", "general") == []
    record_feedback(db, turn, "explicit_negative")
    db.commit()
    assert [item["id"] for item in recall(db, query, "general")] == [episodes[-1].id]
    record_feedback(db, episodes[-1], "explicit_negative")
    db.commit()
    assert recall(db, query, "general") == []


def test_curate_review_inject_and_track_versions(experience_db, api):
    db = experience_db
    for positive in (True, True, False):
        turn = _turn(db, _thread(db), 1, "Summarize the PDF document")
        _finalize(turn)
        _poll()
        episode_id = stable_id("turn", turn.id)
        kind = "explicit_positive" if positive else "explicit_negative"
        assert api.post(f"/api/experience/episodes/{episode_id}/feedback", json={"kind": kind}).status_code == 200

    model = _Curator()
    reflector = Reflector(model, session_factory=db.info["session_factory"])
    first = reflector.run()
    assert model.calls == 1 and len(first["proposals"]) == 1
    assert api.post(
        f"/api/experience/episodes/{episode_id}/feedback", json={"kind": "explicit_negative"},
    ).status_code == 200
    assert not reflector.run()["llm_called"]
    insight_id = first["proposals"][0]
    prefix = f"/api/experience/insights/{insight_id}"
    detail = api.get(prefix).json()
    assert (detail["support_count"], detail["refute_count"]) == (2, 1)
    assert detail["effect"]["status"] == "insufficient_data"
    assert api.post(f"{prefix}/accept").json()["status"] == "active"
    assert api.post(f"{prefix}/accept").status_code == 409

    thread = _thread(db)
    profile = ModelProfile.from_config("deepseek", "deepseek-chat")
    context = ContextAssembler(LiteLLMTokenCounter(profile=profile)).assemble(db, "Summarize this PDF document", thread)
    assert any("Check PDF coverage" in message["content"] for message in context.messages)
    uses = context.snapshot.selection_trace["experience_uses"]
    assert uses == [{"id": detail["insight_id"], "version": 1, "kind": "skill"}]
    assert SkillService(db).get(detail["insight_id"]).version == "1"

    task = TaskRepository(db).create_task(
        thread_id=thread.id, goal="Summarize a PDF document", enqueue=False,
    )
    db.commit()
    messages, snapshot = _worker_context(db, task)
    assert snapshot["experience"][0]["version"] == 1
    assert "Check PDF coverage" not in messages[0].content
    assert json.loads(messages[-1].content)["current_state"]["experience"] == snapshot["experience"]
    assert snapshot["experience"][0]["title"] == "Check PDF coverage"
    db.commit()
    assert api.post(f"{prefix}/disable").json()["status"] == "disabled"
    assert not _worker_context(db, task)[1]["experience"]
    db.commit()
    assert api.post(f"{prefix}/enable").json()["status"] == "active"

    # Execute a real Worker decision with the selected version and capture its observed result.
    class FinishModel:
        def bind_tools(self, *args, **kwargs):
            return self

        def invoke(self, messages, **kwargs):
            assert json.loads(messages[-1].content)["current_state"]["experience"][0]["title"] == "Check PDF coverage"
            return AIMessage(content="", tool_calls=[
                {"name": "task_finish", "args": {"summary": "PDF summary complete"}, "id": "finish-call"},
            ])

    executor = TaskAgentExecutor(db, chat_model=FinishModel())
    assert PersistentTaskRuntime(db, agent_executor=executor).run(task.id)["status"] == "succeeded"
    assert _poll() == 1
    new_episode = db.get(ExperienceEpisode, stable_id("task", task.id))
    assert new_episode.uses == uses
    record_feedback(db, new_episode, "explicit_positive")
    db.commit()
    assert api.get(prefix).json()["usage"] == {"samples": 1, "helpful": 1, "harmful": 0}
    revised = reflector.run()
    assert len(revised["proposals"]) == 1
    second = api.post(f"/api/experience/insights/{revised['proposals'][0]}/accept").json()
    assert second["version"] == 2
    assert api.get(prefix).json()["status"] == "superseded"
    assert db.get(ExperienceEpisode, new_episode.id).uses[0]["version"] == 1


def test_delegated_skill_wins_over_automatic_matches(experience_db, monkeypatch):
    from aiive.context.run_context import RunContext
    from aiive.db.models import AgentTask, ExperienceInsight
    from aiive.task_runtime.tools import DelegateTaskTool
    from tests.tool_helpers import invoke_test_tool

    db = experience_db
    monkeypatch.setattr("aiive.task_runtime.tools.SessionLocal", db.info["session_factory"])
    evidence = []
    for _ in range(2):
        turn = _turn(db, _thread(db), 1, "Summarize PDF tables and appendices")
        _finalize(turn)
        _poll()
        episode = db.get(ExperienceEpisode, stable_id("turn", turn.id))
        feedback = record_feedback(db, episode, "explicit_positive")
        evidence.append({"episode_id": episode.id, "source_id": feedback.source_id, "signal_id": feedback.id,
                         "trace_source_id": turn.id, "role": "support", "outcome": "explicit_positive",
                         "independent_key": episode.id})
    for identity, terms in [("appendix", ["appendices", "tables"]), ("outline", ["summarize", "pdf"]),
                            ("coverage", ["summarize", "document"])]:
        db.add(ExperienceInsight(
            id=identity, insight_id=identity, version=1, status="active", kind="skill", operation="ADD",
            family="document", title=identity, support_count=2, evidence=evidence,
            body={"conditions": identity, "match_terms": terms, "required_capabilities": [],
                  "steps": [identity], "expected_result": identity, "verification": identity, "recovery": identity},
        ))
    db.commit()
    # skill_id 属于内部接口：由服务端调用方传入，主 Agent 只能描述任务，Worker 自行发现 Skill。
    result = invoke_test_tool(DelegateTaskTool,
        goal="Summarize this PDF document", skill_id="appendix",
        ctx=RunContext(thread_id=turn.thread_id, trace_id=turn.id),
    )
    task = db.get(AgentTask, result["task_id"])
    messages, snapshot = _worker_context(db, task)
    assert snapshot["experience"][0]["id"] == "appendix"
    assert len(snapshot["experience"]) == 2
    assert json.loads(messages[-1].content)["current_state"]["experience"][0]["id"] == "appendix"

    assert "text" not in snapshot["experience"][0]
    assert sum(message.content.count("步骤：appendix") for message in messages) == 1

    def selected_ids():
        return [item["id"] for item in _worker_context(db, task)[1]["experience"]]

    selected = db.get(ExperienceInsight, "appendix")
    selected.body = {**selected.body, "required_capabilities": ["web_search"]}
    db.commit()
    assert "appendix" not in selected_ids()  # The task has no network authorization.
    assert all("步骤：appendix" not in message.content for message in _worker_context(db, task)[0])
    selected.body = {**selected.body, "required_capabilities": []}
    selected.status = "disabled"
    db.commit()
    assert "appendix" not in selected_ids()
    selected.status = "active"
    record_feedback(db, episode, "rework")
    db.commit()
    assert selected_ids() == []


def test_tool_hint_changes_discovery_and_respects_scope(experience_db, api):
    db = experience_db
    registry = get_tool_registry()
    capability = "get_runtime_identity"
    alias = "obscurelookup"
    for _ in range(2):
        thread = _thread(db)
        task = TaskRepository(db).create_task(thread_id=thread.id, goal="Discover runtime",
                                              enqueue=False)
        _, run = TaskRepository(db).start_run(task.id, trigger="test")
        repo = TaskRepository(db)
        repo.append_event(task.id, "tool_search", {
            "query": alias, "matched": [], "status": "disabled", "experience_classification": "search_no_results",
        }, run_id=run.id)
        repo.append_event(task.id, "tool_describe", {"capability_id": capability, "found": True, "in_scope": True}, run_id=run.id)
        # The model's actual recovery is required in addition to the Describe.
        from aiive.db.models import AgentAction

        action = AgentAction(task_id=task.id, run_id=run.id, sequence=1, capability_id=capability,
                             arguments_hash="hash", descriptor_hash="desc", idempotency_key=task.id, status="succeeded")
        db.add(action)
        db.flush()
        from aiive.task_runtime.read_repository import inherit_sources

        inherit_sources(db, "agent_action", action.id, [("agent_task", task.id)])
        PersistentTaskRuntime(db)._complete(task, run, status="succeeded", summary="Found")
    _poll()
    reflected = Reflector(None, session_factory=db.info["session_factory"]).run()
    assert not reflected["llm_called"] and len(reflected["proposals"]) == 1
    revision = reflected["proposals"][0]
    assert api.post(f"/api/experience/insights/{revision}/accept").status_code == 200

    from aiive.experience.retrieval import ExperienceInsightRetriever

    service = DiscoveryService()
    hints = ExperienceInsightRetriever(db).tool_hints("general", alias, registry)
    assert service.search(registry, alias)["tools"] == []
    result = service.search(registry, alias, experience_hints=hints)
    assert [item["capability_id"] for item in result["tools"]] == [capability]
    assert result["experience_uses"][0]["version"] == 1
    assert service.search(registry.scoped(set()), alias, experience_hints=hints)["tools"] == []
    assert discovery_classification(db, "tool_search", {"matched": [], "status": "embedding_unavailable"}) == "discovery_temporary_failure"
    assert discovery_classification(db, "tool_describe", {"found": True, "in_scope": False}) == "capability_out_of_scope"


def test_effects_use_correct_denominators(db_session):
    db = db_session
    thread = _thread(db)
    now = datetime.now(UTC)
    rows = []
    for index in range(5):
        row = ExperienceEpisode(
            id=str(index), kind="turn", source_id=str(index), thread_id=thread.id, task_type="chat",
            family="document", outcome="unknown", completed_at=now,
            uses=[{"id": "skill", "version": 1, "kind": "skill"}],
            metrics={"actions": 2, "tokens": None, "duration_ms": 50,
                     "tool_calls": 2, "tool_failures": 1, "searches": 0, "search_misses": 0},
        )
        rows.append(row)
        db.add(row)
    db.flush()
    record_feedback(db, rows[0], "rework")
    db.flush()
    result = ExperienceEffectEvaluator(db).summarize(rows)
    assert result["rates"]["rework"] == {"numerator": 1, "denominator": 5, "value": 0.2, "status": "observed"}
    assert result["rates"]["tool_failure"]["denominator"] == 10
    assert result["rates"]["skill_success"]["denominator"] == 1
    assert result["rates"]["task_failure"]["status"] == "insufficient_data"
    assert result["medians"]["tokens"]["samples"] == 0
    assert result["medians"]["actions"]["value"] == 2



def test_routed_preference_and_mcp_candidate(experience_db, api, monkeypatch):
    db = experience_db
    turn = _turn(db, _thread(db), 1, "以后回答请先给结论")
    _finalize(turn)
    assert _poll() == 1
    capability = "missing_powerpoint_transform"
    for _ in range(2):
        task = TaskRepository(db).create_task(thread_id=_thread(db).id, goal="Transform slides", enqueue=False)
        _, run = TaskRepository(db).start_run(task.id, trigger="test")
        TaskRepository(db).append_event(
            task.id, "tool_describe",
            {"capability_id": capability, "experience_classification": "capability_missing_from_catalog"},
            run_id=run.id,
        )
        PersistentTaskRuntime(db)._complete(task, run, status="failed", summary="Unavailable")
    assert _poll() == 2
    Reflector(None, session_factory=db.info["session_factory"]).run()
    candidates = {row["route"]: row for row in api.get("/api/experience").json()["candidates"]}
    preference = candidates["memory"]
    assert preference["preference"] == "以后回答请先给结论"
    response = api.post(f"/api/experience/candidates/{preference['candidate_id']}/accept", json={})
    assert response.status_code == 200, response.text
    assert response.json()["progress"]["status"] == "written"
    from aiive.db.models import AgentTask, MemoryRecord

    record = db.get(MemoryRecord, response.json()["progress"]["id"])
    assert record is not None and record.canonical_key == "user.preference.response_style"

    gap = candidates["capability"]
    assert gap["occurrences"] == 2 and len(gap["experience_refs"]) == 2
    response = api.post(f"/api/experience/candidates/{gap['candidate_id']}/accept", json={})
    assert response.status_code == 200, response.text
    assert response.json()["progress"]["status"] == "queued"
    assert db.get(AgentTask, response.json()["progress"]["id"]) is not None

    # The task remains visible when a source belonging only to its discovery event is forgotten.
    from aiive.forget.durable_sources import persist_sources
    from aiive.forget.phase_a_shield import execute_phase_a_shield

    source = Event(thread_id=turn.thread_id, trace_id="discovery-input", event_type="user_message",
                   payload={"content": "Earlier discovery input"})
    db.add(source)
    db.flush()
    ref = gap["experience_refs"][0]
    persist_sources(db, "agent_task_event", ref["source_id"], {"source_event_id": source.id})
    db.commit()
    execute_phase_a_shield(db, mode="history_only", event_ids=[source.id], requested_by="owner")
    db.commit()
    from aiive.task_runtime.read_repository import TaskReadRepository

    episode = db.get(ExperienceEpisode, ref["episode_id"])
    assert TaskReadRepository(db).get_task(episode.source_id) is not None
    episode_path = f"/api/experience/episodes/{episode.id}"
    assert api.get(episode_path).status_code == 404
    assert api.post(f"{episode_path}/feedback", json={"kind": "rework"}).status_code == 404
    overview = api.get("/api/experience").json()
    assert episode.id not in {row["id"] for row in overview["episodes"]}
    assert gap["candidate_id"] not in {row["candidate_id"] for row in overview["candidates"]}
    candidate_path = f"/api/experience/candidates/{gap['candidate_id']}"
    assert api.get(candidate_path).status_code == 404
    assert api.post(f"{candidate_path}/accept", json={}).status_code == 404
    assert api.post(f"{candidate_path}/reject", json={}).status_code == 404




def test_forget_scrubs_experience_text_and_evidence(experience_db, api):
    from aiive.db.models import ExperienceInsight
    from aiive.experience.forget import scrub_experience
    from aiive.forget.content_scope import ContentScope

    db = experience_db
    turns = []
    for positive in (True, True, False):
        turn = _turn(db, _thread(db), 1, "Summarize a PDF document")
        turns.append(turn)
        _finalize(turn)
        _poll()
        episode = db.get(ExperienceEpisode, stable_id("turn", turn.id))
        record_feedback(db, episode, "explicit_positive" if positive else "explicit_negative")
        db.commit()
    model = _Curator()
    revision = Reflector(model, session_factory=db.info["session_factory"]).run()["proposals"][0]
    target = turns[0]
    from aiive.forget.phase_a_shield import execute_phase_a_shield

    prefix = f"/api/experience/insights/{revision}"
    execute_phase_a_shield(db, mode="history_only", event_ids=[target.request_event_id], requested_by="owner")
    db.commit()
    assert api.get(prefix).status_code == 404
    for action in ("reject", "accept", "disable", "enable"):
        assert api.post(f"{prefix}/{action}").status_code == 404
    db.expire_all()
    assert db.get(ExperienceInsight, revision).status == "pending"
    scope = ContentScope("test-forget", "everywhere", "thread", datetime.now(UTC),
                         turn_tokens={target.id, target.turn_id}, event_ids={target.request_event_id})
    counts = scrub_experience(db, scope)
    db.commit()
    assert counts["experience_episodes"] == counts["experience_insights"] == 1
    assert api.get(f"/api/experience/episodes/{stable_id('turn', target.id)}").status_code == 404
    assert api.get(f"/api/experience/insights/{revision}").status_code == 404
    row = db.get(ExperienceInsight, revision)
    assert row.status == "redacted" and row.body == {} and row.evidence == []


def test_verified_recovery_is_recalled_by_both_agents_and_erased(experience_db, monkeypatch, tmp_path):
    from aiive.control.tool_trust import ToolTrustPolicy
    from tests.support import FakeLLMClient
    from aiive.db.models import AgentAction, AgentTaskEvent, ExperienceInsight, RetrievalIndexEntry, TaskEvidence
    from aiive.experience.episodes import recall
    from aiive.experience.forget import scrub_experience
    from aiive.forget.content_scope import load_scope
    from aiive.forget.phase_a_shield import execute_phase_a_shield
    from aiive.retrieval.retrieval_index import RetrievalIndexManager
    from aiive.runtime.agent_graph import AgentGraph
    from tests.unit.backend.test_agent_working_state import chat_model

    db = experience_db
    RetrievalIndexManager().create_generation(db, 1, status="active")
    ToolTrustPolicy.save(db, "full_trust", None)
    thread = _thread(db)
    source = _turn(db, thread, 1, "Establish the heliotrope runtime identity")
    repo = TaskRepository(db)
    origin = repo.create_task(
        thread_id=thread.id, goal="Establish the heliotrope runtime identity", source_turn_record_id=source.id,
        task_brief={"scope": {"allowed_roots": [str(tmp_path)]},
                    "workspace_requests": [{"root": str(tmp_path), "resource": "directory",
                                            "isolation": "shared", "access": "read_only"}],
                    "acceptance_criteria": ["Obtain the runtime identity receipt"],
                    "verification_contract": {"criteria": [{"id": "identity", "acceptance_index": 1,
                        "description": "Obtain the runtime identity receipt", "verification": "tool_result",
                        "capability_id": "get_runtime_identity"}]}}, enqueue=False)
    steps = iter([
        ("task_search_capabilities", {"capability_id": "read_nonexistent_heliotrope_identity"}),
        ("task_search_capabilities", {"capability_id": "read_file"}),
        ("read_file", {"path": "missing.txt"}),
        ("task_search_capabilities", {"capability_id": "get_runtime_identity"}),
        ("get_runtime_identity", {}),
        ("task_finish", {}),
    ])

    def verified(messages, tools=None, **_):
        if tools is None:
            return AIMessage(content="Runtime identity checked")
        name, arguments = next(steps)
        if name == "read_file":
            assert any(event.payload.get("experience_classification") == "capability_missing_from_catalog"
                       for event in db.query(AgentTaskEvent).filter_by(task_id=origin.id, event_type="tool_describe"))
        if name == "task_finish":
            assert any(action.status == "failed" for action in
                       db.query(AgentAction).filter_by(task_id=origin.id))
            action = db.query(AgentAction).filter_by(
                task_id=origin.id, capability_id="get_runtime_identity", status="succeeded",
            ).one()
            receipt = db.query(TaskEvidence).filter_by(task_id=origin.id, action_id=action.id).one()
            arguments = {"summary": "Runtime identity checked", "verification_claims": [
                {"criterion_id": "identity", "refs": [receipt.id]}]}
        return AIMessage(content="", tool_calls=[{"name": name, "args": arguments, "id": name}])

    runtime = PersistentTaskRuntime(db, agent_executor=TaskAgentExecutor(db, chat_model=chat_model(verified)))
    assert runtime.run(origin.id)["status"] == "succeeded"
    actions = db.query(AgentAction).filter_by(task_id=origin.id).order_by(AgentAction.sequence).all()
    assert [(a.capability_id, a.status) for a in actions] == [("read_file", "failed"), ("get_runtime_identity", "succeeded")]
    _poll()
    key = stable_id("task", origin.id)
    assert db.get(ExperienceEpisode, key).outcome == "verified_success"
    assert db.get(ExperienceEpisode, key).metrics["verified_steps"] == ["tool_result"]
    assert db.get(ExperienceEpisode, key).metrics["verified_tools"] == ["get_runtime_identity"]
    assert "verified_success" in {s.kind for s in visible_signals(db, key)}
    assert db.query(ExperienceInsight).count() == 0

    later = repo.create_task(thread_id=thread.id, goal="Check heliotrope identity", enqueue=False)

    def learned(messages, tools=None, **_):
        if tools is None:
            return AIMessage(content="Used the earlier receipt")
        item = next(item for item in _worker_context(db, later)[1]["experience"] if item["id"] == key)
        trace = json.loads(item["text"])
        assert trace["verified_tools"] == ["get_runtime_identity"]
        assert not any({"source", "receipt"} & set(a) for a in trace["attempts"])
        assert any(a["tool"] == "read_file" and a["result"] == "failed" for a in trace["attempts"])
        assert any(a["tool"] == "get_runtime_identity" and a["result"] == "succeeded" for a in trace["attempts"])
        if "get_runtime_identity" not in {tool["function"]["name"] for tool in tools}:
            return AIMessage(content="", tool_calls=[{"name": "task_search_capabilities",
                             "args": {"capability_id": "get_runtime_identity"}, "id": "reuse"}])
        return AIMessage(content="", tool_calls=[
            {"name": "get_runtime_identity", "args": {}, "id": "immediate"},
        ]) if not db.query(TaskEvidence).filter_by(task_id=later.id).count() else AIMessage(content="", tool_calls=[
            {"name": "task_finish", "args": {"summary": "Done using earlier method"}, "id": "finish"},
        ])

    assert PersistentTaskRuntime(db, agent_executor=TaskAgentExecutor(db, chat_model=chat_model(learned))).run(later.id)["status"] == "succeeded"
    assert db.query(AgentAction).filter_by(task_id=later.id).one().capability_id == "get_runtime_identity"

    def foreground(messages, **_):
        assert any(key in str(message.content) and "verified_success" in str(message.content) for message in messages)
        return AIMessage(content="The previous run obtained a verified identity receipt.")

    monkeypatch.setattr(AgentGraph, "_build_langchain_llm", lambda self: chat_model(foreground))
    foreground_thread = _thread(db)
    from aiive.db.models import ConversationState

    current = db.get(ConversationState, "default")
    if current is None:
        db.add(ConversationState(id="default", current_thread_id=foreground_thread.id))
    else:
        current.current_thread_id = foreground_thread.id
    db.commit()
    response = TurnExecutionService(FakeLLMClient()).execute_turn("Check heliotrope identity", thread_id=foreground_thread.id)
    assert "verified identity receipt" in str(response)

    shield = execute_phase_a_shield(db, mode="history_only", event_ids=[source.request_event_id], requested_by="owner")
    db.commit()
    assert key not in {item["id"] for item in recall(db, "heliotrope identity", "general")}
    scrub_experience(db, load_scope(db, shield["operation_id"], "history_only"))
    db.commit()
    assert db.get(ExperienceEpisode, key) is None
    entry = db.query(RetrievalIndexEntry).filter_by(source_type="experience_episode", source_id=key).one()
    assert entry.search_text == "" and not entry.is_searchable

@pytest.fixture
def foreground_tool_experience(experience_db, monkeypatch):
    from tests.support import FakeLLMClient
    from aiive.db.models import ConversationState
    from aiive.runtime import turn_tool_surface
    from aiive.runtime.agent_graph import AgentGraph
    from aiive.tools.base import BaseTool, ToolError
    from aiive.tools.registry import CapabilitySafetySchema, ToolDefinition

    class CatalogTool(BaseTool):
        def _run(self, query: str, strategy: str = ""):
            name = self.safety.capability_id
            if name == "primary_catalog":
                return ToolError("catalog_throttled",
                                 "Catalog shard throttled; api_key=do-not-copy-this-secret",
                                 details={"stdout": "private output"}, side_effect_started=strategy == "partial")
            if name == "cached_catalog" and strategy == "unavailable":
                return ToolError("cache_unavailable", "Cache unavailable")
            if name == "pending_catalog":
                return ToolError("execution_unknown", "Catalog operation may still be running",
                                 outcome_known=False, side_effect_started=True)
            return {"result_count": 3, "results": [{"query": query, "body": "private output"}]}

    build = turn_tool_surface.build_turn_tool_registry

    def registry(*args, **kwargs):
        result = build(*args, **kwargs)
        for name in ("primary_catalog", "cached_catalog", "pending_catalog"):
            result.register(CatalogTool(ToolDefinition(
                CapabilitySafetySchema(name, "local_builtin", "trusted", "low"),
                description="Query catalog.", parameters={"query": {"type": "str", "required": True},
                                                          "strategy": {"type": "str"}},
            )))
        return result

    monkeypatch.setattr(turn_tool_surface, "build_turn_tool_registry", registry)
    db = experience_db

    def execute(text, respond):
        thread = _thread(db)
        current = db.get(ConversationState, "default")
        if current is None:
            db.add(ConversationState(id="default", current_thread_id=thread.id))
        else:
            current.current_thread_id = thread.id
        db.commit()

        class Model:
            def bind_tools(self, tools):
                return self

            def invoke(self, messages):
                return respond(messages)

        monkeypatch.setattr(AgentGraph, "_build_langchain_llm", lambda self: Model())
        response = TurnExecutionService(FakeLLMClient()).execute_turn(text, thread_id=thread.id)
        assert response.get("reply") == "Catalog run complete.", response
        _poll()
        db.expire_all()
        turn = db.query(TurnRecord).filter_by(thread_id=thread.id).one()
        return db.get(ExperienceEpisode, stable_id("turn", turn.id))

    return execute


def _catalog_call(name, query, call_id, **kwargs):
    return {"name": name, "id": call_id, "args": {"query": query, **kwargs}}


def _catalog_recovery(query, *, retry=False, noise=False, partial=False, replacement_fails=False):
    from langchain_core.messages import ToolMessage

    def respond(messages):
        results = [m for m in messages if isinstance(m, ToolMessage)]
        if not results:
            return AIMessage(content="", tool_calls=[_catalog_call(
                "primary_catalog", query, "first", **({"strategy": "partial"} if partial else {}))])
        if len(results) == 1 and retry:
            assert "Catalog shard throttled" in results[-1].content
            return AIMessage(content="", tool_calls=[_catalog_call("primary_catalog", query, "retry", strategy="other")])
        if len(results) == (2 if retry else 1):
            assert "Catalog shard throttled" in results[-1].content
            return AIMessage(content="", tool_calls=[_catalog_call(
                "cached_catalog", query, "recovery", **({"strategy": "unavailable"} if replacement_fails else {}))])
        assert ("Cache unavailable" if replacement_fails else "result_count") in results[-1].content
        if noise and len(results) == (3 if retry else 2):
            return AIMessage(content="", tool_calls=[
                _catalog_call("cached_catalog", f"unrelated-{i}", f"noise-{i}") for i in range(12)])
        return AIMessage(content="Catalog run complete.")
    return respond


def test_parallel_receipts_and_unknown_are_not_recovery(experience_db, foreground_tool_experience):
    db = experience_db

    def parallel(messages):
        from langchain_core.messages import ToolMessage

        results = [m for m in messages if isinstance(m, ToolMessage)]
        if not results:
            return AIMessage(content="", tool_calls=[
                _catalog_call("primary_catalog", "iris", "bad"),
                _catalog_call("cached_catalog", "iris", "sibling"),
                _catalog_call("pending_catalog", "iris", "unknown"),
            ])
        assert len(results) == 3
        return AIMessage(content="Catalog run complete.")

    episode = foreground_tool_experience("Research catalog for iris inventory", parallel)
    assert episode.outcome == "unknown" and episode.metrics["tool_failures"] == 1
    attempts = episode.trajectory["attempts"]
    assert {a["batch_index"] for a in attempts} == {0}
    assert [a["batch_position"] for a in attempts] == [0, 1, 2]
    assert [a["result"] for a in attempts] == ["failed", "completed", "execution_unknown"]
    assert not any("failure_source" in a for a in attempts)
    assert {s.kind for s in visible_signals(db, episode.id)} == {"execution_efficiency", "tool_failure", "tool_unknown"}

    partial = foreground_tool_experience("Research catalog for reed inventory", _catalog_recovery("reed", partial=True))
    first, second = partial.trajectory["attempts"]
    assert first["result"] == "failed" and first["side_effect_started"] is True
    assert second["result"] == "completed" and "recovered_from" not in second
    assert "tool_recovery" not in {s.kind for s in visible_signals(db, partial.id)}
    receipt = db.get(Event, first["source"])
    assert receipt.payload["tool_observation"]["side_effect_started"] is True
    from aiive.experience.tool_trajectory import summarize_attempt

    compact = Event(id=receipt.id, event_type="tool_result", payload={**receipt.payload, "result": None})
    assert summarize_attempt(compact)["side_effect_started"] is True

    recovered = foreground_tool_experience("Research catalog for willow inventory", _catalog_recovery("willow"))
    assert "tool_recovery" in {s.kind for s in visible_signals(db, recovered.id)}
    class NoReflect:
        def chat(self, *_args, **_kwargs):
            pytest.fail("One recovery is insufficient for a reusable method")

    assert not Reflector(NoReflect(), session_factory=db.info["session_factory"]).run()["llm_called"]


def test_main_tool_recovery_teaches_both_agents_and_forget_cascades(experience_db, api, foreground_tool_experience):
    from aiive.db.forget_models import ContentProvenanceRef
    from aiive.db.models import ExperienceInsight, RetrievalIndexEntry, TaskEvidence
    from aiive.experience.forget import scrub_experience
    from aiive.forget.content_scope import load_scope
    from aiive.forget.phase_a_shield import execute_phase_a_shield
    from aiive.retrieval.retrieval_index import RetrievalIndexManager
    from tests.unit.backend.test_agent_working_state import chat_model
    from langchain_core.messages import ToolMessage

    db = experience_db
    index = RetrievalIndexManager()
    index.create_generation(db, 1, status="building")
    first = foreground_tool_experience("Research catalog inventory for heliotrope", _catalog_recovery(
        "heliotrope", retry=True, noise=True))
    second = foreground_tool_experience("Research catalog inventory for yarrow", _catalog_recovery("yarrow"))
    counterexample = foreground_tool_experience(
        "Research catalog inventory for juniper", _catalog_recovery("juniper", replacement_fails=True))
    unrelated_failure = foreground_tool_experience(
        "Research catalog inventory for cedar", lambda messages: AIMessage(content="Catalog run complete.")
        if any(isinstance(m, ToolMessage) for m in messages) else AIMessage(content="", tool_calls=[
            _catalog_call("primary_catalog", "cedar", "bad"),
            _catalog_call("cached_catalog", "unrelated sample", "unrelated", strategy="unavailable"),
        ]),
    )
    for episode in (first, second, counterexample, unrelated_failure):
        assert episode.outcome == "unknown"
    from aiive.experience.insights import tool_proof

    assert not any(tool_proof(db, unrelated_failure, signal) for signal in visible_signals(db, unrelated_failure.id))
    attempts = first.trajectory["attempts"]
    assert len(attempts) <= 10
    failure = next(a for a in attempts if a.get("error_type") == "catalog_throttled")
    recovered = next(a for a in attempts if a.get("recovered_from"))
    assert "Catalog shard throttled" in failure["error"]
    assert "do-not-copy-this-secret" not in json.dumps(attempts)
    assert "private output" not in json.dumps(attempts)
    assert "result_count=3" in recovered["summary"] and recovered["recovery_method"] == "alternative"
    assert "tool_retry" in {s.kind for s in visible_signals(db, first.id)}
    signal = next(s for s in visible_signals(db, first.id) if s.kind == "tool_recovery")
    dependencies = {ref.source_id for ref in db.query(ContentProvenanceRef).filter_by(
        owner_type="experience_signal", owner_id=signal.id)}
    assert len(dependencies) == 4 and set(signal.details["source_event_ids"]) == dependencies

    class Trainer:
        def chat(self, messages, **_):
            data = json.loads(messages[-1]["content"])
            rows = {r["episode_id"]: r for r in data["cohorts"]["web_research"]}
            assert unrelated_failure.id not in rows
            good = []
            for episode in (first, second, counterexample):
                row = rows[episode.id]
                assert row["outcome"] == "unknown"
                expected = "refute" if episode.id == counterexample.id else "support"
                proof = next(item for item in row["tool_evidence"] if item["role"] == expected)
                good.append({"episode_id": episode.id, "source_id": proof["source_id"], "basis": "tool"})
                assert any("Catalog shard throttled" in entry.get("error", "") for entry in row["trace"])
            original_failure = next(a["id"] for a in rows[counterexample.id]["trace"]
                                    if a.get("capability") == "primary_catalog")
            base = {"op": "ADD", "kind": "playbook", "family": "web_research",
                    "title": "Recover from catalog throttling", "conditions": "When catalog inventory is throttled",
                    "match_terms": ["catalog", "inventory"], "steps": ["Check the catalog error", "Query the cache"],
                    "required_capabilities": ["cached_catalog"], "expected_result": "Receive catalog rows",
                    "verification": "Check for a successful catalog receipt", "recovery": "Use the cache for the same query",
                    "root_cause": "The primary catalog shard is throttled", "evidence": good}
            forged = {**base, "evidence": [*good[:2], {**good[2], "source_id": "forged"}]}
            wrong_receipt = {**base, "evidence": [*good[:2], {**good[2], "source_id": original_failure}]}
            return SimpleNamespace(content=json.dumps({"operations": [
                forged, wrong_receipt, {**base, "evidence": good[:2]}, base, {**base, "kind": "skill", "evidence": good[:2]},
            ]}))

    ids = Reflector(Trainer(), session_factory=db.info["session_factory"]).run()["proposals"]
    assert len(ids) == 2
    rows = db.query(ExperienceInsight).filter(ExperienceInsight.id.in_(ids)).all()
    assert {r.kind for r in rows} == {"playbook", "skill"} and {r.status for r in rows} == {"pending"}
    assert all(r.support_count == 2 and all(rf.get("basis") == "tool" for rf in r.evidence) for r in rows)
    playbook = next(r for r in rows if r.kind == "playbook")
    assert playbook.refute_count == 1
    index.activate_generation(db, 1)
    db.commit()

    key = first.id
    query = "Research heliotrope catalog inventory and catalog_throttled"
    def probe_main(expected):
        def respond(messages):
            seen = any(key in str(message.content) and "Catalog shard throttled" in str(message.content)
                       and "alternative" in str(message.content) for message in messages)
            assert seen is expected
            results = [message for message in messages if isinstance(message, ToolMessage)]
            if expected and not results:
                return AIMessage(content="", tool_calls=[
                    {"name": "read_experience_episode", "args": {"episode_id": key}, "id": "details"}])
            if expected:
                assert recovered["source"] in str(results[-1].content)
                assert recovered["recovered_from"] in str(results[-1].content)
            return AIMessage(content="Catalog run complete.")
        foreground_tool_experience(query, respond)

    def probe_worker(expected):
        thread = _thread(db)
        task = TaskRepository(db).create_task(thread_id=thread.id, goal=query, enqueue=False)
        steps = iter(["read", "finish"] if expected else ["finish"])

        def respond(messages, tools=None, **kwargs):
            if tools is None:
                return AIMessage(content="Done")
            view = _worker_context(db, task)[1]
            seen = any(item["id"] == key and "Catalog shard throttled" in item["text"]
                       and "alternative" in item["text"] for item in view["experience"])
            assert seen is expected
            if next(steps) == "read":
                return AIMessage(content="", tool_calls=[
                    {"name": "read_experience_episode", "args": {"episode_id": key}, "id": "details"}])
            if expected:
                assert any(recovered["source"] in item.summary for item in
                           db.query(TaskEvidence).filter_by(task_id=task.id))
            return AIMessage(content="", tool_calls=[
                {"name": "task_finish", "args": {"summary": "Done"}, "id": "finish"}])
        assert PersistentTaskRuntime(db, agent_executor=TaskAgentExecutor(db, chat_model=chat_model(respond))).run(task.id)["status"] == "succeeded"

    from aiive.experience.episodes import recall

    lesson = json.loads(next(item["text"] for item in recall(db, query, "web_research") if item["id"] == key))
    assert "result" not in lesson
    assert len(lesson["attempts"]) == 2
    assert recovered["source"] not in json.dumps(lesson)
    probe_main(True)
    probe_worker(True)
    for identity in ids:
        assert api.post(f"/api/experience/insights/{identity}/accept").json()["status"] == "active"
    shield = execute_phase_a_shield(db, mode="history_only", event_ids=[recovered["source"]], requested_by="owner")
    db.commit()
    probe_main(False)
    probe_worker(False)
    for identity in ids:
        assert api.get(f"/api/experience/insights/{identity}").status_code == 404
    scrub_experience(db, load_scope(db, shield["operation_id"], "history_only"))
    db.commit()
    assert db.get(ExperienceEpisode, key) is None
    assert not visible_signals(db, key)
    assert {db.get(ExperienceInsight, identity).status for identity in ids} == {"redacted"}
    entry = db.query(RetrievalIndexEntry).filter_by(source_type="experience_episode", source_id=key).one()
    assert entry.search_text == "" and not entry.is_searchable



def test_harness_reports_are_unverified_source_linked_candidates(experience_db, foreground_tool_experience, api):
    from aiive.db.models import AgentTask, SelfDevRequest
    from aiive.forget.phase_a_shield import execute_phase_a_shield
    from aiive.task_runtime.read_repository import TaskReadRepository

    db = experience_db
    description = "The search receipt says complete but lacks the final page."
    report = worker_call("report_harness_issue", {"description": description, "evidence_refs": ["receipt-1"]})
    responses = iter([AIMessage(content="", tool_calls=[report]), AIMessage(content="Catalog run complete.")])
    turn = foreground_tool_experience("Inspect the catalog", lambda messages: next(responses))
    task = TaskRepository(db).create_task(thread_id=turn.thread_id, goal="Inspect the catalog", enqueue=False)
    agent = ScriptedWorkerAgent(report, worker_call("finish", {"summary": "Success with a workaround"}))
    assert PersistentTaskRuntime(db, agent_executor=agent).run(task.id)["status"] == "succeeded"
    assert _poll() == 1
    db.expire_all()
    worker = db.get(ExperienceEpisode, stable_id("task", task.id))
    assert worker.outcome == "agent_reported_success"
    for episode in (turn, worker):
        reports = [s for s in visible_signals(db, episode.id) if s.kind == "harness_issue"]
        assert len(reports) == 1 and description not in str(reports[0].details)

    reflector = Reflector(None, session_factory=db.info["session_factory"])
    candidates = api.get("/api/experience").json()["candidates"]
    assert not reflector.run()["proposals"]
    assert len(candidates) == 2 and all(row["problem"] == description for row in candidates)
    assert all(description not in str(row.plan) for row in db.query(SelfDevRequest))
    candidate = next(row for row in candidates if row["experience_refs"][0]["episode_id"] == turn.id)
    response = api.post(f"/api/experience/candidates/{candidate['candidate_id']}/accept", json={})
    assert response.status_code == 200, response.text
    follow_up = db.get(AgentTask, response.json()["progress"]["id"])
    issue = follow_up.task_brief["initial_input"]["improvement_evidence"]["unverified_report"]
    assert issue["description"] == description and issue["evidence_refs"] == ["receipt-1"]
    execute_phase_a_shield(db, mode="everywhere", turn_ids=[turn.source_id])
    db.commit()
    assert TaskReadRepository(db).get_task(follow_up.id) is None
    assert candidate["candidate_id"] not in {row["candidate_id"] for row in api.get("/api/experience").json()["candidates"]}


def test_cancelled_task_captures_neutral_outcome(experience_db):
    db = experience_db
    repo = TaskRepository(db)
    task = repo.create_task(thread_id=_thread(db).id, goal="Cancelled probe", enqueue=False)
    repo.cancel_task(task.id)
    repo.cancel_task(task.id)
    db.commit()
    assert _poll() == 1
    episode = db.get(ExperienceEpisode, stable_id("task", task.id))
    assert episode.outcome == "cancelled"
    assert episode.refs["completion_event_id"]
    assert not any(s.kind in {"verified_success", "failed"} for s in visible_signals(db, episode.id))
