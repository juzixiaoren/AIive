from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from aiive.context.run_context import RunContext
from aiive.core.scheduling_time import schedule_instant
from aiive.db.models import AgentAction, AgentTaskWatch, Event, Task, Thread
from aiive.task_runtime.evidence import EvidenceStore
from aiive.task_runtime.manual_reconciliation import resolve_unknown_action
from aiive.task_runtime.repository import TaskRepository, utcnow
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.task_runtime.watchers import WatcherService
from aiive.task_runtime.work_read_model import WorkReadModel
from aiive.tools.registry import get_tool_registry
from tests.support import ScriptedWorkerAgent, isolate_object_store, worker_call
from tests.tool_helpers import tool_method


def _task(db, **kwargs):
    thread = Thread(id=str(uuid4()), title="Review")
    db.add(thread)
    db.flush()
    return TaskRepository(db).create_task(thread_id=thread.id, goal="Review", enqueue=False, **kwargs)


def test_invalid_watch_is_rejected_or_retired_without_stalling(db_session):
    task = _task(db_session)
    service = WatcherService(db_session)
    with pytest.raises(ValueError):
        service.create_from_proposal(task, {"watch_type": "time", "config": {}})
    now = utcnow()
    legacy = AgentTaskWatch(task_id=task.id, watch_type="time", config={}, status="active",
                            next_check_at=now, cursor={})
    db_session.add(legacy)
    TaskRepository(db_session).transition_task(task, "blocked_user")
    assert service.poll_due(now=now) == 0
    assert legacy.status == "completed"
    assert legacy.cursor["error"] == "watch_invalid_at"
    assert task.status == "queued"
    valid = service.create_from_proposal(task, {
        "watch_type": "time", "config": {"at": (now + timedelta(hours=1)).isoformat()},
    })
    assert valid.next_check_at == now + timedelta(hours=1)


def test_domain_event_arriving_after_user_input_still_reaches_worker(db_session):
    from aiive.db.models import AgentTaskEvent
    from aiive.task_runtime.goal_events import GoalEvent, KNOWLEDGE_MAINTENANCE_COMPLETED
    from tests.support import ScriptedWorkerAgent, worker_call

    task = _task(db_session)
    proposal = worker_call('watch', {'watch': {"watch_type": "event",
                                                "config": {"event_type": KNOWLEDGE_MAINTENANCE_COMPLETED}}})
    worker = PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(proposal))
    assert worker.run(task.id)["status"] == "blocked_user"
    event = GoalEvent("knowledge-completed", KNOWLEDGE_MAINTENANCE_COMPLETED, "knowledge")
    TaskRepository(db_session).send_input(task.id, "Continue now")
    db_session.commit()

    assert WatcherService(db_session).deliver_event(event) == 1
    assert WatcherService(db_session).deliver_event(event) == 0
    trigger = db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="watch_triggered").one()
    assert trigger.payload["domain_event_id"] == event.event_id
    assert task.status == "queued"


def test_reverse_history_starts_next_to_the_current_page(db_session):
    task = _task(db_session)
    repo = TaskRepository(db_session)
    for _ in range(130):
        repo.append_event(task.id, "watch_triggered", {"snapshot": "not projected"})
        repo.append_event(task.id, "agent_decision", {}, visibility="internal")
    model = WorkReadModel(db_session)
    initial = model.work_view(task)
    older = model.timeline_history(task.id, initial["history_cursor"])
    latest = initial["timeline"]
    assert len(latest) == len(older["items"]) == 50
    assert older["items"][-1]["sequence"] + 2 == latest[0]["sequence"]
    assert older["items"][-1]["event_type"] == "watch_triggered"
    assert "not projected" not in older["items"][-1]["summary"]


