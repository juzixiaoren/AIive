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
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import ValidationError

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
from aiive.task_runtime.control_failures import (
    control_replay_inputs, exception_receipt, observe_control_result, previous_control_rejection,
    remember_control_rejection,
)
from aiive.task_runtime.context_engine import ContextEngine
from aiive.task_runtime.conversation import ConversationStore
from aiive.task_runtime.evidence import EvidenceStore
from aiive.task_runtime.repository import (
    TaskRepository,
    reconcile_queued_tasks,
    recover_stale_tasks,
    utcnow,
)
from aiive.task_runtime.resource_locks import ResourceBusyError, ResourceLockService
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.task_runtime.schemas import ActionStatus, ControlDecision, TaskStatus, WorkspaceRequest
from aiive.task_runtime.tools import build_main_agent_registry
from aiive.task_runtime.watchers import WatcherService
from aiive.task_runtime.work_read_model import WorkReadModel
from aiive.task_runtime.workspace import WorkspaceManager
from aiive.task_runtime.worktree import WorktreeIsolation
from tests.support import ScriptedWorkerAgent, worker_call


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
    from tests.support import FakeLLMClient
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
                   "stop_reason": "agent_validation_exhausted"}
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
        assert response["stop_reason"] == "agent_validation_exhausted"
        assert "budgets" not in response and "budget_exhausted" not in response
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


def test_create_task_via_api_and_main_agent_has_no_budget(db_session) -> None:
    from aiive.api.routes_agent_tasks import CreateAgentTaskRequest, create_agent_task
    from aiive.context.run_context import RunContext
    from aiive.tools.langchain_adapter import build_langchain_tools

    thread = _thread(db_session)
    created = create_agent_task(CreateAgentTaskRequest(thread_id=thread.id, goal="完成测试任务"), db_session)
    assert "budgets" not in created and "budget_pause" not in (created.get("task_state") or {})
    delegate = build_langchain_tools(
        build_main_agent_registry(), RunContext(thread_id=thread.id, trace_id="delegate"), ["delegate_task"],
    )[0]
    delegated = json.loads(delegate.invoke({"goal": "完成测试任务"}))
    task = db_session.get(AgentTask, delegated["task_id"])
    assert "budget_pause" not in task.task_state
    assert not hasattr(task, "budgets")


def test_delegate_task_exposes_only_user_intent_parameters() -> None:
    """主 Agent 可见的委派参数只含用户意图类（target_node_id / capability_gap_task_id 暂留，见评审 1.11）。"""
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from aiive.tools.langchain_adapter import build_langchain_tools

    delegate = build_langchain_tools(build_main_agent_registry(), visible_tool_ids=["delegate_task"])[0]
    parameters = convert_to_openai_tool(delegate)["function"]["parameters"]["properties"]
    assert set(parameters) == {
        "goal", "constraints", "acceptance_criteria", "read_only", "publish_pr", "promote", "rollback",
        "target_node_id", "capability_gap_task_id",
    }


def test_usage_is_pure_statistics_and_never_stops_the_task(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    task.usage = {**task.usage, "runs": 200, "model_calls": 300, "actions": 500,
                  "tool_failures": 10, "prompt_tokens": 300_000}
    db_session.flush()
    result = PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(worker_call("get_runtime_identity", {}), worker_call('finish', {'summary': "已取得结果"}))).run(task.id)
    assert result["status"] == "succeeded"
    assert task.usage["actions"] == 501 and task.usage["runs"] == 201 and task.usage["model_calls"] == 303
    assert "cost_usd" not in task.usage


def test_main_agent_can_read_own_task_evidence_only(db_session) -> None:
    from aiive.context.run_context import RunContext
    from aiive.tools.langchain_adapter import build_langchain_tools

    thread = _thread(db_session)
    other_thread = _thread(db_session)
    task = _task(db_session, thread, task_brief={"scope": {"allowed_capabilities": ["echo"]}})
    report = PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(worker_call("echo", {"message": "evidence"}), worker_call('finish', {'summary': "已取得结果"}))).run(task.id)["report"]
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
    agent = ScriptedWorkerAgent(worker_call("get_runtime_identity", {}), worker_call('finish', {'summary': "时间读取完成", 'report_status': "succeeded"}))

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

    agent = ScriptedWorkerAgent(worker_call("get_runtime_identity", {}), worker_call('finish', {'summary': "identity verified"}))
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    db_session.refresh(task)
    assert result["status"] == TaskStatus.SUCCEEDED.value
    assert task.executor_type == "agent"
    assert task.usage["model_calls"] == 3  # 动作决策 + finish + 报告生成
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
    agent = ScriptedWorkerAgent(worker_call(action["capability_id"], action.get("arguments") or {}), worker_call('finish', {'summary': "read"}))
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    evidence = db_session.query(TaskEvidence).filter(TaskEvidence.task_id == task.id).one()
    conversation_events = [
        item["event_type"] for item in TaskRepository(db_session).detail(task, include_events=True)["events"]
        if item["visibility"] == "conversation"
    ]

    assert result["status"] == TaskStatus.SUCCEEDED.value
    assert "task-only file content" in evidence.summary
    assert all(not event.startswith("action_") for event in conversation_events)


