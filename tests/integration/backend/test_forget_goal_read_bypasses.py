"""Forget before Cascade must block questions, Inbox injection and trigger firing."""
import pytest

from aiive.db.models import AgentTaskEvent, Event, TurnEventInbox
from aiive.forget.durable_sources import persist_sources
from aiive.forget.phase_a_shield import execute_phase_a_shield
from aiive.runtime.turn_events import build_internal_context, claim_pending_events, enqueue_turn_event
from aiive.task_runtime.goal_questions import list_open_questions, load_question, resolve_question
from aiive.task_runtime.goal_service import GoalService
from aiive.task_runtime.read_repository import TaskReadRepository
from aiive.task_runtime.repository import TaskRepository
from tests.integration.backend.test_forget_v6261 import source, uid
from tests.unit.backend.test_goal_question_state_consistency import _ask, _assemble
from tests.unit.backend.test_turn_event_injection import _running_turn


def goal(db, *, event_type=None):
    thread, turn, original = source(db)
    task = TaskRepository(db).create_task(thread_id=thread.id, goal="independent goal",
        source_turn_record_id=turn.id, enqueue=False)
    step = {"id": "next", "title": "next", "kind": "autonomous"}
    if event_type:
        step["trigger"] = {"kind": "event_condition", "event_types": [event_type]}
    service = GoalService(db)
    service.attach_plan(task, {"summary": "goal", "steps": [step]})
    service.confirm(task.id)
    db.commit()
    return thread, task, original


def signal(db, thread_id, marker="PRIVATE_EVENT", event_type="runtime_signal"):
    event = Event(thread_id=thread_id, trace_id=uid(), event_type=event_type, payload={"text": marker})
    db.add(event)
    db.flush()
    return event


def forget(db, event):
    result = execute_phase_a_shield(db, mode="history_only", event_ids=[event.id], requested_by=uid())
    db.commit()
    return result["operation_id"]


@pytest.mark.parametrize("origin", ["task", "question", "plan"])
def test_forgotten_question_absent_from_list_direct_load_and_prompt(db_session, monkeypatch, origin):
    db = db_session
    thread, task, original = goal(db)
    question_id = _ask(db, task.id, "next", "PRIVATE_QUESTION")["question_id"]
    if origin != "task":
        original = signal(db, thread.id)
        if origin == "question":
            event = db.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="goal_question_asked").one()
            persist_sources(db, "agent_task_event", event.id, {"source_event_id": original.id})
        else:
            persist_sources(db, "goal_plan", task.id, {"source_event_id": original.id})
        db.commit()
    assert [q.question_id for q in list_open_questions(db, thread.id)] == [question_id]
    assert load_question(db, question_id).is_open
    assert "PRIVATE_QUESTION" in str(_assemble(db, monkeypatch, thread.id).messages)
    forget(db, original)
    if origin == "question":
        assert TaskReadRepository(db).get_task(task.id) is not None
    assert list_open_questions(db, thread.id) == []
    assert load_question(db, question_id) is None
    assembled = _assemble(db, monkeypatch, thread.id)
    assert assembled.agent_ctx["open_questions"] == []
    assert "PRIVATE_QUESTION" not in str(assembled.messages)


def test_hidden_resolution_answer_not_returned_by_direct_question_load(db_session):
    db = db_session
    thread, task, _ = goal(db)
    question_id = _ask(db, task.id, "next", "visible question")["question_id"]
    question = load_question(db, question_id)
    answer = signal(db, thread.id, "PRIVATE_ANSWER", "user_message")
    resolve_question(db, question=question, user_event_id=answer.id, answer="PRIVATE_ANSWER", intent="answer")
    db.commit()
    assert load_question(db, question_id).answer == "PRIVATE_ANSWER"
    forget(db, answer)
    loaded = load_question(db, question_id)
    assert loaded is not None and loaded.answer == ""
    assert "PRIVATE_ANSWER" not in str(list_open_questions(db, thread.id))


@pytest.mark.parametrize("reference", ["trigger", "nested_source"])
def test_inbox_claim_render_and_cascade_follow_independent_event_source(db_session, reference):
    from aiive.forget.content_scope import load_scope
    from aiive.forget.content_scrub import scrub_raw_history
    db = db_session
    thread, task, _ = goal(db)
    turn = _running_turn(db, thread)
    hidden = signal(db, thread.id)
    visible = signal(db, thread.id, "VISIBLE_EVENT")

    def enqueue(event, marker, priority):
        payload = {"task_id": task.id, "reason": marker, "trigger_event_id": event.id,
            "event_type": event.event_type, "event_payload": dict(event.payload)}
        if reference == "nested_source":
            payload.pop("trigger_event_id")
            payload["event_payload"]["source_event_id"] = event.id
        return enqueue_turn_event(db, thread_id=thread.id, event_type="goal_trigger_fired", source="goal_trigger",
            dedupe_key=uid(), priority=priority, payload=payload)

    cached = enqueue(hidden, "PRIVATE_CACHED", 90)
    pending = enqueue(hidden, "PRIVATE_PENDING", 80)
    safe = enqueue(visible, "VISIBLE_INBOX", 50)
    db.commit()
    assert claim_pending_events(db, thread_id=thread.id, turn_record_id=turn.id, turn_id=turn.turn_id, limit=1) == [cached]
    assert "PRIVATE_CACHED" in build_internal_context(db, [cached])
    operation_id = forget(db, hidden)
    assert TaskReadRepository(db).get_task(task.id) is not None  # E1 remains visible.
    claimed = claim_pending_events(db, thread_id=thread.id, turn_record_id=turn.id, turn_id=turn.turn_id, limit=1)
    assert claimed == [safe]  # Hidden high-priority rows must not starve valid signals.
    text = build_internal_context(db, [cached, pending, safe])
    assert "PRIVATE_" not in text and "VISIBLE_INBOX" in text
    assert build_internal_context(db, [cached]) == ""
    scope = load_scope(db, operation_id, "history_only")
    assert {cached.id, pending.id} <= scope.turn_event_inbox_ids
    assert safe.id not in scope.turn_event_inbox_ids
    scrub_raw_history(db, scope)
    db.expire_all()
    assert db.get(TurnEventInbox, cached.id).payload == {}
    assert db.get(TurnEventInbox, pending.id).payload == {}
    assert db.get(TurnEventInbox, safe.id).payload["reason"] == "VISIBLE_INBOX"


def test_memory_only_scrubs_derived_inbox_but_retains_original_chat(db_session):
    from aiive.forget.content_scope import load_scope
    from aiive.forget.content_scrub import scrub_raw_history
    from tests.integration.backend.test_forget_v6261 import memory

    db = db_session
    thread, task, original = goal(db)
    _running_turn(db, thread)
    record = memory(db, original)
    inbox = enqueue_turn_event(db, thread_id=thread.id, event_type="goal_trigger_fired", source="goal_trigger",
        dedupe_key=uid(), payload={"task_id": task.id, "memory_id": record.id, "reason": "PRIVATE_MEMORY"})
    db.commit()
    assert "PRIVATE_MEMORY" in build_internal_context(db, [inbox])
    result = execute_phase_a_shield(db, mode="memory_only", memory_ids=[record.id], requested_by=uid())
    db.commit()
    assert build_internal_context(db, [inbox]) == ""
    scope = load_scope(db, result["operation_id"], "memory_only")
    assert inbox.id in scope.turn_event_inbox_ids
    scrub_raw_history(db, scope)
    db.expire_all()
    assert db.get(TurnEventInbox, inbox.id).payload == {}
    assert db.get(Event, original.id).payload