def test_final_shell_session_stream_is_imported_once_across_pages(db_session, tmp_path, monkeypatch):
    from aiive.runtime import tool_output_store
    from aiive.task_runtime import evidence

    monkeypatch.setattr(tool_output_store, "tool_output_root", lambda: tmp_path)
    isolate_object_store(monkeypatch, tmp_path / "objects")
    path = tmp_path / "final.log"
    path.write_bytes(b"0123456789")
    task = _task(db_session)
    repo = TaskRepository(db_session)
    _, run = repo.start_run(task.id, trigger="test")
    session_id = str(uuid4())

    def capture(offset):
        action = repo.create_action(task=task, run=run, capability_id="shell_session",
                                    arguments={"session_id": session_id, "stdout_byte_offset": offset},
                                    descriptor_hash="test", risk_level="low", requires_approval=False)
        result = EvidenceStore._capture_shell_logs(db_session, task.id, action, {
            "session_id": session_id, "stdout_log": str(path), "stdout_next_byte_offset": offset,
        })
        return result["output_artifacts"]["stdout"]

    first = capture(3)
    monkeypatch.setattr(evidence, "import_content_addressed", lambda *a: pytest.fail("reimport"))
    second = capture(7)
    assert second["artifact_id"] == first["artifact_id"]
    assert first["next_offset"] == 3 and second["next_offset"] == 7


def test_shell_log_survives_temporary_file_and_respects_task_boundary(db_session, tmp_path, monkeypatch):
    from aiive.runtime import tool_output_store
    from aiive.tools.task_file_tools import ReadTaskArtifactTool

    monkeypatch.setattr(tool_output_store, "tool_output_root", lambda: tmp_path)
    isolate_object_store(monkeypatch, tmp_path / "objects")
    logfile = tmp_path / "stdout.log"
    logfile.write_text("完整输出" * 100, encoding="utf-8")
    task = _task(db_session)
    repo = TaskRepository(db_session)
    _, run = repo.start_run(task.id, trigger="test")
    action = repo.create_action(task=task, run=run, capability_id="run_shell", arguments={},
                                descriptor_hash="test", risk_level="low", requires_approval=False)
    EvidenceStore().capture_result(db_session, task_id=task.id, run_id=run.id, action=action,
                                   result={"ok": True, "result": {"stdout_log": str(logfile)}})
    artifact_id = action.result_summary["output_artifacts"]["stdout"]["artifact_id"]
    logfile.unlink()
    reader = tool_method(ReadTaskArtifactTool)
    ctx = RunContext(task.thread_id, task.id, task_id=task.id)
    first = reader(db_session, ctx, artifact_id, max_bytes=16)
    second = reader(db_session, ctx, artifact_id, offset=first["next_offset"], max_bytes=16)
    assert (first["content"] + second["content"]) == ("完整输出" * 3)[:10]
    last = reader(db_session, ctx, artifact_id, max_bytes=16, tail=True)
    assert last["content"] == ("完整输出" * 2)[-5:]
    assert last["offset"] == len(("完整输出" * 100).encode()) - 15
    assert last["next_offset"] is None
    other = _task(db_session)
    assert not reader(db_session, RunContext(other.thread_id, other.id, task_id=other.id), artifact_id)["ok"]


def test_user_reconciliation_resumes_once_and_records_evidence(db_session):
    task = _task(db_session)
    repo = TaskRepository(db_session)
    _, run = repo.start_run(task.id, trigger="test")
    action = repo.create_action(task=task, run=run, capability_id="run_shell", arguments={},
                                descriptor_hash="test", risk_level="low", requires_approval=False)
    for status in ("validated", "ready", "dispatched", "unknown"):
        repo.transition_action(action, status)
    repo.transition_task(task, "reconciling")
    with pytest.raises(ValueError, match="action_attempt_changed"):
        resolve_unknown_action(db_session, task.id, action.id, "completed", "Stale confirmation", "previous-attempt")
    assert resolve_unknown_action(db_session, task.id, action.id, "completed", "Observed intended result", action.id)["status"] == "succeeded"
    assert task.status == "queued"
    with pytest.raises(ValueError, match="action_no_longer_unknown"):
        resolve_unknown_action(db_session, task.id, action.id, "completed", "Duplicate confirmation", action.id)
    assert db_session.get(AgentAction, action.id).evidence_refs


def test_batch_dismiss_cancels_old_reminders_beyond_two_hundred_newer_events(db_session):
    from aiive.tools.builtin_reminders import DismissNotificationsTool, ScheduleReminderTool

    task = _task(db_session)
    ctx = RunContext(task.thread_id, task.id, user_timezone="Asia/Shanghai")
    reminder = tool_method(ScheduleReminderTool)(db_session, ctx, "a future reminder", delay_minutes=5)
    db_session.add_all([
        Event(event_type="notification_created", trace_id=str(uuid4()), thread_id=ctx.thread_id,
              payload={"status": "confirmed"})
        for _ in range(201)
    ])
    db_session.flush()
    result = tool_method(DismissNotificationsTool)(db_session, ctx)
    assert result["dismissed_count"] == 1
    assert db_session.get(Task, reminder["task_id"]).status == "cancelled"