def test_worker_context_carries_only_delegated_conversation_material(db_session) -> None:
    thread = _thread(db_session)
    db_session.add(Event(
        trace_id="trace", thread_id=thread.id, event_type="user_message",
        payload={"content": "CONVERSATION_SECRET_MUST_NOT_ENTER_TASK"},
    ))
    task = _task(db_session, thread)
    agent = ScriptedWorkerAgent(worker_call('finish', {'summary': "done", 'report_status': "succeeded"}))

    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    model_input = str(agent.contexts[0])
    assert "CONVERSATION_SECRET_MUST_NOT_ENTER_TASK" not in model_input
    assert f"【任务】{task.goal}" in model_input


def test_task_context_bounds_large_state_and_tools_are_bound_natively(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    task.task_state = {"plan": ["p" * 20_000]}
    db_session.flush()
    agent = ScriptedWorkerAgent(worker_call('finish', {'summary': "done"}))

    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    db_session.expire_all()
    stored = db_session.get(type(task), task.id)
    context = json.dumps(ContextEngine(db_session).task_context(stored), ensure_ascii=False, default=str)
    assert len(context) < 10_000
    assert context.count("p" * 5000) == 1
    names = {definition["function"]["name"] for definition in agent.tools[0]}
    assert {"read_task_evidence", "task_finish", "task_ask_user", "task_search_capabilities"} <= names


def test_worker_model_context_uses_user_timezone(db_session, monkeypatch) -> None:
    from aiive.config import settings

    monkeypatch.setattr(settings, "aiive_user_timezone", "")
    task = _task(db_session, _thread(db_session), task_brief={"initial_input": {"user_timezone": "Asia/Shanghai"}})
    task.created_at = datetime(2026, 11, 25, 11)
    db_session.flush()

    temporal = ContextEngine(db_session).task_context(task)["temporal"]

    assert temporal["task_created_at"] == "2026-11-25T19:00:00+08:00"
    assert temporal["current_time"].endswith("+08:00")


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
    agent = ScriptedWorkerAgent(worker_call(approved_tool, {"path": str(target), "scope_id": "test_artifacts", "mode": "trash"}))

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
        agent_executor=ScriptedWorkerAgent(worker_call('finish', {'summary': "审批后的动作已执行", 'report_status': "succeeded"})),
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
    PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(worker_call(approved_tool, {"path": str(target), "scope_id": "test_artifacts", "mode": "trash"}))).run(task.id)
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
    PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(worker_call(approved_tool, {"path": str(target), "scope_id": "test_artifacts", "mode": "trash"}))).run(task.id)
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
    PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(worker_call(approved_tool, {"path": str(target), "scope_id": "test_artifacts", "mode": "trash"}))).run(task.id)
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

    proposal = worker_call(task.task_brief["initial_input"]["deterministic_action"]["capability_id"], task.task_brief["initial_input"]["deterministic_action"].get("arguments") or {})
    result = PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(proposal)).run(task.id)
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
    agent = ScriptedWorkerAgent(worker_call("get_runtime_identity", {}), worker_call("get_runtime_identity", {}), worker_call('finish', {'summary': "多阶段任务完成", 'report_status': "succeeded"}))

    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    detail = TaskRepository(db_session).detail(task, include_events=True)

    assert result["status"] == TaskStatus.SUCCEEDED.value
    assert [item["sequence"] for item in detail["actions"]] == [1, 2]
    assert all(item["status"] == ActionStatus.SUCCEEDED.value for item in detail["actions"])
    assert len(detail["runs"]) == 1
    assert any(item["event_type"] == "task_completed" for item in detail["events"])


