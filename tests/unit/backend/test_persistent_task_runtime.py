"""P0-P8 Persistent Task Runtime 验收测试。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aiive.control.approval_service import TaskApprovalService
from aiive.control.capability_broker import CapabilityBroker
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.control.scope import (
    TaskScope,
    _normalize_remote_path,
    action_resource_keys,
    path_within,
)
from aiive.db.models import (
    AgentAction,
    AgentRun,
    AgentTask,
    AgentTaskEvent,
    ApprovalRequest,
    DesktopNode,
    Event,
    OutboxJob,
    TaskResourceLock,
    TaskEvidence,
    Thread,
)
from aiive.desktop.reconciliation import _hash_result, desktop_reconciliation_service
from aiive.desktop.connection_manager import DesktopDispatchError, desktop_connection_manager
from aiive.selfdev.trusted_core import invalid_path_reason, validate_operations
from aiive.task_runtime.agent_executor import AgentDecision
from aiive.task_runtime.context_assembler import TaskContextAssembler
from aiive.task_runtime.evidence import EvidenceStore
from aiive.task_runtime.repository import (
    TaskRepository,
    reconcile_queued_tasks,
    recover_stale_tasks,
    utcnow,
)
from aiive.task_runtime.resource_locks import ResourceBusyError, ResourceLockService
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.task_runtime.schemas import ActionProposal, ActionStatus, TaskBudget, TaskStatus
from aiive.task_runtime.tools import build_main_agent_registry
from aiive.task_runtime.watchers import WatcherService
from aiive.task_runtime.worktree import WorktreeIsolation


class SequenceAgent:
    def __init__(self, *proposals: ActionProposal):
        self.proposals = list(proposals)

    def decide(self, task, capabilities):
        proposal = self.proposals.pop(0)
        return AgentDecision(
            proposal=proposal,
            model="fake-task-model",
            token_usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            input_snapshot={"task_id": task.id, "capabilities": capabilities},
            prompt_refs=["task_runtime.worker_system@test"],
        )


def _thread(db_session) -> Thread:
    thread = Thread(id=str(uuid.uuid4()), title="persistent task test")
    db_session.add(thread)
    db_session.flush()
    return thread


def _task(db_session, thread: Thread, **kwargs):
    return TaskRepository(db_session).create_task(
        thread_id=thread.id,
        goal=kwargs.pop("goal", "完成测试任务"),
        title=kwargs.pop("title", "测试任务"),
        task_brief=kwargs.pop("task_brief", {"scope": {"allowed_capabilities": ["get_runtime_identity"]}}),
        enqueue=kwargs.pop("enqueue", False),
        **kwargs,
    )


def test_main_agent_has_task_reminder_memory_and_privacy_entrypoints() -> None:
    registry = build_main_agent_registry()
    assert {item["capability_id"] for item in registry.list_all()} == {
        "list_skills", "search_worker_capabilities", "delegate_task", "get_task_status", "cancel_task", "send_task_input",
        "list_thread_attachments", "read_attachment",
        "get_runtime_identity", "schedule_reminder", "list_reminders", "cancel_reminder",
        "confirm_reminder", "snooze_reminder", "memory_search", "memory_timeline", "remember_or_update",
        "history_search", "read_experience_episode", "get_tool_operation_status", "forget", "forget_status",
        "web_search", "fetch_web_page",
    }
    assert registry.get("desktop_fs_read_text") is None
    assert registry.get("read_text_file") is None
    assert registry.get("safe_delete") is None
    assert registry.get("promote_slot") is None


def test_main_tool_returns_status_report_and_pending_approval_to_model(db_session) -> None:
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from langchain_core.runnables import RunnableLambda

    from aiive.context.run_context import RunContext
    from aiive.core.llm_client import FakeLLMClient
    from aiive.runtime.agent_graph import AgentGraph
    from aiive.runtime.context_assembler import ContextAssembler
    from aiive.runtime.token_models import TokenCount
    from aiive.runtime.tool_normalizer import ToolResultNormalizer
    from aiive.runtime.turn_tool_surface import build_turn_tool_registry
    from aiive.tools.langchain_adapter import build_langchain_tools

    thread = _thread(db_session)
    task = _task(db_session, thread, title="长" * 255)
    repo = TaskRepository(db_session)
    _, run = repo.start_run(task.id, trigger="test")
    action = AgentAction(
        task_id=task.id, run_id=run.id, sequence=1, capability_id="read_text_file",
        arguments_hash="a" * 64, descriptor_hash="d" * 64, idempotency_key="test-status-approval",
    )
    db_session.add(action)
    db_session.flush()
    expires_at = datetime(2026, 11, 19, tzinfo=timezone.utc)
    approval = ApprovalRequest(
        thread_id=thread.id, task_id=task.id, action_id=action.id,
        tool_name=action.capability_id, tool_args={}, tool_args_hash=action.arguments_hash,
        descriptor_hash=action.descriptor_hash, expires_at=expires_at,
    )
    db_session.add(approval)
    task.status = "blocked_approval"
    task.report = {"status": "partial", "summary": "保留原始任务报告。" * 120}
    task.usage = {"actions": 1}
    db_session.flush()

    class HighTokenCount:
        def count_messages(self, *_args):
            return TokenCount(estimated_tokens=3000, safety_margin_tokens=0)

    def assistant(messages):
        if any(isinstance(message, ToolMessage) for message in messages):
            return AIMessage(content="查询完成")
        return AIMessage(content="", tool_calls=[
            {"id": "get-status", "name": "get_task_status", "args": {"task_id": task.id}},
        ])

    registry = build_turn_tool_registry()
    tools = build_langchain_tools(registry, RunContext(thread_id=thread.id, trace_id="trace-status"))
    normalizer = ToolResultNormalizer(HighTokenCount(), "test")
    graph = AgentGraph(FakeLLMClient(), db_session)
    compiled, _, _ = graph._build_graph(
        RunnableLambda(assistant), tools, registry, normalizer=normalizer, thread_id=thread.id,
    )
    result = compiled.invoke({"messages": [HumanMessage(content="任务状态")], "tool_records": []})
    message = next(message for message in result["messages"] if isinstance(message, ToolMessage))
    assert len(message.content) > 1000
    content = json.loads(message.content)
    assert content["status"] == "blocked_approval"
    assert content["report"] == task.report
    assert content["usage"] == {"actions": 1}
    assert content["pending_approvals"][0]["id"] == approval.id
    assert datetime.fromisoformat(content["pending_approvals"][0]["expires_at"]).date() == expires_at.date()

    record = result["tool_records"][0]
    history = normalizer.normalize_turn([
        {"type": "tool_call", "tool_name": record["name"], "tool_call_id": record["tool_call_id"]},
        {
            "type": "tool_result", "tool_name": record["name"],
            "tool_call_id": record["tool_call_id"], "tool_result": record["result"],
        },
    ])
    replay = ContextAssembler._dicts_to_prompt_messages(history)
    assert next(msg["content"] for msg in replay if msg["role"] == "tool").endswith("\n" + message.content)


def test_task_status_large_details_paginate_within_the_same_thread(db_session) -> None:
    from aiive.context.run_context import RunContext
    from aiive.tools.langchain_adapter import build_langchain_tools

    thread = _thread(db_session)
    other_thread = _thread(db_session)
    task = _task(db_session, thread)
    task.status = "partial"
    task.report = {"status": "partial", "summary": '长报告\n含引号"🙂' * 600,
                   "budget_exhausted": True, "stop_reason": "token_budget_exhausted"}
    db_session.flush()
    registry = build_main_agent_registry()
    status_tool = build_langchain_tools(
        registry, RunContext(thread_id=thread.id, trace_id="trace-page"), ["get_task_status"],
    )[0]
    wrong_thread_tool = build_langchain_tools(
        registry, RunContext(thread_id=other_thread.id, trace_id="trace-other"), ["get_task_status"],
    )[0]

    args = {"task_id": task.id}
    response = json.loads(status_tool.invoke(args))
    cursor = response["details_page"]["next_cursor"]
    assert cursor is not None
    assert json.loads(wrong_thread_tool.invoke({**args, "details_cursor": cursor}))["ok"] is False

    fragments = []
    while True:
        page = response["details_page"]
        assert response["status"] == "partial"
        assert response["budget_exhausted"] is True
        assert response["stop_reason"] == "token_budget_exhausted"
        assert "usage" in response
        assert len(page["content"]) <= 1800
        assert page["offset"] == sum(len(part) for part in fragments)
        fragments.append(page["content"])
        if page["next_cursor"] is None:
            break
        response = json.loads(status_tool.invoke({**args, "details_cursor": page["next_cursor"]}))
    assert json.loads("".join(fragments)) == {"report": task.report, "pending_approvals": []}

    current_task = db_session.get(AgentTask, args["task_id"])
    assert current_task is not None
    current_task.report = {"status": "partial", "summary": "报告已更新"}
    db_session.flush()
    stale = json.loads(status_tool.invoke({**args, "details_cursor": cursor}))
    assert stale["ok"] is False
    assert "task_details_changed" in stale["error"]


@pytest.mark.parametrize("budget_args", [{}, {"budgets": None}, {"budgets": {}}, {"budgets": {"max_model_calls": None}}])
def test_create_without_budget_via_api_and_main_agent(db_session, budget_args) -> None:
    from aiive.api.routes_agent_tasks import CreateAgentTaskRequest, create_agent_task
    from aiive.context.run_context import RunContext
    from aiive.tools.langchain_adapter import build_langchain_tools

    thread = _thread(db_session)
    request = CreateAgentTaskRequest(thread_id=thread.id, goal="完成测试任务", **budget_args)
    assert create_agent_task(request, db_session)["budgets"] == {}
    delegate = build_langchain_tools(
        build_main_agent_registry(), RunContext(thread_id=thread.id, trace_id="budget-delegate"), ["delegate_task"],
    )[0]
    delegated = json.loads(delegate.invoke({"goal": "完成测试任务", **budget_args}))
    task = db_session.get(AgentTask, delegated["task_id"])
    assert task.budgets == {}
    assert "budget_pause" not in task.task_state


def test_legacy_sparse_budget_keeps_original_record(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    task.budgets = {"max_actions_per_run": 1, "max_runs": 1, "max_wall_time_seconds": 1}
    task.usage = {**task.usage, "runs": 20, "model_calls": 30, "actions": 50,
                  "tool_failures": 10, "prompt_tokens": 300_000}
    result = PersistentTaskRuntime(db_session, agent_executor=SequenceAgent(
        ActionProposal(decision="action", capability_id="get_runtime_identity"),
        ActionProposal(decision="finish", summary="已取得结果"),
    )).run(task.id)
    assert result["status"] == "succeeded"
    assert task.usage["actions"] == 51 and task.usage["runs"] == 21
    assert task.budgets == {"max_actions_per_run": 1, "max_runs": 1, "max_wall_time_seconds": 1}


def test_openai_delegate_budget_schema_matches_limits_and_persisted_values(db_session) -> None:
    from langchain_core.utils.function_calling import convert_to_openai_tool
    from pydantic import ValidationError

    from aiive.tools.langchain_adapter import build_langchain_tools

    delegate = build_langchain_tools(build_main_agent_registry(), visible_tool_ids=["delegate_task"])[0]
    budget = convert_to_openai_tool(delegate)["function"]["parameters"]["properties"]["budgets"]
    assert budget["additionalProperties"] is False
    fields = budget["properties"]
    assert fields.keys() == TaskBudget.model_fields.keys()
    for key, field in fields.items():
        assert field["description"] and field["default"] == getattr(TaskBudget(), key)
        assert "maximum" not in field["anyOf"][0]
    thread = _thread(db_session)
    task = _task(db_session, thread, budgets={"max_total_tokens": 100_000_000})
    assert task.budgets == {"max_total_tokens": 100_000_000}
    for supplied in ({"max_total_tokens": -1}, {"max_cost_usd": float("inf")}, {"period": "day"},
                     {"period": "lifetime", "max_cost_usd": 1}, {"max_runs": 4}, {"deadline_at": "tomorrow"}):
        with pytest.raises(ValidationError):
            TaskBudget.for_new_task(supplied)


def test_main_agent_can_read_own_task_evidence_only(db_session) -> None:
    from aiive.context.run_context import RunContext
    from aiive.tools.langchain_adapter import build_langchain_tools

    thread = _thread(db_session)
    other_thread = _thread(db_session)
    task = _task(db_session, thread, task_brief={"scope": {"allowed_capabilities": ["echo"]}})
    report = PersistentTaskRuntime(db_session, agent_executor=SequenceAgent(
        ActionProposal(decision="action", capability_id="echo", arguments={"message": "evidence"}),
        ActionProposal(decision="finish", summary="已取得结果"),
    )).run(task.id)["report"]
    args = {"task_id": task.id, "evidence_id": report["evidence_refs"][0]}
    registry = build_main_agent_registry()
    own_tool = build_langchain_tools(registry, RunContext(thread_id=thread.id, trace_id="evidence"), ["get_task_status"])[0]
    other_tool = build_langchain_tools(
        registry, RunContext(thread_id=other_thread.id, trace_id="other-evidence"), ["get_task_status"],
    )[0]
    evidence = json.loads(own_tool.invoke(args))["evidence"]
    assert evidence["ok"] and json.loads(evidence["content"])["ok"]
    assert json.loads(other_tool.invoke(args))["ok"] is False
    another_task = _task(db_session, thread)
    assert not json.loads(own_tool.invoke({**args, "task_id": another_task.id}))["evidence"]["ok"]


def test_create_task_goal_cannot_be_overridden_by_brief(db_session) -> None:
    task = _task(
        db_session,
        _thread(db_session),
        goal="authoritative goal",
        task_brief={"goal": "spoofed goal", "scope": {"allowed_capabilities": ["get_runtime_identity"]}},
    )
    assert task.goal == "authoritative goal"
    assert task.task_brief["goal"] == "authoritative goal"


def test_conversation_task_events_broadcast_only_after_commit(db_session, monkeypatch) -> None:
    from aiive.api.ws_manager import ws_manager

    broadcasts: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        ws_manager,
        "broadcast_to_thread_sync",
        lambda thread_id, event_type, payload: broadcasts.append(
            (thread_id, event_type, payload)
        ),
    )

    outer_task = _task(db_session, _thread(db_session))
    savepoint = db_session.begin_nested()
    _task(db_session, _thread(db_session), title="rolled back nested task")
    assert broadcasts == []
    savepoint.rollback()
    assert broadcasts == []

    committed_savepoint = db_session.begin_nested()
    nested_task = _task(db_session, _thread(db_session), title="committed nested task")
    committed_savepoint.commit()
    assert broadcasts == []

    committed = _task(db_session, _thread(db_session))
    db_session.commit()
    assert [(thread_id, event_type) for thread_id, event_type, _payload in broadcasts if event_type == "task_event"] == [
        (outer_task.thread_id, "task_event"),
        (nested_task.thread_id, "task_event"),
        (committed.thread_id, "task_event"),
    ]
    assert broadcasts[0][2]["event_type"] == "task_created"


def test_cancel_task_preserves_pending_action_audit(db_session) -> None:
    repo = TaskRepository(db_session)
    task = _task(db_session, _thread(db_session))
    running_task, run = repo.start_run(task.id, trigger="dispatch")
    action = repo.create_action(
        task=running_task,
        run=run,
        capability_id="get_runtime_identity",
        arguments={},
        descriptor_hash="0" * 64,
        risk_level="low",
        requires_approval=False,
    )
    repo.transition_action(action, ActionStatus.VALIDATED.value)
    repo.transition_action(action, ActionStatus.READY.value)

    cancelled = repo.cancel_task(task.id, reason="test_cancel")
    db_session.refresh(action)

    assert cancelled.status == TaskStatus.CANCELLED.value
    assert action.status == ActionStatus.CANCELLED.value
    assert action.completed_at is not None
    assert action.error_message == "test_cancel"
    event = db_session.query(AgentTaskEvent).filter(
        AgentTaskEvent.action_id == action.id,
        AgentTaskEvent.event_type == "action_cancelled",
    ).one()
    assert event.payload["reason"] == "test_cancel"


def test_simple_readonly_task_runs_to_report(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    agent = SequenceAgent(
        ActionProposal(decision="action", capability_id="get_runtime_identity", summary="读取运行身份"),
        ActionProposal(decision="finish", summary="时间读取完成", report_status="succeeded"),
    )

    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    db_session.expire_all()
    stored = db_session.get(type(task), task.id)
    assert result["status"] == stored.status == TaskStatus.SUCCEEDED.value
    assert stored.report["summary"] == "时间读取完成"
    actions = db_session.query(AgentAction).filter(AgentAction.task_id == task.id).all()
    assert [item.status for item in actions] == [ActionStatus.SUCCEEDED.value]
    assert db_session.query(TaskEvidence).filter(TaskEvidence.task_id == task.id).count() == 1
    assert db_session.query(AgentRun).filter(AgentRun.task_id == task.id).count() == 1


def test_legacy_deterministic_input_is_context_for_the_same_agent(db_session) -> None:
    task = _task(
        db_session,
        _thread(db_session),
        task_brief={
            "scope": {"allowed_capabilities": ["get_runtime_identity"]},
            "initial_input": {"deterministic_action": {
                "capability_id": "get_runtime_identity", "arguments": {}, "summary": "读取运行身份",
            }},
        },
    )

    agent = SequenceAgent(ActionProposal(decision="action", capability_id="get_runtime_identity"),
                          ActionProposal(decision="finish", summary="identity verified"))
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    db_session.refresh(task)
    assert result["status"] == TaskStatus.SUCCEEDED.value
    assert task.executor_type == "agent"
    assert task.usage["model_calls"] == 2
    assert db_session.query(AgentAction).filter(AgentAction.task_id == task.id).count() == 1


def test_simple_desktop_file_read_stays_inside_task_context(
    db_session, tmp_path, monkeypatch,
) -> None:
    source = tmp_path / "test.txt"
    source.write_text("task-only file content", encoding="utf-8")
    thread = _thread(db_session)
    node = DesktopNode(
        id=str(uuid.uuid4()), name="node", platform="win32" if os.name == "nt" else "darwin", arch="arm64",
        app_version="1", status="online", lease_expires_at=utcnow() + timedelta(minutes=5),
        capabilities=[{
            "name": "desktop_fs_read_text",
            "description": "读取文本",
            "input_schema": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        }],
    )
    db_session.add(node)
    db_session.flush()
    monkeypatch.setattr(desktop_connection_manager, "is_connected", lambda candidate: candidate == node.id)
    monkeypatch.setattr(
        desktop_connection_manager,
        "dispatch_action_sync",
        lambda **kwargs: {
            "ok": True,
            "result": {"content": Path(kwargs["params"]["path"]).read_text(encoding="utf-8")},
        },
    )
    task = _task(
        db_session,
        thread,
        target_node_id=node.id,
        task_brief={
            "scope": {
                "allowed_capabilities": ["desktop_fs_read_text"],
                "allowed_roots": [str(tmp_path)],
            },
            "initial_input": {"deterministic_action": {
                "capability_id": "desktop_fs_read_text",
                "arguments": {"path": str(source)},
                "summary": "读取 test.txt",
            }},
        },
    )

    action = task.task_brief["initial_input"]["deterministic_action"]
    agent = SequenceAgent(ActionProposal(decision="action", **action), ActionProposal(decision="finish", summary="read"))
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    evidence = db_session.query(TaskEvidence).filter(TaskEvidence.task_id == task.id).one()
    conversation_events = [
        item["event_type"] for item in TaskRepository(db_session).detail(task, include_events=True)["events"]
        if item["visibility"] == "conversation"
    ]

    assert result["status"] == TaskStatus.SUCCEEDED.value
    assert "task-only file content" in evidence.summary
    assert all(not event.startswith("action_") for event in conversation_events)


def test_task_context_never_loads_conversation_history(db_session) -> None:
    thread = _thread(db_session)
    db_session.add(Event(
        trace_id="trace", thread_id=thread.id, event_type="user_message",
        payload={"content": "CONVERSATION_SECRET_MUST_NOT_ENTER_TASK"},
    ))
    task = _task(db_session, thread)
    snapshot = TaskContextAssembler(db_session).snapshot(task, [{"capability_id": "get_runtime_identity"}])

    assert "CONVERSATION_SECRET_MUST_NOT_ENTER_TASK" not in str(snapshot)
    assert snapshot["task"]["goal"] == task.goal


def test_task_context_bounds_large_state_and_exposes_capability_schema(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    task.task_state = {
        "inputs": [{"content": f"input-{index}-" + "x" * 10_000} for index in range(20)],
        "plan": ["p" * 20_000],
    }
    capabilities = CapabilityBroker(db_session).list_capabilities(task)
    snapshot = TaskContextAssembler(db_session).snapshot(task, capabilities)

    assert len(str(snapshot["task"]["state"])) < 40_000
    assert snapshot["task"]["state"]["older_input_count"] == 10
    current_time = next(item for item in capabilities if item["capability_id"] == "get_runtime_identity")
    assert "parameters" in current_time and "input_schema" in current_time


def test_worker_model_context_uses_task_time_and_completed_runs(db_session, monkeypatch) -> None:
    from aiive.config import settings

    monkeypatch.setattr(settings, "aiive_user_timezone", "")
    task = _task(db_session, _thread(db_session), task_brief={"initial_input": {"user_timezone": "Asia/Shanghai"}})
    start = datetime(2026, 11, 25, 11)
    task.created_at = start
    previous = AgentRun(task_id=task.id, run_index=1, status="completed", created_at=start,
                        started_at=start, completed_at=start + timedelta(minutes=5))
    current = AgentRun(task_id=task.id, run_index=2, status="running", created_at=start + timedelta(minutes=8),
                       started_at=start + timedelta(minutes=8))
    db_session.add_all([previous, current])
    db_session.flush()
    task.current_run_id = current.id
    repo = TaskRepository(db_session)
    action = repo.create_action(
        task=task, run=current, capability_id="get_runtime_identity", arguments={},
        descriptor_hash="", risk_level="low", requires_approval=False,
    )
    signal = repo.append_event(task.id, "user_input_received", {"content": "继续"})
    action.created_at = start + timedelta(minutes=9)
    signal.created_at = start + timedelta(minutes=10)
    db_session.flush()

    assembler = TaskContextAssembler(db_session)
    messages, snapshot, _ = assembler.messages(task, [])
    temporal = snapshot["temporal"]
    assert temporal["task_created_at"] == "2026-11-25T19:00:00+08:00"
    assert temporal["current_time"].endswith("+08:00")
    assert temporal["current_run"]["run_index"] == 2
    assert temporal["current_run"]["completed_at"] == "unknown"
    assert temporal["completed_runs"][0]["completed_at"] == "2026-11-25T19:05:00+08:00"
    assert temporal["completed_runs"][0]["duration_seconds"] == 300
    assert snapshot["actions"][-1]["created_at"] == "2026-11-25T19:09:00+08:00"
    assert snapshot["signals"][-1]["created_at"] == "2026-11-25T19:10:00+08:00"
    assert json.dumps(temporal, ensure_ascii=False) in messages[-1]["content"]


@pytest.fixture
def approved_tool(monkeypatch):
    from dataclasses import replace
    from aiive.tools.registry import get_tool_registry

    capability_id = "test_approval_required_action"
    original = CapabilityBroker.available_registry
    base = get_tool_registry().get("safe_delete")
    assert base is not None
    registration = base.with_definition(replace(
        base.definition, safety=replace(base.safety, capability_id=capability_id,
                                        descriptor_hash="", requires_confirmation=True),
    ))

    def registered(broker, task):
        registry = original(broker, task)
        registry.register(registration)
        return registry

    monkeypatch.setattr(CapabilityBroker, "available_registry", registered)
    return capability_id


def test_high_risk_action_blocks_for_hours_and_resumes_as_new_run(
    db_session, tmp_path, monkeypatch, approved_tool,
) -> None:
    thread = _thread(db_session)
    target = tmp_path / "old.txt"
    target.write_text("keep until approved")
    task = _task(
        db_session, thread,
        task_brief={"scope": {"allowed_capabilities": [approved_tool], "allowed_roots": [str(tmp_path)]}},
    )
    agent = SequenceAgent(ActionProposal(
        decision="action", capability_id=approved_tool,
        arguments={"path": str(target), "scope_id": "test_artifacts", "mode": "trash"},
        effects={"delete": str(target)}, summary="删除文件",
    ))

    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    approval = db_session.query(ApprovalRequest).filter(ApprovalRequest.task_id == task.id).one()
    first_run = db_session.query(AgentRun).filter(AgentRun.task_id == task.id).one()
    assert result["status"] == TaskStatus.BLOCKED_APPROVAL.value
    expires = approval.expires_at.replace(tzinfo=timezone.utc) if approval.expires_at.tzinfo is None else approval.expires_at
    assert expires > utcnow() + timedelta(hours=23)
    assert target.exists()

    approved = TaskApprovalService(db_session).decide(approval.id, "approve")
    db_session.commit()
    db_session.expire_all()
    action = db_session.get(AgentAction, approval.action_id)
    stored = db_session.get(type(task), task.id)
    assert approved["action"] == "succeeded"
    assert action.status == ActionStatus.READY.value
    assert stored.status == TaskStatus.QUEUED.value
    assert first_run.status == "completed"
    assert db_session.query(AgentRun).filter(AgentRun.task_id == task.id).count() == 1

    # 审批只重新入队；下一次 Worker wake 创建新 Run。此处隔离真实删除副作用。
    monkeypatch.setattr(
        CapabilityBroker,
        "dispatch",
        lambda _broker, _task, _run, _action, **_kwargs: {"ok": True, "result": {"deleted": True}},
    )
    resumed = PersistentTaskRuntime(
        db_session,
        agent_executor=SequenceAgent(ActionProposal(
            decision="finish", summary="审批后的动作已执行", report_status="succeeded",
        )),
    ).run(task.id, trigger="approval_granted")
    db_session.expire_all()
    runs = db_session.query(AgentRun).filter(AgentRun.task_id == task.id).order_by(AgentRun.run_index).all()
    action = db_session.get(AgentAction, approval.action_id)
    assert resumed["status"] == TaskStatus.SUCCEEDED.value
    assert len(runs) == 2
    assert action.execution_run_id == runs[1].id


def test_toctou_change_invalidates_approved_action(db_session, tmp_path, approved_tool) -> None:
    thread = _thread(db_session)
    target = tmp_path / "changing.txt"
    target.write_text("v1")
    original_hash = hashlib.sha256(target.read_bytes()).hexdigest()
    task = _task(
        db_session, thread,
        task_brief={"scope": {"allowed_capabilities": [approved_tool], "allowed_roots": [str(tmp_path)]}},
    )
    PersistentTaskRuntime(db_session, agent_executor=SequenceAgent(ActionProposal(
        decision="action", capability_id=approved_tool,
        arguments={"path": str(target), "scope_id": "test_artifacts", "mode": "trash"},
        preconditions={"exists": True, "sha256": original_hash},
    ))).run(task.id)
    approval = db_session.query(ApprovalRequest).filter(ApprovalRequest.task_id == task.id).one()
    target.write_text("v2")

    result = TaskApprovalService(db_session).decide(approval.id, "approve")
    db_session.commit()
    action = db_session.get(AgentAction, approval.action_id)
    stored = db_session.get(type(task), task.id)
    assert result["action"] == "failed"
    assert action.status == ActionStatus.INVALIDATED.value
    assert stored.status == TaskStatus.QUEUED.value
    assert target.read_text() == "v2"


def test_source_file_metadata_preconditions_are_enforced(db_session, tmp_path) -> None:
    source = tmp_path / "source.txt"
    source.write_text("original", encoding="utf-8")
    stat = source.stat()
    task = _task(db_session, _thread(db_session))
    repo = TaskRepository(db_session)
    _, run = repo.start_run(task.id, trigger="dispatch")
    action = repo.create_action(
        task=task,
        run=run,
        capability_id="desktop_fs_move",
        arguments={"source": str(source), "destination": str(tmp_path / "moved.txt")},
        descriptor_hash="descriptor",
        risk_level="medium",
        requires_approval=False,
        preconditions={
            "exists": True,
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "file_id": f"{stat.st_dev}:{stat.st_ino}",
        },
    )
    from aiive.control.capability_broker import PreparedCapability
    from aiive.control.task_policy import ActionPolicyDecision
    from aiive.desktop.protocol import DESKTOP_CAPABILITIES
    from aiive.desktop.registry_overlay import DesktopTool
    from aiive.tools.registry import CapabilitySafetySchema, ToolDefinition

    definition = DESKTOP_CAPABILITIES[action.capability_id]
    registration = DesktopTool(ToolDefinition(
        CapabilitySafetySchema(action.capability_id, "desktop_node", "server_defined", "medium"),
        path_parameters=definition.path_parameters,
    ))
    prepared = PreparedCapability(registration, ActionPolicyDecision("allow", "test"))
    assert CapabilityBroker.validate_preconditions(action, prepared) == []
    source.write_text("changed", encoding="utf-8")
    assert CapabilityBroker.validate_preconditions(action, prepared)


def test_expired_task_approval_is_requeued_by_scheduler_service(db_session, tmp_path, approved_tool) -> None:
    target = tmp_path / "expired.txt"
    target.write_text("keep", encoding="utf-8")
    task = _task(
        db_session,
        _thread(db_session),
        task_brief={"scope": {"allowed_capabilities": [approved_tool], "allowed_roots": [str(tmp_path)]}},
    )
    PersistentTaskRuntime(db_session, agent_executor=SequenceAgent(ActionProposal(
        decision="action",
        capability_id=approved_tool,
        arguments={"path": str(target), "scope_id": "test_artifacts", "mode": "trash"},
    ))).run(task.id)
    approval = db_session.query(ApprovalRequest).filter(ApprovalRequest.task_id == task.id).one()
    approval.expires_at = utcnow() - timedelta(seconds=1)
    db_session.flush()

    expired = TaskApprovalService(db_session).expire_due()

    assert expired == 1
    assert task.status == TaskStatus.QUEUED.value
    assert db_session.get(AgentAction, approval.action_id).status == ActionStatus.INVALIDATED.value
    assert approval.status == "failed"


def test_task_approval_rejects_tampered_frozen_arguments(db_session, tmp_path, approved_tool) -> None:
    target = tmp_path / "approved.txt"
    target.write_text("approved")
    other = tmp_path / "not-approved.txt"
    other.write_text("do not touch")
    task = _task(
        db_session, _thread(db_session),
        task_brief={"scope": {"allowed_capabilities": [approved_tool], "allowed_roots": [str(tmp_path)]}},
    )
    PersistentTaskRuntime(db_session, agent_executor=SequenceAgent(ActionProposal(
        decision="action", capability_id=approved_tool,
        arguments={"path": str(target), "scope_id": "test_artifacts", "mode": "trash"},
    ))).run(task.id)
    approval = db_session.query(ApprovalRequest).filter(ApprovalRequest.task_id == task.id).one()
    approval.tool_args = {"path": str(other), "scope_id": "test_artifacts", "mode": "trash"}
    db_session.flush()

    result = TaskApprovalService(db_session).decide(approval.id, "approve")

    assert result["action"] == "failed"
    assert db_session.get(AgentAction, approval.action_id).status == ActionStatus.INVALIDATED.value
    assert target.exists() and other.exists()


def test_server_restart_recovers_run_without_replaying_unknown_action(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    repo = TaskRepository(db_session)
    _, run = repo.start_run(task.id, trigger="dispatch")
    run.lease_expires_at = utcnow() - timedelta(seconds=1)
    db_session.flush()

    recovered = recover_stale_tasks(db_session)

    assert recovered == 1
    assert run.status == "interrupted"
    assert task.status == TaskStatus.QUEUED.value
    assert db_session.query(AgentRun).filter(AgentRun.task_id == task.id).count() == 1


def test_queued_task_without_live_outbox_job_is_reconciled(db_session) -> None:
    task = _task(db_session, _thread(db_session), enqueue=False)

    enqueued = reconcile_queued_tasks(db_session)

    assert enqueued == 1
    jobs = db_session.query(OutboxJob).filter(OutboxJob.job_type == "agent_task_run").all()
    assert any(job.operation_id.startswith(f"agent_task_run:{task.id}:") for job in jobs)


def test_desktop_unknown_reconciles_from_node_journal(db_session) -> None:
    thread = _thread(db_session)
    node = DesktopNode(
        id=str(uuid.uuid4()), name="node", platform="darwin", arch="arm64",
        app_version="1", capabilities=[], status="online",
    )
    db_session.add(node)
    task = _task(db_session, thread, target_node_id=node.id)
    repo = TaskRepository(db_session)
    _, run = repo.start_run(task.id, trigger="dispatch")
    action = repo.create_action(
        task=task, run=run, capability_id="desktop_fs_read_text", arguments={"path": "/tmp/a"},
        descriptor_hash="descriptor", risk_level="low", requires_approval=False,
        target_node_id=node.id,
    )
    repo.transition_action(action, ActionStatus.VALIDATED.value)
    repo.transition_action(action, ActionStatus.READY.value)
    repo.transition_action(action, ActionStatus.DISPATCHED.value)
    repo.transition_action(action, ActionStatus.UNKNOWN.value)
    repo.transition_task(task, TaskStatus.RECONCILING.value)

    applied = desktop_reconciliation_service.apply_entry(db_session, node.id, {
        "action_id": action.id,
        "idempotency_key": action.idempotency_key,
        "arguments_hash": action.arguments_hash,
        "status": "committed",
        "result": {"content": "hello"},
        "result_hash": hashlib.sha256(b'{"content":"hello"}').hexdigest(),
    })

    assert applied is True
    assert action.status == ActionStatus.SUCCEEDED.value
    assert task.status == TaskStatus.QUEUED.value


def test_unknown_desktop_action_retains_lock_until_journal_reconciliation(
    db_session, tmp_path, monkeypatch,
) -> None:
    ToolTrustPolicy.save(db_session, "full_trust", None)
    thread = _thread(db_session)
    node = DesktopNode(
        id=str(uuid.uuid4()), name="node", platform="win32" if os.name == "nt" else "darwin", arch="arm64",
        app_version="1", status="online", lease_expires_at=utcnow() + timedelta(minutes=5),
        capabilities=[{
            "name": "desktop_fs_write_text",
            "description": "write",
            "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        }],
    )
    db_session.add(node)
    monkeypatch.setattr(desktop_connection_manager, "is_connected", lambda candidate: candidate == node.id)
    monkeypatch.setattr(
        desktop_connection_manager,
        "dispatch_action_sync",
        lambda **_kwargs: (_ for _ in ()).throw(DesktopDispatchError("desktop_operation_timeout")),
    )
    target = tmp_path / "locked.txt"
    task = _task(
        db_session,
        thread,
        target_node_id=node.id,
        task_brief={
            "scope": {
                "allowed_capabilities": ["desktop_fs_write_text"],
                "allowed_roots": [str(tmp_path)],
            },
            "initial_input": {"deterministic_action": {
                "capability_id": "desktop_fs_write_text",
                "arguments": {"path": str(target), "content": "value"},
            }},
        },
    )

    proposal = ActionProposal(decision="action", **task.task_brief["initial_input"]["deterministic_action"])
    result = PersistentTaskRuntime(db_session, agent_executor=SequenceAgent(proposal)).run(task.id)
    action = db_session.query(AgentAction).filter(AgentAction.task_id == task.id).one()

    assert result["status"] == TaskStatus.RECONCILING.value
    assert action.status == ActionStatus.UNKNOWN.value
    assert db_session.query(TaskResourceLock).filter(TaskResourceLock.action_id == action.id).count() == 1

    reconciled_result = {"path": str(target), "bytes_written": 5}
    # result_hash 必须使用生产序列化契约（ensure_ascii=False）：tmp 路径含非 ASCII
    # 字符时，测试侧自行 json.dumps 的哈希与 Desktop Node stableStringify 不一致，
    # 会导致 journal 校验静默拒绝。直接复用生产哈希函数验证契约往返。
    assert desktop_reconciliation_service.apply_entry(db_session, node.id, {
        "action_id": action.id,
        "idempotency_key": action.idempotency_key,
        "arguments_hash": action.arguments_hash,
        "status": "committed",
        "result": reconciled_result,
        "result_hash": _hash_result(reconciled_result),
    }) is True
    assert db_session.query(TaskResourceLock).filter(TaskResourceLock.action_id == action.id).count() == 0


def test_user_input_does_not_bypass_unknown_action_reconciliation(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    repo = TaskRepository(db_session)
    repo.transition_task(task, TaskStatus.DISPATCHING.value)
    repo.transition_task(task, TaskStatus.RUNNING.value)
    repo.transition_task(task, TaskStatus.RECONCILING.value)

    repo.send_input(task.id, "additional context only")

    assert task.status == TaskStatus.RECONCILING.value
    assert not db_session.query(OutboxJob).filter(
        OutboxJob.operation_id.like(f"agent_task_run:{task.id}:%user_input"),
    ).count()


def test_desktop_missing_journal_entry_only_retries_unacked_unknown_action(db_session) -> None:
    thread = _thread(db_session)
    node = DesktopNode(
        id=str(uuid.uuid4()), name="node", platform="darwin", arch="arm64",
        app_version="1", capabilities=[], status="online",
    )
    db_session.add(node)
    task = _task(db_session, thread, target_node_id=node.id)
    repo = TaskRepository(db_session)
    _, run = repo.start_run(task.id, trigger="dispatch")
    action = repo.create_action(
        task=task, run=run, capability_id="desktop_fs_move",
        arguments={"source": "/tmp/a", "destination": "/tmp/b"},
        descriptor_hash="descriptor", risk_level="medium", requires_approval=False,
        target_node_id=node.id,
    )
    repo.transition_action(action, ActionStatus.VALIDATED.value)
    repo.transition_action(action, ActionStatus.READY.value)
    repo.transition_action(action, ActionStatus.DISPATCHED.value)
    repo.transition_action(action, ActionStatus.UNKNOWN.value)
    repo.transition_task(task, TaskStatus.RECONCILING.value)
    repo.finish_run(run, summary={"blocked": "reconciliation"})

    applied = desktop_reconciliation_service.apply_missing(db_session, node.id, action.id)

    assert applied is True
    assert action.status == ActionStatus.READY.value
    assert task.status == TaskStatus.QUEUED.value


def test_large_stdout_becomes_object_evidence_with_range_reads(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    repo = TaskRepository(db_session)
    _, run = repo.start_run(task.id, trigger="dispatch")
    action = repo.create_action(
        task=task, run=run, capability_id="get_runtime_identity", arguments={},
        descriptor_hash="descriptor", risk_level="low", requires_approval=False,
    )
    payload = {"ok": True, "result": {"stdout": "x" * 20_000}}

    evidence = EvidenceStore().capture_result(
        db_session, task_id=task.id, run_id=run.id, action=action, result=payload,
    )
    chunk, truncated = EvidenceStore.read(db_session, evidence, 100, 256)

    assert evidence.inline_payload is None
    assert evidence.object_key
    assert len(chunk) == 256
    assert truncated is True


def test_promotion_requires_an_isolated_protected_workspace(db_session) -> None:
    task = _task(db_session, _thread(db_session),
                 task_brief={"scope": {"allowed_capabilities": ["promote_slot"]}})
    prepared = CapabilityBroker(db_session).prepare(task, "promote_slot", {})
    assert prepared.decision.reason == "protected_source_workspace_required"


def test_file_watcher_emits_event_and_wakes_task(db_session, tmp_path) -> None:
    thread = _thread(db_session)
    path = tmp_path / "watched.txt"
    path.write_text("before")
    task = _task(
        db_session, thread,
        task_brief={"scope": {"allowed_capabilities": ["get_runtime_identity"], "allowed_roots": [str(tmp_path)]}},
    )
    repo = TaskRepository(db_session)
    repo.transition_task(task, TaskStatus.DISPATCHING.value)
    repo.transition_task(task, TaskStatus.RUNNING.value)
    repo.transition_task(task, TaskStatus.BLOCKED_USER.value)
    watch = WatcherService(db_session).create_from_proposal(task, {
        "watch_type": "file", "config": {"path": str(path), "condition": "changed"},
    })
    path.write_text("after-change")

    triggered = WatcherService(db_session).poll_due(now=utcnow() + timedelta(seconds=1))

    assert triggered == 1
    assert watch.status == "completed"
    assert task.status == TaskStatus.QUEUED.value


def test_node_online_event_wakes_blocked_target_task(db_session) -> None:
    thread = _thread(db_session)
    node = DesktopNode(
        id=str(uuid.uuid4()), name="node", platform="darwin", arch="arm64",
        app_version="1", capabilities=[], status="online",
    )
    db_session.add(node)
    task = _task(db_session, thread, target_node_id=node.id)
    repo = TaskRepository(db_session)
    repo.transition_task(task, TaskStatus.DISPATCHING.value)
    repo.transition_task(task, TaskStatus.RUNNING.value)
    repo.transition_task(task, TaskStatus.BLOCKED_NODE.value)

    awakened = WatcherService(db_session).wake_node_tasks(node.id)

    assert awakened == 1
    assert task.status == TaskStatus.QUEUED.value


def test_node_watch_requires_an_explicit_or_task_target_node(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    try:
        WatcherService(db_session).create_from_proposal(task, {
            "watch_type": "node", "config": {},
        })
        raise AssertionError("node watch unexpectedly accepted no node identity")
    except ValueError as error:
        assert str(error) == "node_watch_requires_node_id"


def test_resource_lock_and_scope_guards(db_session, tmp_path) -> None:
    thread = _thread(db_session)
    task1 = _task(db_session, thread)
    task2 = _task(db_session, thread)
    locks = ResourceLockService()
    key = f"server:path:{tmp_path}"
    grant = locks.acquire(db_session, task_id=task1.id, action_id="a1", resource_keys=[key])
    try:
        locks.acquire(db_session, task_id=task2.id, action_id="a2", resource_keys=[key])
        raise AssertionError("second task unexpectedly acquired active resource")
    except ResourceBusyError:
        pass
    assert locks.release(db_session, grant) == 1
    assert path_within(str(tmp_path / "child"), str(tmp_path))
    assert not path_within("C:/allowed/../outside", "C:/allowed")
    scope = TaskScope(frozenset({"desktop_fs_read_text"}), (str(tmp_path),), frozenset())
    assert scope.validate_arguments("desktop_fs_read_text", {"path": str(tmp_path / "ok")}, path_parameters=("path",)) == []
    assert scope.validate_arguments("desktop_fs_read_text", {"path": "/outside"}, path_parameters=("path",))
    assert action_resource_keys("desktop_gui_click", {}, "node-1") == ["node:node-1:gui:foreground"]
    assert action_resource_keys("desktop_fs_read_text", {"path": str(tmp_path)}, "node-1") == []
    assert action_resource_keys(
        "desktop_fs_write_text", {"path": str(tmp_path)}, "node-1", mutates_resources=True, path_parameters=("path",),
    ) == [f"node:node-1:path:{_normalize_remote_path(str(tmp_path))}"]


def test_complex_task_keeps_multiple_actions_in_task_timeline(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    agent = SequenceAgent(
        ActionProposal(decision="action", capability_id="get_runtime_identity", summary="扫描阶段"),
        ActionProposal(decision="action", capability_id="get_runtime_identity", summary="验证阶段"),
        ActionProposal(decision="finish", summary="多阶段任务完成", report_status="succeeded"),
    )

    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    detail = TaskRepository(db_session).detail(task, include_events=True)

    assert result["status"] == TaskStatus.SUCCEEDED.value
    assert [item["sequence"] for item in detail["actions"]] == [1, 2]
    assert all(item["status"] == ActionStatus.SUCCEEDED.value for item in detail["actions"])
    assert len(detail["runs"]) == 1
    assert any(item["event_type"] == "task_completed" for item in detail["events"])


def test_action_budget_stops_new_action_without_losing_completed_evidence(db_session) -> None:
    task = _task(db_session, _thread(db_session), budgets={"max_actions": 1, "period": "day"})
    agent = SequenceAgent(
        ActionProposal(decision="action", capability_id="get_runtime_identity", summary="first",
                       progress_draft="此前已记录的用户要求"),
        ActionProposal(decision="action", capability_id="get_runtime_identity", summary="over budget"),
    )

    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    actions = db_session.query(AgentAction).filter(AgentAction.task_id == task.id).all()

    assert result["status"] == "blocked_user"
    assert result["reason"] == "action_budget_exhausted" and result["wake_at"]
    assert len(actions) == 1 and actions[0].status == "succeeded"
    assert db_session.query(TaskEvidence).filter_by(task_id=task.id).count() == 1
    assert task.task_state["progress_draft"] == "此前已记录的用户要求"


def test_selfdev_path_validation_accepts_core_code_and_rejects_invalid_paths() -> None:
    targets = [
        "backend/aiive/task_runtime/runtime.py",
        "backend/aiive/selfdev/trusted_core.py",
        "backend/aiive/control/task_policy.py",
        "frontend/src/pages/TaskCenterPage.tsx",
        ".github/workflows/check.yml",
    ]
    assert validate_operations([{"target_file": target} for target in targets]) == []
    for target in ("../backend/aiive/main.py", "/tmp/absolute.py", "C:/absolute.py", "C:drive-relative.py", "."):
        assert invalid_path_reason(target) == "invalid_or_parent_traversal_path"


@pytest.mark.parametrize(("capability_id", "outcome"), [
    ("missing_action_probe", "capability_unavailable"),
    ("web_search", "policy_denied"),
])
def test_repeated_broker_rejections_block_replay_and_continue(db_session, capability_id, outcome) -> None:
    task = _task(db_session, _thread(db_session))
    proposal = ActionProposal(decision="action", capability_id=capability_id, arguments={"query": "blocked"})
    agent = SequenceAgent(proposal, proposal, ActionProposal(decision="finish", summary="Tried alternatives.",
                                                            report_status="partial"))
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    result = runtime.run(task.id)
    assert result["status"] == "partial" and not result["report"].get("stop_reason")
    assert task.usage["model_calls"] == 3
    replay = db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="action_replay_blocked").one()
    assert replay.payload["outcome"] == outcome
    assert len(task.task_state["action_failures"]) == 1
    assert db_session.query(AgentAction).filter_by(task_id=task.id).count() == 1


def test_denied_action_can_recover_with_different_resource(db_session, tmp_path) -> None:
    source = tmp_path / "available.txt"
    source.write_text("inside scope", encoding="utf-8")
    task = _task(db_session, _thread(db_session), task_brief={"scope": {
        "allowed_roots": [str(tmp_path)], "allowed_capabilities": ["read_text_file"],
    }})
    agent = SequenceAgent(
        ActionProposal(decision="action", capability_id="read_text_file", arguments={"path": str(tmp_path.parent / "other.txt")}),
        ActionProposal(decision="action", capability_id="read_text_file", arguments={"path": str(source)}),
        ActionProposal(decision="finish", summary="read authorized file"),
    )
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    for _ in range(5):
        result = runtime.run(task.id)
        if result["status"] != "queued":
            break
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence).all()
    assert result["status"] == "succeeded"
    assert [a.status for a in actions] == ["failed", "succeeded"]


def test_missing_required_tool_allows_discovery_and_user_participation(db_session) -> None:
    task = _task(db_session, _thread(db_session), task_brief={
        "initial_input": {"deterministic_action": {"capability_id": "missing_action_probe"}},
        "required_capabilities": ["missing_action_probe"],
        "scope": {"capability_policy": "unified"},
    })
    agent = SequenceAgent(ActionProposal(decision="describe_capability", capability_id="missing_action_probe"),
                          ActionProposal(decision="ask_user", question="Which source may I use?"))
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["status"] == "blocked_user"
    assert task.usage["model_calls"] == 2


def test_worker_deletes_only_after_standard_approval(db_session, tmp_path) -> None:
    path = tmp_path / "old.txt"
    path.write_text("remove", encoding="utf-8")
    task = _task(db_session, _thread(db_session), task_brief={"scope": {
        "allowed_roots": [str(tmp_path)], "allowed_capabilities": ["safe_delete"],
    }})
    agent = SequenceAgent(
        ActionProposal(decision="action", capability_id="safe_delete", arguments={"path": str(path)}),
        ActionProposal(decision="finish", summary="deleted"),
    )
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    pending = runtime.run(task.id)
    assert pending["status"] == "blocked_approval"
    assert path.exists()
    assert TaskApprovalService(db_session).decide(pending["approval_id"], "approve")["ok"]
    db_session.commit()
    assert runtime.run(task.id, trigger="approval_granted")["status"] == "succeeded"
    assert not path.exists()
    assert db_session.query(ApprovalRequest).filter_by(task_id=task.id).one().status == "succeeded"


def test_full_trust_desktop_file_and_shell_actions_dispatch(db_session, monkeypatch) -> None:
    ToolTrustPolicy.save(db_session, "full_trust", None)
    capabilities = ["desktop_fs_write_text", "desktop_fs_move", "desktop_fs_delete", "desktop_exec"]
    node = DesktopNode(
        id=str(uuid.uuid4()), name="node", platform="win32", arch="x64", app_version="1",
        status="online", lease_expires_at=utcnow() + timedelta(minutes=5),
        capabilities=[{"name": name, "description": name, "input_schema": {"type": "object"}} for name in capabilities],
    )
    db_session.add(node)
    db_session.flush()
    monkeypatch.setattr(desktop_connection_manager, "is_connected", lambda node_id: node_id == node.id)
    called = []
    root = "D:/Workspace"

    def dispatch(**envelope):
        assert envelope["scope"]["allowed_roots"] == [root]
        called.append(envelope["capability_id"])
        desktop_reconciliation_service.record_ack(db_session, node.id, envelope["action_id"], "started")
        db_session.commit()
        return {"ok": True, "result": {"capability_id": envelope["capability_id"]}}

    monkeypatch.setattr(desktop_connection_manager, "dispatch_action_sync", dispatch)
    task = _task(db_session, _thread(db_session), target_node_id=node.id, task_brief={"scope": {
        "allowed_roots": [root], "allowed_capabilities": capabilities,
    }})
    first, second = f"{root}/a.txt", f"{root}/b.txt"
    agent = SequenceAgent(
        ActionProposal(decision="action", capability_id="desktop_fs_write_text", arguments={"path": first, "content": "new"}),
        ActionProposal(decision="action", capability_id="desktop_fs_move", arguments={"source": first, "destination": second}),
        ActionProposal(decision="action", capability_id="desktop_fs_delete", arguments={"path": second}),
        ActionProposal(decision="action", capability_id="desktop_exec", arguments={"command": "rm local.txt", "cwd": root}),
        ActionProposal(decision="finish", summary="finished"),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    assert called == capabilities
    assert db_session.query(ApprovalRequest).filter_by(task_id=task.id).count() == 0


@pytest.mark.parametrize("mode", ["standard", "partial_trust", "full_trust"])
def test_worker_delegates_selfdev_to_task_workspace(db_session, tmp_path, monkeypatch, mode) -> None:
    from aiive.config import settings
    from aiive.control.tool_trust import ToolIdentity
    from aiive.context.run_context import RunContext
    from aiive.tools.executor import ToolExecutor
    from aiive.tools.registry import get_tool_registry

    edit_tool = get_tool_registry().get("edit_file")
    exemptions = [ToolIdentity.from_tool(edit_tool)] if mode == "partial_trust" else None
    ToolTrustPolicy.save(db_session, mode, exemptions)
    source = tmp_path / "source"
    source.mkdir()
    target = source / "backend/aiive/runtime/system_contract.py"
    target.parent.mkdir(parents=True)
    target.write_text("original", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=source, check=True)
    subprocess.run(["git", "add", "."], cwd=source, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "fixture"], cwd=source, check=True)
    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(source))
    monkeypatch.setenv("AIIVE_SLOTS_ROOT", str(tmp_path / "slots"))
    monkeypatch.setattr(settings, "aiive_data_dir", str(tmp_path / "data"))
    thread = _thread(db_session)
    db_session.commit()
    tools = ToolExecutor(build_main_agent_registry())
    ctx = RunContext(thread_id=thread.id, trace_id="selfdev-workspace", source="trusted_user_command")
    delegated = tools.execute(
        "delegate_task", {"goal": "修复 AIive Runtime"}, "trusted_user_command", ctx,
    )
    task = db_session.get(AgentTask, delegated["result"]["task_id"])
    assert task.task_brief["workspace_requests"] == []
    assert "max_tool_failures" not in task.budgets
    agent = SequenceAgent(
        ActionProposal(decision="action", capability_id="edit_file", arguments={
            "path": str(target), "old_text": "original", "new_text": "patched",
        }),
        ActionProposal(decision="finish", summary="workspace patched", report_status="partial"),
    )
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    result = runtime.run(task.id)
    if mode == "standard":
        assert result["status"] == "blocked_approval"
        TaskApprovalService(db_session).decide(result["approval_id"], "approve")
        db_session.commit()
        result = runtime.run(task.id)
    assert result["status"] == "partial"
    edited = Path(task.task_state["workspaces"]["backend"]["path"]) / target.relative_to(source)
    assert edited.read_text(encoding="utf-8") == "patched"
    assert target.read_text(encoding="utf-8") == "original"
    assert db_session.query(ApprovalRequest).filter_by(task_id=task.id).count() == int(mode == "standard")


def test_explicit_git_worktree_derives_effective_access_without_rewriting_scope(db_session, tmp_path, monkeypatch) -> None:
    from aiive.config import settings

    monkeypatch.setattr(settings, "aiive_data_dir", str(tmp_path / "data"))
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init"], cwd=repository, check=True, capture_output=True)
    (repository / "README.md").write_text("baseline", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repository, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=AIive Test", "-c", "user.email=test@aiive.local", "commit", "-m", "baseline"],
        cwd=repository, check=True, capture_output=True,
    )
    task = _task(
        db_session,
        _thread(db_session),
        task_brief={"scope": {
            "allowed_capabilities": ["get_runtime_identity"],
            "allowed_roots": [str(repository)],
        }, "workspace_requests": [{"resource": "git_repository", "root": str(repository),
                                    "isolation": "git_worktree", "access": "read_write"}]},
    )

    result = PersistentTaskRuntime(
        db_session,
        agent_executor=SequenceAgent(ActionProposal(
            decision="finish", summary="隔离任务完成", report_status="succeeded",
        )),
    ).run(task.id)
    db_session.refresh(task)
    workspace = task.task_state["workspaces"]["backend"]["path"]

    assert result["status"] == TaskStatus.SUCCEEDED.value
    from aiive.task_runtime.workspace import effective_scope

    assert task.task_brief["scope"]["allowed_roots"] == [str(repository)]
    assert effective_scope(task).allowed_roots == (workspace,)
    assert (tmp_path / "data" / "task-worktrees" / task.id).resolve() == Path(workspace).resolve()
    assert (Path(workspace) / "README.md").exists()
    isolation = WorktreeIsolation(repository)
    isolation.remove(task.id)

    # 删除 worktree 不会删除分支；再次创建必须复用原分支，不能用 -b 重建。
    recreated = isolation.create(task.id)
    assert recreated.resolve() == Path(workspace).resolve()
    assert (recreated / "README.md").exists()
    isolation.remove(task.id)

def test_shell_failure_replays_only_after_resource_changes(db_session, tmp_path, monkeypatch):
    from aiive.tools.local_shell import resolve_bash

    if not resolve_bash():
        pytest.skip("Bash is required")
    monkeypatch.setattr("aiive.task_runtime.runtime.MAX_RUN_WORK_CYCLES", 1)
    task = _task(db_session, _thread(db_session), task_brief={"scope": {"allowed_roots": [str(tmp_path)]}})
    read = ActionProposal(decision="action", capability_id="run_shell",
                          arguments={"cwd": str(tmp_path), "command": "cat probe.txt"})
    runtime = PersistentTaskRuntime(db_session, agent_executor=SequenceAgent(
        read, read, read, ActionProposal(decision="finish", summary="Read after file arrived."),
    ))
    assert runtime.run(task.id)["status"] == "queued"
    assert runtime.run(task.id)["status"] == "queued"
    assert db_session.query(AgentAction).filter_by(task_id=task.id).count() == 1
    (tmp_path / "probe.txt").write_text("ready", encoding="utf8")
    assert runtime.run(task.id)["status"] == "queued"
    assert runtime.run(task.id)["status"] == "succeeded"
    assert [action.status for action in db_session.query(AgentAction).filter_by(task_id=task.id)
            .order_by(AgentAction.sequence)] == ["failed", "succeeded"]


def test_worker_requeues_nine_slices_without_implicit_budgets(db_session):
    task = _task(db_session, _thread(db_session))
    agent = SequenceAgent(
        *(ActionProposal(decision="update_plan", plan=[]) for _ in range(72)),
        ActionProposal(decision="finish", summary="Made it through every slice"),
    )
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    for index in range(9):
        assert runtime.run(task.id)["continued"]
        assert TaskRepository(db_session).latest_checkpoint(task.id).reason == "run_work_cycle_limit"
        assert task.usage["model_calls"] == (index + 1) * 8
        assert "budget_pause" not in task.task_state
    assert runtime.run(task.id)["status"] == "succeeded"
    assert task.usage["runs"] == 10 and task.usage["model_calls"] == 73
    assert db_session.query(OutboxJob).filter(OutboxJob.job_type == "agent_task_run").count() == 9


def test_ready_action_executes_when_model_and_token_budget_reach_limit(db_session):
    task = _task(db_session, _thread(db_session), budgets={"max_model_calls": 1, "max_total_tokens": 15})
    result = PersistentTaskRuntime(db_session, agent_executor=SequenceAgent(
        ActionProposal(decision="action", capability_id="get_runtime_identity"),
    )).run(task.id)
    assert result["reason"] == "model_call_budget_exhausted"
    action = db_session.query(AgentAction).filter_by(task_id=task.id).one()
    assert action.status == "succeeded"
    assert db_session.query(TaskEvidence).filter_by(action_id=action.id).count() == 1
    assert task.usage["model_calls"] == 1 and task.usage["prompt_tokens"] == 10


@pytest.mark.parametrize("limit", [0, 1])
def test_finish_survives_last_action_and_token_allowance(db_session, limit):
    task = _task(db_session, _thread(db_session), budgets={"max_actions": limit, "max_total_tokens": 15 * (limit + 1)})
    proposals = [ActionProposal(decision="action", capability_id="get_runtime_identity")] * limit
    allowances = []

    class ObserveAllowance(SequenceAgent):
        def decide(self, task, capabilities):
            run = db_session.get(AgentRun, task.current_run_id)
            allowances.append(run.input_snapshot["action_batch_limit"])
            return super().decide(task, capabilities)

    result = PersistentTaskRuntime(db_session, agent_executor=ObserveAllowance(
        *proposals, ActionProposal(decision="finish", summary="The work is complete"),
    )).run(task.id)
    assert result["status"] == "succeeded"
    assert task.usage["actions"] == limit and task.usage["model_calls"] == limit + 1
    assert allowances == ([1, 0] if limit else [0])
    assert "budget_pause" not in task.task_state


def test_deadline_during_decision_preserves_ready_action_for_resume(db_session, monkeypatch):
    now = utcnow()
    deadline = now + timedelta(seconds=10)
    task = _task(db_session, _thread(db_session), budgets={"deadline_at": deadline.isoformat()})
    monkeypatch.setattr("aiive.task_runtime.runtime.utcnow", lambda: now)
    agent = SequenceAgent(ActionProposal(decision="action", capability_id="get_runtime_identity"))
    decide = agent.decide

    def response(*args):
        nonlocal now
        now = deadline
        return decide(*args)

    monkeypatch.setattr(agent, "decide", response)
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["reason"] == "deadline_exceeded" and result["wake_at"] is None
    action = db_session.query(AgentAction).filter_by(task_id=task.id).one()
    assert action.status == "ready"
    TaskRepository(db_session).resume(task.id, task.version, [], {})
    result = PersistentTaskRuntime(db_session, agent_executor=SequenceAgent(
        ActionProposal(decision="finish", summary="Continued after clearing deadline"),
    )).run(task.id)
    assert result["status"] == "succeeded" and action.status == "succeeded"


def test_tool_failure_limit_preserves_ready_actions(db_session, monkeypatch, tmp_path):
    readme = tmp_path / "README.md"
    readme.write_text("fixture", encoding="utf-8")
    dispatch = CapabilityBroker.dispatch

    def fail_first(broker, task, run, action, **kwargs):
        if action.sequence == 1:
            return {"ok": False, "error_type": "execution_failed", "error": "tool error"}
        return dispatch(broker, task, run, action, **kwargs)

    task = _task(db_session, _thread(db_session), budgets={"max_tool_failures": 1})
    monkeypatch.setattr(CapabilityBroker, "dispatch", fail_first)
    agent = SequenceAgent()
    monkeypatch.setattr(agent, "decide", lambda *_: AgentDecision(
        ActionProposal(decision="action", capability_id="get_runtime_identity"), "fake", {}, {}, [],
        additional_proposals=(ActionProposal(decision="action", capability_id="read_text_file",
                                              arguments={"path": str(readme)}),),
    ))
    task.task_brief = {**task.task_brief, "scope": {"allowed_roots": [str(tmp_path)]}}
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["reason"] == "tool_failure_budget_exhausted"
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence).all()
    assert [action.status for action in actions] == ["failed", "ready"]
    assert task.usage["tool_failures"] == 1
    assert db_session.query(TaskEvidence).filter_by(action_id=actions[0].id).count() == 1


@pytest.mark.parametrize(("replacement", "expected"), [
    (None, {"max_runs": 8, "max_model_calls": 10, "period": "day"}),
    ({}, {}),
    ({"max_actions": 0}, {"max_actions": 0}),
])
def test_resume_preserves_clears_or_replaces_budget(db_session, replacement, expected):
    repo = TaskRepository(db_session)
    task = _task(db_session, _thread(db_session))
    task.budgets = {"max_runs": 8, "max_model_calls": 10, "period": "day"}
    repo.transition_task(task, "blocked_user")
    assert repo.resume(task.id, task.version, [], replacement).budgets == expected