def test_absolute_schedule_uses_user_zone_and_dst_is_explicit():
    assert schedule_instant("2026-11-19T09:00", "Asia/Shanghai") == datetime(2026, 11, 19, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="ambiguous_or_nonexistent"):
        schedule_instant("2026-11-01T01:30", "America/New_York")
    with pytest.raises(ValueError, match="requires_timezone"):
        schedule_instant("2026-11-19T09:00")


def test_task_mcp_installation_needs_approval():
    from aiive.control.scope import TaskScope
    from aiive.control.task_policy import TaskPolicyEngine

    scope = TaskScope.from_brief({"scope": {"capability_policy": "unified", "allow_network": True}})
    tool = get_tool_registry().get("install_mcp_sandbox")
    verdict = TaskPolicyEngine().decide(tool, scope, "install_mcp_sandbox", {"candidate_name": "catalog"})
    assert verdict.outcome == "approval"


def test_worker_rejects_a_request_that_cannot_fit_before_contacting_model(db_session, monkeypatch):
    from unittest.mock import Mock

    from aiive.config import settings
    from aiive.runtime.token_models import TokenCount
    from aiive.task_runtime.agent_executor import TaskAgentExecutor
    from aiive.task_runtime.errors import ContextCapacityError
    from aiive.tools.registry import ToolRegistry, get_tool_registry

    task = _task(db_session)
    definitions = [get_tool_registry().definition("get_runtime_identity")]
    monkeypatch.setattr(settings, "aiive_llm_context_window", 4096)
    monkeypatch.setattr(settings, "aiive_llm_max_output_tokens", 1024)
    model = Mock()
    executor = TaskAgentExecutor(db_session, chat_model=model)
    size = Mock(return_value=TokenCount(3500, 500))
    monkeypatch.setattr(executor.counter, "count_messages", size)
    with pytest.raises(ContextCapacityError, match="context_capacity_unrecoverable"):
        executor.decide(task, definitions, execution=ToolRegistry(), available=ToolRegistry())
    model.bind_tools.assert_not_called()
    assert size.call_args.args[2]


def test_pending_report_resumes_without_running_actions(db_session, monkeypatch):
    from unittest.mock import Mock

    from aiive.task_runtime.agent_executor import TaskAgentExecutor

    agent = TaskAgentExecutor(db_session)
    monkeypatch.setattr(agent, "decide", Mock(side_effect=AssertionError("execution must stay stopped")))
    task = _task(db_session)
    task.task_state = {**task.task_state, "pending_report": {"status": "succeeded", "summary": "already verified"}}
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["report"]["status"] == "succeeded"
    assert "pending_report" not in task.task_state
    assert task.usage["runs"] == 0
    assert task.report["summary"] == "already verified"