def test_worker_sees_real_tool_results_in_its_conversation(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    agent = ScriptedWorkerAgent(worker_call("get_runtime_identity", {}), worker_call("get_runtime_identity", {}), worker_call('finish', {'summary': "多阶段任务完成", 'report_status': "succeeded"}))

    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    conversation = ConversationStore(TaskRepository(db_session), db_session.get(type(task), task.id)).load()
    kinds = [type(message).__name__ for message in conversation]
    assert kinds.count("AIMessage") == 3 and kinds.count("ToolMessage") == 3  # 含 finish 的结果
    assert kinds[:4] == ["HumanMessage", "AIMessage", "ToolMessage", "AIMessage"]
    actions = db_session.query(AgentAction).filter(AgentAction.task_id == task.id).order_by(AgentAction.sequence).all()
    calls = [call for message in conversation if isinstance(message, AIMessage) for call in message.tool_calls]
    assert [call["id"] for call in calls[:2]] == [action.tool_call_id for action in actions]
    # 第二次模型调用看到的是自己上一轮的调用与真实结果，而不是重新拼装的快照。
    second = agent.contexts[1]
    assert isinstance(second[-1], ToolMessage) and second[-1].tool_call_id == calls[0]["id"]
    assert json.loads(second[-1].content)["evidence_id"]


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


def test_repeated_broker_rejection_blocks_replay_and_continues(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    proposal = worker_call("web_search", {"query": "blocked"})
    agent = ScriptedWorkerAgent(proposal, proposal, worker_call('finish', {'summary': "Tried alternatives.", 'report_status': "partial"}))
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["status"] == "partial" and not result["report"].get("stop_reason")
    assert task.usage["model_calls"] == 4  # 两次被拒决策 + finish + 报告生成
    # 两次越权调用都在对应调用上得到可操作的失败结果，且不会执行任何操作。
    assert db_session.query(AgentAction).filter_by(task_id=task.id).count() == 0
    replies = [json.loads(message.content) for message in agent.contexts[2] if type(message).__name__ == "ToolMessage"]
    assert [item["error_type"] for item in replies[:2]] == ["policy_denied", "policy_denied"]
    assert all(item["instruction"] for item in replies[:2])


def test_unknown_tool_call_is_returned_without_action(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    proposal = worker_call("missing_action_probe", {"query": "blocked"})
    agent = ScriptedWorkerAgent(proposal, worker_call('finish', {'summary': "Tried alternatives.", 'report_status': "partial"}))
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["status"] == "partial"
    assert db_session.query(AgentAction).filter_by(task_id=task.id).count() == 0
    error = next(json.loads(message.content) for message in agent.contexts[1] if type(message).__name__ == "ToolMessage")
    assert error["error_type"] == "unknown_tool" and error["instruction"]


def test_invalid_tool_arguments_return_actionable_errors(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    proposal = worker_call("get_runtime_identity", {"unexpected": 1})
    agent = ScriptedWorkerAgent(proposal, worker_call('finish', {'summary': "corrected"}))
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    assert result["status"] == "succeeded"
    error = next(json.loads(message.content) for message in agent.contexts[1]
                 if type(message).__name__ == "ToolMessage")
    assert error["error_type"] == "argument_validation_error"
    assert error["issues"][0]["path"] == "unexpected" and error["issues"][0]["code"] == "extra_forbidden"


def test_denied_action_can_recover_with_different_resource(db_session, tmp_path) -> None:
    source = tmp_path / "available.txt"
    source.write_text("inside scope", encoding="utf-8")
    task = _task(db_session, _thread(db_session), task_brief={"scope": {
        "allowed_roots": [str(tmp_path)], "allowed_capabilities": ["read_text_file"],
    }})
    agent = ScriptedWorkerAgent(worker_call("read_text_file", {"path": str(tmp_path.parent / "other.txt")}), worker_call("read_text_file", {"path": str(source)}), worker_call('finish', {'summary': "read authorized file"}))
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
        "required_capabilities": ["missing_action_probe"],
        "scope": {"capability_policy": "unified"},
    })
    agent = ScriptedWorkerAgent(worker_call('describe_capability', {'capability_id': "missing_action_probe"}), worker_call('ask_user', {'question': "Which source may I use?"}))
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["status"] == "blocked_user"
    assert task.usage["model_calls"] == 2


def test_standard_allows_safe_delete_of_one_workspace_file(db_session, tmp_path) -> None:
    path = tmp_path / "old.txt"
    path.write_text("remove", encoding="utf-8")
    task = _task(db_session, _thread(db_session), task_brief={"scope": {
        "allowed_roots": [str(tmp_path)], "allowed_capabilities": ["safe_delete"],
    }})
    agent = ScriptedWorkerAgent(worker_call("safe_delete", {"path": str(path)}), worker_call('finish', {'summary': "deleted"}))
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    assert runtime.run(task.id)["status"] == "succeeded"
    assert not path.exists()
    assert db_session.query(ApprovalRequest).filter_by(task_id=task.id).count() == 0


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
    agent = ScriptedWorkerAgent(worker_call("desktop_fs_write_text", {"path": first, "content": "new"}), worker_call("desktop_fs_move", {"source": first, "destination": second}), worker_call("desktop_fs_delete", {"path": second}), worker_call("desktop_exec", {"command": "rm local.txt", "cwd": root}), worker_call('finish', {'summary': "finished"}))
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
    agent = ScriptedWorkerAgent(worker_call("edit_file", {
            "path": str(target), "old_text": "original", "new_text": "patched",
        }), worker_call('finish', {'summary': "workspace patched", 'report_status': "partial"}))
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    result = runtime.run(task.id)
    assert result["status"] == "partial"
    edited = Path(task.task_state["workspaces"]["backend"]["path"]) / target.relative_to(source)
    assert edited.read_text(encoding="utf-8") == "patched"
    assert target.read_text(encoding="utf-8") == "original"
    assert db_session.query(ApprovalRequest).filter_by(task_id=task.id).count() == 0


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
        agent_executor=ScriptedWorkerAgent(worker_call('finish', {'summary': "隔离任务完成", 'report_status': "succeeded"})),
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
    # 每个 Run 只做一轮模型决策，用多次 Run 验证重放与恢复。
    monkeypatch.setattr("aiive.task_runtime.runtime.MAX_RUN_WORK_CYCLES", 1)
    task = _task(db_session, _thread(db_session), task_brief={"scope": {"allowed_roots": [str(tmp_path)]}})
    read = worker_call("run_shell", {"cwd": str(tmp_path), "command": "cat probe.txt"})
    runtime = PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(read, read, read, worker_call('finish', {'summary': "Read after file arrived."})))
    assert runtime.run(task.id)["status"] == "queued"
    assert runtime.run(task.id)["status"] == "queued"
    assert db_session.query(AgentAction).filter_by(task_id=task.id).count() == 2  # 执行失败 + 同样参数被拦截
    (tmp_path / "probe.txt").write_text("ready", encoding="utf8")
    assert runtime.run(task.id)["status"] == "queued"
    assert runtime.run(task.id)["status"] == "succeeded"
    assert [action.status for action in db_session.query(AgentAction).filter_by(task_id=task.id)
            .order_by(AgentAction.sequence)] == ["failed", "failed", "succeeded"]


def test_worker_requeues_after_run_cycle_limit_without_losing_conversation(db_session):
    task = _task(db_session, _thread(db_session))
    agent = ScriptedWorkerAgent(*(worker_call("update_plan", {"plan": ["step"]}) for _ in range(8)), worker_call("finish", {"summary": "Continued in a new run"}))
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)

    assert runtime.run(task.id)["continued"] is True
    assert TaskRepository(db_session).latest_checkpoint(task.id).reason == "run_work_cycle_limit"
    assert task.usage["model_calls"] == 8 and task.status == TaskStatus.QUEUED.value
    # 新 Run 不重建上下文：模型仍看到上一段对话里的全部调用与结果。
    assert runtime.run(task.id)["status"] == "succeeded"
    first_round = [message for message in agent.contexts[8] if type(message).__name__ in {"AIMessage", "ToolMessage"}]
    assert len(first_round) == 16 and task.usage["runs"] == 2 and task.usage["model_calls"] == 10
    assert db_session.query(OutboxJob).filter(OutboxJob.job_type == "agent_task_run").count() == 1