def test_uncommitted_finish_rolls_back_and_recovers(db_session, monkeypatch):
    from unittest.mock import Mock

    from aiive.task_runtime.repository import recover_stale_tasks

    task = _task(db_session)
    worker = PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(worker_call('finish', {'summary': "done"})))
    apply = worker._apply_decision

    def apply_in_savepoint(*args, **kwargs):
        db_session.begin_nested()
        return apply(*args, **kwargs)

    monkeypatch.setattr(worker, "_apply_decision", apply_in_savepoint)
    monkeypatch.setattr(worker, "_finish_report", Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        worker.run(task.id)
    # Roll back the interrupted decision within the fixture's outer transaction.
    db_session.get_nested_transaction().rollback()
    assert "pending_report" not in task.task_state and not task.report
    assert recover_stale_tasks(db_session, now=utcnow() + timedelta(minutes=4)) == 1
    restarted_agent = ScriptedWorkerAgent(worker_call("finish", {"summary": "recovered"}))
    assert PersistentTaskRuntime(db_session, agent_executor=restarted_agent).run(task.id)["status"] == "succeeded"


def test_document_pages_are_bound_to_source_version(tmp_path, monkeypatch):
    from aiive.config import settings
    from aiive.tools.builtin_knowledge import ReadDocumentTool

    monkeypatch.setattr(settings, "aiive_knowledge_roots", str(tmp_path))
    filename = tmp_path / "document.txt"
    filename.write_text("first-second-third", encoding="utf-8")
    read = tool_method(ReadDocumentTool)
    page = read(str(filename), max_chars=6)
    second = read(str(filename), max_chars=6, offset=page["next_offset"], version=page["version"])
    assert page["text"] + second["text"] == "first-second"
    filename.write_text("replaced source", encoding="utf-8")
    with pytest.raises(ValueError, match="document_version_changed"):
        read(str(filename), offset=page["next_offset"], version=page["version"])


def test_report_is_worker_delivery_without_second_model_call(db_session, monkeypatch):
    from unittest.mock import Mock

    from langchain_core.messages import AIMessage

    from aiive.runtime.token_models import TokenCount
    from aiive.task_runtime.agent_executor import TaskAgentExecutor

    task = _task(db_session)
    from aiive.config import settings
    from aiive.runtime.context_budget import ContextBudget

    monkeypatch.setattr(settings, "aiive_worker_max_output_tokens", 16384)
    reply_usage = {"input_tokens": 70, "output_tokens": 30, "total_tokens": 100}
    model = Mock()
    model.bind_tools.return_value.invoke.return_value = AIMessage(
        content="", tool_calls=[{"name": "task_finish", "id": "finish",
                                 "args": {"summary": "Fallback from decision"}}],
        usage_metadata=reply_usage,
    )
    executor = TaskAgentExecutor(db_session, chat_model=model)
    monkeypatch.setattr(executor.counter, "count_messages", lambda *_: TokenCount(100, 50))
    result = PersistentTaskRuntime(db_session, agent_executor=executor).run(task.id)
    assert result["status"] == "succeeded"
    assert task.usage["model_calls"] == 1
    assert task.usage["prompt_tokens"] >= 70 and task.usage["completion_tokens"] >= 30
    assert "cost_usd" not in task.usage
    assert result["report"]["summary"] == "Fallback from decision"
    model.invoke.assert_not_called()
    assert model.bind_tools.call_args.kwargs["max_tokens"] == 16384
    assert ContextBudget.worker().hard_input_limit == settings.aiive_llm_context_window - 16384
    assert ContextBudget.default().reserved_output_tokens == settings.aiive_llm_max_output_tokens


def test_provider_quota_pause_does_not_schedule_utc_budget_reset(db_session, monkeypatch):
    from aiive.core.llm_client import LLMClientError

    task = _task(db_session)
    agent = ScriptedWorkerAgent()

    def quota(*_, **__):
        raise LLMClientError("Quota exhausted", status_code=429, code="llm_quota_exhausted")

    monkeypatch.setattr(agent, "decide", quota)
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["reason"] == "llm_quota_exhausted" and result["wake_at"] is None
    assert "budget_pause" not in task.task_state
    assert WorkReadModel(db_session).work_view(task)["task"]["resume"] is not None


def test_provider_deadline_auto_resumes_after_a_previous_user_question(db_session, monkeypatch):
    from aiive.core.llm_client import LLMClientError

    task = _task(db_session)
    repo = TaskRepository(db_session)
    repo.append_event(task.id, "task_blocked_user", {"question": "Old question"})
    agent = ScriptedWorkerAgent()

    def limited(*_, **__):
        raise LLMClientError("Limited", code="llm_rate_limited", retry_after_seconds=60)

    monkeypatch.setattr(agent, "decide", limited)
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    wake = datetime.fromisoformat(result["wake_at"])
    view = WorkReadModel(db_session).work_view(task)
    assert view["task"]["bucket_reason"] == "waiting_model" and view["task"]["resume"] is None
    assert view["next_check_at"] is not None
    service = WatcherService(db_session)
    assert service.poll_due(now=wake - timedelta(seconds=1)) == 0
    assert service.poll_due(now=wake + timedelta(seconds=1)) == 1
    assert task.status == "queued"
    agent = ScriptedWorkerAgent(worker_call("finish", {"summary": "done"}))
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    assert "execution_pause" not in task.task_state