def _workspace_call(path: Path):
    return worker_call("request_workspace", {"workspace_request": {"resource": "directory", "root": str(path)}})


def _control_receipts(db_session, task):
    return [row.payload for row in db_session.query(AgentTaskEvent).filter_by(
        task_id=task.id, event_type="worker_context",
    ).order_by(AgentTaskEvent.sequence)]


@pytest.mark.parametrize("sibling", ["plan", "failing_action", "successful_action", "repeated_read"])
def test_worker_control_scope_replay_waits_for_batch_across_runs(db_session, tmp_path, monkeypatch, sibling):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    (allowed / "data.txt").write_text("evidence", encoding="utf-8")
    denied = tmp_path / "denied"
    denied.mkdir()
    task = _task(db_session, _thread(db_session), task_brief={"scope": {"allowed_roots": [str(allowed)]}})
    calls = []
    register_request = WorkspaceManager.register_request

    def counted_register(manager, task, request, **kwargs):
        calls.append(request.root)
        return register_request(manager, task, request, **kwargs)

    monkeypatch.setattr(WorkspaceManager, "register_request", counted_register)
    if sibling == "plan":
        independent = worker_call("update_plan", {"plan": ["step"]})
    elif sibling == "failing_action":
        def fail_action(*args, **kwargs):
            return {"ok": False, "error_type": "execution_failed", "error": "tool error"}

        monkeypatch.setattr(CapabilityBroker, "dispatch", fail_action)
        independent = worker_call("get_runtime_identity")
    else:
        independent = worker_call("read_text_file", {"path": str(allowed / "data.txt")})
    useful_sibling = sibling == "successful_action"
    plan = worker_call("update_plan", {"plan": ["step"]})
    agent = ScriptedWorkerAgent(
        [plan, independent] if sibling == "repeated_read" else plan,
        *[plan for _ in range(6)],
        _workspace_call(denied), [_workspace_call(denied / ".." / "denied"), independent],
        *([worker_call("finish", {"summary": "Read the authorized file"})] if useful_sibling else []),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["continued"] is True
    first = _control_receipts(db_session, task)[-1]
    assert (first["ok"], first["error_type"], first["retryable"], first["state_changed"]) == (
        False, "workspace_scope_denied", False, False,
    )
    assert first["instruction"] and not first["progress_observed"]
    assert "validation_failures" not in task.task_state
    saved_roots = [item["root"] for item in task.task_brief["workspace_requests"]]
    assert saved_roots == ([str(allowed)] if sibling == "repeated_read" else [])

    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    repeat = next(receipt for receipt in _control_receipts(db_session, task) if receipt.get("repeated"))
    assert not repeat["ok"] and not repeat["progress_observed"]
    assert calls == [str(denied)]
    expected_calls = 9 if sibling in {"failing_action", "repeated_read"} else 10
    assert task.usage["control_rejections"] == 2 and task.usage["control_calls"] == expected_calls
    expected_actions = {
        "plan": [], "failing_action": ["failed"], "successful_action": ["succeeded"],
        "repeated_read": ["succeeded", "succeeded"],
    }[sibling]
    assert task.usage["actions"] == len(expected_actions)
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence).all()
    assert [action.status for action in actions] == expected_actions
    for action in actions:
        assert db_session.query(TaskEvidence).filter_by(action_id=action.id).first() is not None
    if useful_sibling:
        assert result["status"] == "succeeded"
        assert "stop_reason" not in task.report
    else:
        assert result["status"] == ("partial" if sibling == "repeated_read" else "failed")
        assert task.report["stop_reason"] == "deterministic_rejection"
    view = WorkReadModel(db_session).work_view(task.id)["task"]
    assert view["usage"] == {"actions": len(expected_actions), "control_calls": expected_calls, "control_rejections": 2}
    assert view["report"]["stop_reason"] == task.report.get("stop_reason")


@pytest.mark.parametrize("change", ["scope", "configured_root"])
def test_control_rejection_is_reassessed_after_environment_change(db_session, tmp_path, monkeypatch, change):
    from aiive.config import settings

    root = tmp_path / "requested"
    monkeypatch.setattr(settings, "aiive_task_local_roots", [str(root)])
    task = _task(db_session, _thread(db_session), task_brief={
        "scope": {"allowed_roots": [], "resolve_roots": change == "configured_root"},
    })
    agent = ScriptedWorkerAgent(
        _workspace_call(root), *[worker_call("update_plan") for _ in range(7)],
        _workspace_call(root), worker_call("finish"),
    )
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    assert runtime.run(task.id)["continued"]
    root.mkdir()
    if change == "scope":
        task.task_brief = {**task.task_brief, "scope": {**task.task_brief["scope"], "allowed_roots": [str(root)]}}
        db_session.commit()
    assert runtime.run(task.id)["status"] == "succeeded"
    first, second = (r for r in _control_receipts(db_session, task) if r["control"] == "task_request_workspace")
    assert first["error_type"] == "workspace_scope_denied"
    assert second["ok"] and second["progress_observed"] and second["workspace"]["status"] == "ready"
    assert task.usage["control_rejections"] == 1


def test_registered_workspace_can_recover_from_a_temporary_failure(db_session, tmp_path, monkeypatch):
    root = tmp_path / "missing"
    task = _task(db_session, _thread(db_session), task_brief={"scope": {"allowed_roots": [str(root)]}})
    original = WorkspaceManager._ensure_one
    calls = []

    def make_available_after_two_attempts(*args):
        calls.append(args[2].root)
        if len(calls) == 3:
            root.mkdir()
        return original(*args)

    monkeypatch.setattr(WorkspaceManager, "_ensure_one", staticmethod(make_available_after_two_attempts))
    agent = ScriptedWorkerAgent(*[_workspace_call(root) for _ in range(3)], worker_call("finish"))
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    first, second, third = _control_receipts(db_session, task)[:3]
    assert first["error_type"] == second["error_type"] == "workspace_initialization_unavailable"
    assert first["retryable"] and second["retryable"] and not second.get("repeated")
    assert first["state_changed"] and not second["state_changed"] and third["progress_observed"]
    assert not first["progress_observed"] and not second["progress_observed"]
    assert calls == [str(root)] * 3
    assert task.usage["control_calls"] == 4 and task.usage["control_rejections"] == 2


@pytest.mark.parametrize("control", ["watch", "describe_capability"])
def test_repeated_control_scope_denial_ends_without_an_action(db_session, tmp_path, control):
    task = _task(db_session, _thread(db_session))
    if control == "watch":
        call = worker_call(control, {"watch": {"watch_type": "file", "config": {"path": str(tmp_path / "denied")}}})
        expected_error = "watch_scope_denied"
    else:
        call = worker_call(control, {"capability_id": "read_document"})
        expected_error = "capability_scope_denied"
    agent = ScriptedWorkerAgent(call, call)
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "failed"
    first, repeat = _control_receipts(db_session, task)
    assert first["error_type"] == repeat["error_type"] == expected_error
    assert not first.get("repeated") and repeat["repeated"]
    assert task.report["stop_reason"] == "deterministic_rejection"
    assert task.usage["control_calls"] == task.usage["control_rejections"] == 2
    assert task.usage["actions"] == 0


def test_repeated_finish_without_required_claim_uses_original_verification_receipt(db_session):
    task = _task(db_session, _thread(db_session), task_brief={"verification_contract": {"criteria": [{
        "id": "judgment", "description": "Check the deliverable", "verification": "agent_judgment", "required": True,
    }]}})
    agent = ScriptedWorkerAgent(worker_call("finish"), worker_call("finish", {"summary": "Tried a new summary"}))
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "failed"
    assert db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="verification_rejected").count() == 1
    assert _control_receipts(db_session, task)[-1]["repeated"]
    assert "required_criterion_missing:judgment" in task.report["unresolved"]


@pytest.mark.parametrize("status", ["partial", "failed"])
def test_worker_can_finish_after_distinct_unproductive_attempts(db_session, tmp_path, status):
    (tmp_path / "useful.txt").write_text("an available fragment", encoding="utf-8")
    task = _task(db_session, _thread(db_session), task_brief={"scope": {"allowed_roots": [str(tmp_path)]}})
    attempt_summary = "尝试读取缺失文件、查询不存在的能力和搜索无匹配的 Skill。三条路径均无法获得主文件。"
    unresolved = ["主文件缺失，待提供原文件后从附件读取继续。"]
    agent = ScriptedWorkerAgent(
        *([worker_call("read_text_file", {"path": str(tmp_path / "useful.txt")})] if status == "partial" else []),
        worker_call("read_text_file", {"path": str(tmp_path / "missing.txt")}),
        worker_call("describe_capability", {"capability_id": "nonexistent-retrieval-tool"}),
        worker_call("search_skills", {"query": "nonexistent-retrieval-skill"}),
        worker_call("finish", {"report_status": "succeeded", "stop_reason": "no_progress"}),
        worker_call("finish", {"report_status": status, "stop_reason": "no_progress",
                               "summary": attempt_summary, "unresolved": unresolved}),
        report="已核对可用回执。",
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == status
    rejected_request = json.loads(agent.contexts[-1][-1].content)
    assert rejected_request["error_type"] == "argument_validation_error"
    assert any("stop_reason requires" in issue["message"] for issue in rejected_request["issues"])
    assert len(agent.report_outcomes) == 1 and task.report["stop_reason"] == "no_progress"
    assert attempt_summary in task.report["summary"] and task.report["unresolved"] == unresolved
    assert "validation_failures" not in task.task_state
    assert all(not item["progress_observed"] for item in _control_receipts(db_session, task))


def test_tool_failure_in_batch_does_not_block_sibling_call(db_session, monkeypatch, tmp_path):
    readme = tmp_path / "README.md"
    readme.write_text("fixture", encoding="utf-8")
    dispatch = CapabilityBroker.dispatch

    def fail_first(broker, task, run, action, **kwargs):
        if action.capability_id == "get_runtime_identity":
            return {"ok": False, "error_type": "execution_failed", "error": "tool error"}
        return dispatch(broker, task, run, action, **kwargs)

    task = _task(db_session, _thread(db_session))
    monkeypatch.setattr(CapabilityBroker, "dispatch", fail_first)
    agent = ScriptedWorkerAgent([
        worker_call("get_runtime_identity"),
        worker_call("read_text_file", {"path": str(readme)}),
    ], worker_call('finish', {'summary': "One failed, one read"}))
    task.task_brief = {**task.task_brief, "scope": {"allowed_roots": [str(tmp_path)]}}
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["status"] == "succeeded"
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence).all()
    assert [action.status for action in actions] == ["failed", "succeeded"]
    assert task.usage["tool_failures"] == 1
    assert db_session.query(TaskEvidence).filter_by(action_id=actions[0].id).count() == 1
    replies = [message for message in agent.contexts[1] if type(message).__name__ == "ToolMessage"]
    assert [message.status for message in replies] == ["error", "success"]


def test_resume_moves_blocked_task_back_to_queue_without_budget(db_session):
    repo = TaskRepository(db_session)
    task = _task(db_session, _thread(db_session))
    task.task_state = {**task.task_state, "budget_pause": {"reason": "legacy"}, "execution_pause": {"reason": "x"}}
    db_session.flush()
    repo.transition_task(task, "blocked_user")
    resumed = repo.resume(task.id, task.version, [])
    assert resumed.status == TaskStatus.QUEUED.value
    assert "budget_pause" not in resumed.task_state and "execution_pause" not in resumed.task_state


def _read_write_workspace_call(path: Path):
    return worker_call("request_workspace", {"workspace_request": {
        "resource": "directory", "root": str(path), "access": "read_write",
    }})


@pytest.mark.parametrize("contents", [("same", "same"), ("first", "second")])
def test_repeated_control_rejection_with_noop_write_still_terminates(db_session, tmp_path, contents):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    target = allowed / "result.txt"
    target.write_text("initial", encoding="utf-8")
    denied = tmp_path / "denied"
    denied.mkdir()
    task = _task(db_session, _thread(db_session), task_brief={"scope": {
        "allowed_roots": [str(allowed)], "capability_policy": "unified",
    }})
    first, second = contents
    write = worker_call("write_file", {"path": "result.txt", "content": second})
    agent = ScriptedWorkerAgent(
        _read_write_workspace_call(allowed),
        [_workspace_call(denied), worker_call("write_file", {"path": "result.txt", "content": first})],
        [_workspace_call(denied), write],
        worker_call("finish", {"summary": "写操作已实际改变文件后交付。"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    if first == second:
        assert result["status"] == "partial"
        assert task.report["stop_reason"] == "deterministic_rejection"
    else:
        assert result["status"] == "succeeded"
        assert "stop_reason" not in task.report
    assert target.read_text(encoding="utf-8") == second


def test_history_read_in_rejected_batch_prevents_early_stop(db_session, tmp_path):
    task = _task(db_session, _thread(db_session))
    denied = tmp_path / "denied"
    denied.mkdir()
    rejected = _workspace_call(denied)
    agent = ScriptedWorkerAgent(
        rejected,
        [rejected, worker_call("read_history", {"after_sequence": 0})],
        worker_call("finish", {"summary": "已读取历史并继续。"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    assert "stop_reason" not in task.report
    assert any(receipt.get("progress_observed") for receipt in _control_receipts(db_session, task))


def test_observe_control_result_task_read_history(db_session):
    task = _task(db_session, _thread(db_session))
    first = {"ok": True, "events": [{"sequence": 1, "event_type": "x", "preview": "a"}], "next_sequence": None}
    assert observe_control_result(task, "task_read_history", first) is True
    assert observe_control_result(task, "task_read_history", first) is False
    assert observe_control_result(task, "task_read_history",
                                  {"ok": True, "events": [], "next_sequence": None}) is False
    page = {"ok": True, "events": [{"sequence": 7, "event_type": "x", "preview": "b"}], "next_sequence": 7}
    assert observe_control_result(task, "task_read_history", page) is True
    cursor_only = {"ok": True, "events": first["events"], "next_sequence": 99}
    assert observe_control_result(task, "task_read_history", cursor_only) is False


@pytest.mark.parametrize("payload", [
    {"report_status": "partial", "stop_reason": "no_progress", "unresolved": ["仍缺输入"]},
    {"report_status": "failed", "stop_reason": "no_progress", "summary": "已尝试三条路径"},
    {"report_status": "succeeded", "stop_reason": "no_progress", "summary": "已尝试", "unresolved": ["仍缺输入"]},
])
def test_active_stop_report_rejects_incomplete_fields(payload):
    with pytest.raises(ValidationError):
        ControlDecision.model_validate({"decision": "finish", **payload})


@pytest.mark.parametrize("status", ["partial", "failed"])
def test_active_stop_report_accepts_complete_fields(status):
    decision = ControlDecision.model_validate({
        "decision": "finish", "report_status": status, "stop_reason": "no_progress",
        "summary": "已尝试三条路径", "unresolved": ["仍缺输入"],
    })
    assert decision.report_status == status and decision.stop_reason == "no_progress"


def test_regular_success_report_does_not_require_stop_fields():
    decision = ControlDecision.model_validate({"decision": "finish", "summary": "已交付"})
    assert decision.report_status == "succeeded" and decision.stop_reason is None


def test_workspace_replacement_rejection_uses_action_state_fingerprint(db_session, tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    task = _task(db_session, _thread(db_session), task_brief={"scope": {"allowed_roots": [str(root)]}})
    WorkspaceManager(db_session).register_request(
        task, WorkspaceRequest(resource="directory", root=str(root), workspace_id="old", access="read_write"),
    )
    task.task_state = {**(task.task_state or {}), "workspaces": {
        "old": {"status": "failed", "path": str(root), "request_root": str(root), "isolation": "shared"},
    }}
    db_session.commit()
    proposal = ControlDecision.model_validate({
        "decision": "request_workspace", "replace_workspace_id": "old",
        "workspace_request": {"resource": "directory", "root": str(root), "access": "read_write"},
    })
    receipt = exception_receipt(ValueError("workspace_replacement_requires_failed_unused_workspace"))
    assert receipt["error_type"] == "workspace_request_rejected" and receipt["retryable"] is False
    inputs = control_replay_inputs(db_session, task, proposal)
    assert inputs is not None
    assert remember_control_rejection(task, inputs, receipt) is True
    assert previous_control_rejection(task, inputs) is not None

    repo = TaskRepository(db_session)
    _, run = repo.start_run(task.id, trigger="test")
    action = repo.create_action(
        task=task, run=run, capability_id="write_file", arguments={"path": "x"},
        descriptor_hash="definition", risk_level="low", requires_approval=False, workspace_id="old",
    )
    repo.transition_action(action, "validated")
    repo.transition_action(action, "ready")
    db_session.commit()
    changed_inputs = control_replay_inputs(db_session, task, proposal)
    assert changed_inputs != inputs
    assert previous_control_rejection(task, changed_inputs) is None


def _dispatch_with_results(monkeypatch, capability_id: str, results: list[dict]) -> None:
    original = CapabilityBroker.dispatch
    remaining = list(results)

    def dispatch(broker, task, run, action, **kwargs):
        if action.capability_id == capability_id:
            return remaining.pop(0) if remaining else results[-1]
        return original(broker, task, run, action, **kwargs)

    monkeypatch.setattr(CapabilityBroker, "dispatch", dispatch)


def test_repeated_control_rejection_with_successful_safe_delete_continues(db_session, tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    first = allowed / "first.txt"
    second = allowed / "second.txt"
    first.write_text("first", encoding="utf-8")
    second.write_text("second", encoding="utf-8")
    denied = tmp_path / "denied"
    denied.mkdir()
    task = _task(db_session, _thread(db_session), task_brief={"scope": {
        "allowed_roots": [str(allowed)], "capability_policy": "unified",
    }})
    rejected = _workspace_call(denied)
    agent = ScriptedWorkerAgent(
        _read_write_workspace_call(allowed),
        [rejected, worker_call("safe_delete", {"path": str(first)})],
        [rejected, worker_call("safe_delete", {"path": str(second)})],
        worker_call("finish", {"summary": "已删除两个文件。"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    assert "stop_reason" not in task.report
    assert not first.exists() and not second.exists()


def test_repeated_control_rejection_with_denied_safe_delete_still_terminates(db_session, tmp_path):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    denied = tmp_path / "denied"
    denied.mkdir()
    outside = denied / "keep.txt"
    outside.write_text("keep", encoding="utf-8")
    task = _task(db_session, _thread(db_session), task_brief={"scope": {
        "allowed_roots": [str(allowed)], "capability_policy": "unified",
    }})
    rejected = _workspace_call(denied)
    delete = worker_call("safe_delete", {"path": str(outside)})
    agent = ScriptedWorkerAgent(
        _read_write_workspace_call(allowed),
        [rejected, delete],
        [rejected, delete],
        worker_call("finish", {"summary": "不应到达"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "failed"
    assert task.report["stop_reason"] == "deterministic_rejection"
    assert outside.exists()


def _shell_receipt(stdout: str, *, changed: bool = False) -> dict:
    return {"ok": True, "result": {
        "ok": True, "exit_code": 0, "stdout": stdout, "stderr": "", "changed": changed,
        "duration_ms": 1, "execution_id": "volatile", "artifact_id": "volatile",
    }}


def test_shell_new_output_without_workspace_change_prevents_early_stop(db_session, tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    denied = tmp_path / "denied"
    denied.mkdir()
    task = _task(db_session, _thread(db_session), task_brief={"scope": {
        "allowed_roots": [str(allowed)], "capability_policy": "unified",
    }})
    _dispatch_with_results(monkeypatch, "run_shell", [
        _shell_receipt("PASS first"), _shell_receipt("PASS second"),
    ])
    rejected = _workspace_call(denied)
    shell = worker_call("run_shell", {"command": "pytest tests/unit/backend -q"})
    agent = ScriptedWorkerAgent(
        _read_write_workspace_call(allowed),
        [rejected, shell],
        [rejected, shell],
        worker_call("finish", {"summary": "测试有新的输出。"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    assert "stop_reason" not in task.report


@pytest.mark.parametrize("stdout", ["SAME", ""])
def test_repeated_shell_result_does_not_bypass_termination(db_session, tmp_path, monkeypatch, stdout):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    denied = tmp_path / "denied"
    denied.mkdir()
    task = _task(db_session, _thread(db_session), task_brief={"scope": {
        "allowed_roots": [str(allowed)], "capability_policy": "unified",
    }})
    _dispatch_with_results(monkeypatch, "run_shell", [_shell_receipt(stdout), _shell_receipt(stdout)])
    rejected = _workspace_call(denied)
    shell = worker_call("run_shell", {"command": "echo repeated"})
    agent = ScriptedWorkerAgent(
        _read_write_workspace_call(allowed),
        [rejected, shell],
        [rejected, shell],
        worker_call("finish", {"summary": "不应到达"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "partial"
    assert task.report["stop_reason"] == "deterministic_rejection"


def test_shell_artifact_hash_determines_new_observation(db_session):
    from aiive.db.models import TaskArtifact

    task = _task(db_session, _thread(db_session))
    repo = TaskRepository(db_session)
    _, run = repo.start_run(task.id, trigger="test")
    previous = repo.create_action(
        task=task, run=run, capability_id="run_shell", arguments={"command": "pytest"},
        descriptor_hash="definition", risk_level="low", requires_approval=False,
    )
    current = repo.create_action(
        task=task, run=run, capability_id="run_shell", arguments={"command": "pytest"},
        descriptor_hash="definition", risk_level="low", requires_approval=False,
    )
    previous.status = ActionStatus.SUCCEEDED.value
    current.status = ActionStatus.SUCCEEDED.value
    observation = {"ok": True, "result": {"ok": True, "exit_code": 0, "stdout": "same", "changed": False,
                                          "output_artifacts": {"stdout": {"artifact_id": "random-a"}}}}
    store = EvidenceStore()
    store.capture_result(db_session, task_id=task.id, run_id=run.id, action=previous, result=observation)
    store.capture_result(db_session, task_id=task.id, run_id=run.id, action=current, result=observation)
    db_session.add(TaskArtifact(
        task_id=task.id, action_id=previous.id, name="Shell stdout.log",
        artifact_type="shell_log", object_bucket="b", object_key="k1", content_hash="a" * 64,
    ))
    db_session.add(TaskArtifact(
        task_id=task.id, action_id=current.id, name="Shell stdout.log",
        artifact_type="shell_log", object_bucket="b", object_key="k2", content_hash="a" * 64,
    ))
    db_session.commit()
    runtime = PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent())
    assert runtime._external_action_advanced(task, current, observation, previous) is False
    artifact = db_session.query(TaskArtifact).filter_by(action_id=current.id).one()
    artifact.content_hash = "b" * 64
    artifact.object_key = "k3"
    db_session.commit()
    assert runtime._external_action_advanced(task, current, observation, previous) is True


@pytest.mark.parametrize("capability,result,arguments", [
    ("confirm_reminder", {"ok": True, "result": {"ok": True, "status": "succeeded"}}, {"reminder_id": "r1"}),
    ("schedule_reminder", {"ok": True, "result": {"ok": True, "id": "x", "url": "https://example.invalid/x"}},
     {"content": "提醒", "delay_minutes": 1}),
])
def test_generic_success_status_alone_does_not_bypass_termination(
    db_session, tmp_path, monkeypatch, capability, result, arguments,
):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    denied = tmp_path / "denied"
    denied.mkdir()
    task = _task(db_session, _thread(db_session), task_brief={"scope": {
        "allowed_roots": [str(allowed)], "capability_policy": "unified",
    }})
    _dispatch_with_results(monkeypatch, capability, [result, result])
    rejected = _workspace_call(denied)
    call = worker_call(capability, arguments)
    agent = ScriptedWorkerAgent(
        _read_write_workspace_call(allowed),
        [rejected, call],
        [rejected, call],
        worker_call("finish", {"summary": "不应到达"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "partial"
    assert task.report["stop_reason"] == "deterministic_rejection"


def test_repeated_resource_id_does_not_bypass_termination(db_session, tmp_path, monkeypatch):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    denied = tmp_path / "denied"
    denied.mkdir()
    task = _task(db_session, _thread(db_session), task_brief={"scope": {
        "allowed_roots": [str(allowed)], "capability_policy": "unified",
    }})
    receipt = {"ok": True, "result": {"ok": True, "reminder_id": "fixed", "status": "scheduled"}}
    _dispatch_with_results(monkeypatch, "schedule_reminder", [receipt, receipt])
    rejected = _workspace_call(denied)
    call = worker_call("schedule_reminder", {"content": "提醒", "delay_minutes": 1})
    agent = ScriptedWorkerAgent(
        _read_write_workspace_call(allowed),
        [rejected, call],
        [rejected, call],
        worker_call("finish", {"summary": "不应到达"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "partial"
    assert task.report["stop_reason"] == "deterministic_rejection"


@pytest.mark.parametrize("summary", [
    {"github_pr": {"number": 7, "head": "abc", "state": "open"}},
    {"promotion_request_id": "req-1"},
])
def test_business_receipt_summary_counts_as_progress(db_session, summary):
    task = _task(db_session, _thread(db_session))
    repo = TaskRepository(db_session)
    _, run = repo.start_run(task.id, trigger="test")
    action = repo.create_action(
        task=task, run=run, capability_id="publish_task_pr", arguments={"workspace_hash": "a" * 64},
        descriptor_hash="definition", risk_level="low", requires_approval=False,
    )
    action.result_summary = summary
    db_session.commit()
    runtime = PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent())
    observation = {"ok": True, "result": {"ok": True, "status": "succeeded"}}
    assert runtime._external_action_advanced(task, action, observation) is True
