"""P0-P8 Persistent Task Runtime 验收测试。"""
from __future__ import annotations

import json
import os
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
from aiive.task_runtime.schemas import ActionStatus, ControlDecision, TaskStatus
from aiive.task_runtime.tools import build_main_agent_registry
from aiive.task_runtime.watchers import WatcherService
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
        "list_skills", "search_worker_capabilities", "delegate_task", "find_tasks", "get_task_status", "cancel_task", "send_task_input",
        "list_thread_attachments", "read_attachment", "read_tool_result",
        "get_runtime_identity", "schedule_reminder", "list_reminders", "cancel_reminder",
        "confirm_reminder", "snooze_reminder", "memory_search", "memory_timeline", "remember_or_update",
        "history_search", "read_experience_episode", "get_tool_operation_status", "forget", "forget_status",
        "web_search", "fetch_web_page", "http_request", "manage_http_credential", "report_harness_issue",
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


def test_task_status_leads_with_delivery_even_with_many_references(db_session, monkeypatch):
    from aiive.context.run_context import RunContext
    from aiive.tools.langchain_adapter import build_langchain_tools

    thread = _thread(db_session)
    task = _task(db_session, thread)
    task.status = "partial"
    task.report = {"evidence_refs": [str(uuid.uuid4()) for _ in range(104)],
                   "summary": "已发布", "unresolved": ["等待 CI"]}
    task.task_state = {"github_publication": {"number": 9, "head": "abc", "ci": "pending"}}
    db_session.flush()
    monkeypatch.setattr(TaskRepository, "detail", lambda *a, **kw: pytest.fail("loaded full task"))
    tool = build_langchain_tools(build_main_agent_registry(), RunContext(thread_id=thread.id, trace_id="status"),
                                  ["get_task_status"])[0]
    result = json.loads(tool.invoke({"task_id": task.id}))
    assert result["report"]["summary"] == "已发布"
    assert result["report"]["unresolved"] == ["等待 CI"]
    assert result["report"]["evidence_count"] == 104
    assert result["github_pr"]["head"] == "abc"
    assert task.report["evidence_refs"][0] not in json.dumps(result)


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
    first = response["report"]
    continuation = json.loads(status_tool.invoke({**args, "report_cursor": first["next_cursor"]}))
    assert first["summary"] + continuation["report_page"]["content"] == task.report["summary"]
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
        "goal", "constraints", "acceptance_criteria", "read_only", "selfdev", "publish_pr", "promote", "rollback",
        "target_node_id", "capability_gap_task_id", "attachment_ids", "full_read_attachment_ids", "only_tools", "standalone",
    }


def test_chat_turn_requires_explicit_handoff_but_direct_callers_remain_compatible() -> None:
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from aiive.runtime.turn_tool_surface import build_turn_tool_registry
    from aiive.tools.langchain_adapter import build_langchain_tools
    from aiive.tools.tool_validation import validate_tool_params

    registry = build_turn_tool_registry()
    delegate = registry.get("delegate_task")
    assert delegate is not None
    tool, = build_langchain_tools(registry, visible_tool_ids=["delegate_task"])
    schema = convert_to_openai_tool(tool)["function"]["parameters"]
    assert set(schema["required"]) == {"goal", "standalone", "tool_access"}
    for name in ("standalone", "tool_access"):
        assert "default" not in schema["properties"][name]
    args = {"goal": "Inspect the report", "standalone": False, "tool_access": "default"}
    for choice in (True, False):
        for allowed in ("default", "none", {"only": ["run_shell"]}):
            assert validate_tool_params(delegate, {**args, "standalone": choice, "tool_access": allowed}).ok
    for name in ("standalone", "tool_access"):
        missing = validate_tool_params(delegate, {k: v for k, v in args.items() if k != name})
        assert not missing.ok and any(issue.path == name for issue in missing.issues)
    assert not validate_tool_params(delegate, {**args, "standalone": "false"}).ok
    for invalid in (None, [], ["default"], "null", {"only": []}, {"only": [""]}):
        assert not validate_tool_params(delegate, {**args, "tool_access": invalid}).ok
    direct = build_main_agent_registry().get("delegate_task")
    assert direct is not None and validate_tool_params(direct, {"goal": "Inspect"}).ok


def test_delegate_task_preserves_text_and_binds_only_explicit_receipts(db_session) -> None:
    from aiive.context.run_context import RunContext
    from aiive.tools.langchain_adapter import build_langchain_tools

    thread = _thread(db_session)
    delegate = build_langchain_tools(
        build_main_agent_registry(), RunContext(thread_id=thread.id, trace_id="delegate-receipt"), ["delegate_task"],
    )[0]
    delegated = json.loads(delegate.invoke({
        "goal": "说明版本差异并返回身份回执", "standalone": True,
        "acceptance_criteria": ["说明版本差异", {"tool_result": "get_runtime_identity"}],
    }))
    brief = db_session.get(AgentTask, delegated["task_id"]).task_brief
    assert brief["initial_input"]["standalone"] is True
    assert brief["acceptance_criteria"] == ["说明版本差异", "取得 get_runtime_identity 的成功调用回执"]
    criterion, = brief["verification_contract"]["criteria"]
    assert criterion["acceptance_index"] == 2
    assert criterion["verification"] == "tool_result"
    assert criterion["capability_id"] == "get_runtime_identity"
    assert criterion["auto_bind_receipt"]
    agent = ScriptedWorkerAgent(
        worker_call("finish", {"summary": "Premature"}),
        worker_call("get_runtime_identity"),
        worker_call("finish", {"summary": "Identity checked"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(delegated["task_id"])
    assert result["status"] == "succeeded"
    assert result["report"]["summary"] == "Identity checked"
    assert any(
        "successful_tool_receipt_missing:get_runtime_identity" in str(message.content) for message in agent.contexts[1]
    )
    for batch in agent.tools:
        finish = next(t["function"]["parameters"] for t in batch if t["function"]["name"] == "task_finish")
        assert {"evidence_refs", "verification_claims"}.isdisjoint(finish["properties"])
    verified, = result["report"]["verification"]
    assert verified["criterion_id"] == criterion["id"] and verified["method"] == "tool_result"
    assert verified["refs"] == result["report"]["evidence_refs"] and len(verified["refs"]) == 1


def test_delegate_task_accepts_read_only_as_task_intent(db_session) -> None:
    from aiive.context.run_context import RunContext
    from aiive.tools.langchain_adapter import build_langchain_tools

    thread = _thread(db_session)
    delegate = build_langchain_tools(
        build_main_agent_registry(),
        RunContext(thread_id=thread.id, trace_id="delegate-read-only"),
        ["delegate_task"],
    )[0]
    delegated = json.loads(delegate.invoke({"goal": "审查源码", "read_only": True}))
    task = db_session.get(AgentTask, delegated["task_id"])
    assert task.task_brief["scope"]["read_only"] is True

    assert delegated["execution_scope"]["tool_allowlist"] is None
    for tools in ([], ["get_runtime_identity", "report_harness_issue"]):
        limited = json.loads(delegate.invoke({"goal": "限定工具", "only_tools": tools}))
        selected = db_session.get(AgentTask, limited["task_id"])
        registry = CapabilityBroker(db_session).registry_for(selected)
        assert limited["execution_scope"]["tool_allowlist"] == tools
        assert not limited["execution_scope"]["subdelegation"]
        assert {row["capability_id"] for row in registry.list_all()} == set(tools)
        from aiive.control.scope import TaskScope
        from aiive.task_runtime.subagents import spawn_subagent
        assert not TaskScope.from_brief(selected.task_brief, full_trust=True).allows_capability("run_shell")
        with pytest.raises(ValueError, match="subdelegation_not_allowed"):
            spawn_subagent(TaskRepository(db_session), selected, delegation_id="probe", goal="child",
                           expected_result="check", context_refs=[], read_only=False)
    plain = json.loads(delegate.invoke({"goal": "普通任务"}))
    assert db_session.get(AgentTask, plain["task_id"]).task_brief["scope"]["read_only"] is False


@pytest.mark.parametrize("selfdev", [True, False])
def test_development_state_at_first_worker_turn(db_session, monkeypatch, selfdev) -> None:
    refreshes = []
    monkeypatch.setattr("aiive.selfdev.development.refresh_main", lambda: refreshes.append(True))
    monkeypatch.setattr("aiive.selfdev.development.development_status", lambda: {"head": "pending-review-sha"})
    task = _task(db_session, _thread(db_session), task_brief={
        "scope": {"allowed_capabilities": ["get_runtime_identity"]},
        "initial_input": {"selfdev": selfdev},
    })
    agent = ScriptedWorkerAgent(worker_call("finish", {"summary": "done"}))
    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert ("pending-review-sha" in str(agent.contexts[0])) == selfdev
    assert len(refreshes) == int(selfdev)


def test_read_only_task_brief_reaches_worker_context(db_session) -> None:
    task = _task(
        db_session, _thread(db_session),
        task_brief={"scope": {"allowed_capabilities": ["get_runtime_identity"], "read_only": True}},
    )
    agent = ScriptedWorkerAgent(worker_call('finish', {'summary': "done"}))
    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert "只读：不得修改任何文件或外部状态" in str(agent.contexts[0])


def test_worker_tool_schema_matches_publish_contract() -> None:
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from aiive.tools.langchain_adapter import build_langchain_tools
    from aiive.tools.registry import get_tool_registry

    tools = build_langchain_tools(
        get_tool_registry(), visible_tool_ids=["publish_task_pr", "run_selfdev_tests"],
    )
    params = {
        convert_to_openai_tool(tool)["function"]["name"]:
        convert_to_openai_tool(tool)["function"]["parameters"]
        for tool in tools
    }
    assert set(params["publish_task_pr"]["properties"]) == {"expected_head", "paths"}
    assert "paths" in params["publish_task_pr"]["required"]
    assert "promote" not in params["run_selfdev_tests"]["properties"]


def test_usage_is_pure_statistics_and_never_stops_the_task(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    task.usage = {**task.usage, "runs": 200, "model_calls": 300, "actions": 500,
                  "tool_failures": 10, "prompt_tokens": 300_000}
    db_session.flush()
    result = PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(worker_call("get_runtime_identity", {}), worker_call('finish', {'summary': "已取得结果"}))).run(task.id)
    assert result["status"] == "succeeded"
    assert task.usage["actions"] == 501 and task.usage["runs"] == 201 and task.usage["model_calls"] == 302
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


def test_main_agent_finds_waiting_task_and_delivers_answer(db_session):
    from aiive.context.run_context import RunContext
    from aiive.tools.langchain_adapter import build_langchain_tools

    thread = _thread(db_session)
    task = _task(db_session, thread, goal="发布桌面包")
    _task(db_session, _thread(db_session), goal="发布桌面包")
    agent = ScriptedWorkerAgent(worker_call("ask_user", {"question": "发布哪个版本？"}), worker_call("finish", {"summary": "已交付"}))
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    task_id = task.id
    assert runtime.run(task_id)["status"] == "blocked_user"
    tools = {tool.name: tool for tool in build_langchain_tools(
        build_main_agent_registry(), RunContext(thread_id=thread.id, trace_id="resume"),
        ["find_tasks", "get_task_status", "send_task_input"],
    )}
    found = json.loads(tools["find_tasks"].invoke({"query": "桌面包"}))["tasks"]
    assert [row["task_id"] for row in found] == [task_id]
    status = json.loads(tools["get_task_status"].invoke({"task_id": found[0]["task_id"]}))
    assert status["waiting_for"]["question"] == "发布哪个版本？"
    receipt = json.loads(tools["send_task_input"].invoke({"task_id": task_id, "content": "发布 2.0"}))
    assert receipt["input_accepted"]
    assert runtime.run(task_id)["status"] == "succeeded"
    assert [m.content for m in agent.contexts[-1] if m.type == "human"].count("【用户补充】发布 2.0") == 1


def test_worker_processes_input_arriving_during_final_report(db_session):
    task = _task(db_session, _thread(db_session))

    class Agent(ScriptedWorkerAgent):
        def decide(self, current, *args, **kwargs):
            decision = super().decide(current, *args, **kwargs)
            if len(self.contexts) == 1:
                TaskRepository(db_session).send_input(current.id, "补充：交付 JSON")
            return decision

    agent = Agent(worker_call("finish", {"summary": "已交付"}), worker_call("finish", {"summary": "已交付"}))
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    assert runtime.run(task.id)["status"] == "succeeded"
    assert any(msg.content == "【用户补充】补充：交付 JSON" for msg in agent.contexts[-1])


@pytest.mark.parametrize("timing", ["model", "dispatch"])
def test_new_instruction_preempts_only_undispatched_work(db_session, timing):
    task = _task(db_session, _thread(db_session))
    instruction = "先别运行，改为只说明方案"

    class Agent(ScriptedWorkerAgent):
        def decide(self, current, *args, **kwargs):
            decision = super().decide(current, *args, **kwargs)
            if timing == "model" and len(self.contexts) == 1:
                TaskRepository(db_session).send_input(current.id, instruction)
            return decision

    class Runtime(PersistentTaskRuntime):
        def _dispatch_ready(self, task, run, action, **kwargs):
            if timing == "dispatch":
                self.repo.send_input(task.id, instruction)
            return super()._dispatch_ready(task, run, action, **kwargs)

    agent = Agent(worker_call("get_runtime_identity"), worker_call("finish", {"summary": "已说明方案"}))
    assert Runtime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).all()
    assert [a.status for a in actions] == (["invalidated"] if timing == "dispatch" else [])
    assert all(a.execution_token is None for a in actions)
    messages = agent.contexts[-1]
    assert [m.content for m in messages].count("【用户补充】" + instruction) == 1
    if timing == "dispatch":
        receipts = [json.loads(m.content) for m in messages if m.type == "tool"]
        assert len(receipts) == 1 and receipts[0]["error"] == "superseded_by_input"


def test_large_input_is_recoverable_from_worker_messages(db_session):
    files = [f"source/module-{i}.py" for i in range(240)]
    task = _task(db_session, _thread(db_session), task_brief={
        "initial_input": {"files": files, "private_hint": "internal value"},
    })
    agent = ScriptedWorkerAgent(
        worker_call("task_read_input", {"input_key": "files"}),
        worker_call("task_read_input", {"input_key": "files", "offset": 4000}),
        worker_call("finish", {"summary": "已交付"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    inputs = json.loads(agent.contexts[0][1].content)["task"]["inputs"]
    assert inputs["files"]["truncated"] and "private_hint" not in inputs
    pages = [json.loads(msg.content) for msg in agent.contexts[-1] if msg.type == "tool"]
    assert [page["next_offset"] for page in pages] == [4000, None]
    assert json.loads("".join(page["content"] for page in pages)) == files


@pytest.mark.parametrize(("confirmed", "expected"), [(True, "succeeded"), (False, "partial")])
def test_rollback_requires_supervisor_result(db_session, monkeypatch, confirmed, expected):
    from aiive.supervisor.client import SupervisorClient
    from aiive.supervisor.release_manager import ReleaseManager

    ToolTrustPolicy.save(db_session, "full_trust", None)
    task = _task(db_session, _thread(db_session), task_brief={"initial_input": {"rollback_requested": True}})
    monkeypatch.setattr(ReleaseManager, "rollback", lambda self: {
        "ok": True, "status": "switch_requested", "request_id": "a" * 32, "rolled_back_to": "A",
    })
    monkeypatch.setattr(SupervisorClient, "result", lambda self, request_id: {
        "kind": "rollback", "ok": confirmed, "status": "rolled_back" if confirmed else "rollback_failed",
    })
    agent = ScriptedWorkerAgent(worker_call("finish", {"summary": "已交付"}), worker_call("rollback_slot"), worker_call("finish", {"summary": "已交付"}))
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    def last_receipt(index: int) -> ToolMessage:
        return next(msg for msg in reversed(agent.contexts[index]) if isinstance(msg, ToolMessage))

    assert "rollback_missing:rollback_slot" in str(last_receipt(1).content)
    assert json.loads(str(last_receipt(2).content))["promotion_request_id"] == "a" * 32
    assert result["status"] == expected
    assert result["report"]["summary"].endswith("已交付")
    if not confirmed:
        assert result["report"]["summary"].startswith("回滚未获确认。")


def test_main_agent_can_page_worker_artifact(db_session) -> None:
    from aiive.context.run_context import RunContext
    from aiive.db.models import TaskArtifact
    from aiive.storage.object_store import put_content_addressed
    from aiive.task_runtime.read_repository import inherit_sources
    from aiive.tools.langchain_adapter import build_langchain_tools

    thread = _thread(db_session)
    other_thread = _thread(db_session)
    task = _task(db_session, thread)
    content = ("Worker 大报告正文" * 400).encode("utf-8")
    ref, digest = put_content_addressed("task-artifacts", content, {})
    artifact = TaskArtifact(
        task_id=task.id, artifact_type="file", name="report.txt",
        object_bucket=ref.bucket, object_key=ref.key, content_hash=digest,
        content_size=len(content), mime_type="text/plain",
    )
    db_session.add(artifact)
    db_session.flush()
    inherit_sources(db_session, "task_artifact", artifact.id, [("agent_task", task.id)])

    registry = build_main_agent_registry()
    own = build_langchain_tools(
        registry, RunContext(thread_id=thread.id, trace_id="artifact"), ["get_task_status"],
    )[0]
    foreign = build_langchain_tools(
        registry, RunContext(thread_id=other_thread.id, trace_id="artifact-other"), ["get_task_status"],
    )[0]
    status = json.loads(own.invoke({"task_id": task.id}))
    assert status["artifact_count"] == 1
    assert any(item["id"] == artifact.id for item in status["artifacts"])

    offset = 0
    fragments = []
    while True:
        page = json.loads(own.invoke({
            "task_id": task.id, "artifact_id": artifact.id, "artifact_offset": offset,
        }))["artifact"]
        assert page["ok"] and page["id"] == artifact.id
        fragments.append(page["content"])
        if page["next_offset"] is None:
            break
        offset = page["next_offset"]
    assert "".join(fragments).encode("utf-8") == content
    assert json.loads(foreign.invoke({
        "task_id": task.id, "artifact_id": artifact.id,
    }))["ok"] is False
    assert json.loads(own.invoke({
        "task_id": task.id, "artifact_id": "missing",
    }))["artifact"]["ok"] is False

    from aiive.storage.object_store import put_content_addressed

    binary_ref, binary_digest = put_content_addressed("task-artifacts", b"\x00\xff", {})
    binary = TaskArtifact(
        task_id=task.id, artifact_type="file", name="raw.bin",
        object_bucket=binary_ref.bucket, object_key=binary_ref.key,
        content_hash=binary_digest, content_size=2, mime_type="application/octet-stream",
    )
    db_session.add(binary)
    db_session.flush()
    inherit_sources(db_session, "task_artifact", binary.id, [("agent_task", task.id)])
    binary_page = json.loads(own.invoke({
        "task_id": task.id, "artifact_id": binary.id,
    }))["artifact"]
    assert binary_page["download_in_work_center"] is True

    for index in range(24):
        log = TaskArtifact(
            task_id=task.id, artifact_type="shell_log", name=f"shell-{index}.log",
            object_bucket=ref.bucket, object_key=ref.key, content_hash=digest,
            content_size=len(content), mime_type="text/plain",
        )
        db_session.add(log)
        db_session.flush()
        inherit_sources(db_session, "task_artifact", log.id, [("agent_task", task.id)])
    args = {"task_id": task.id}
    status = json.loads(own.invoke(args))
    assert {item["id"] for item in status["artifacts"][:2]} == {artifact.id, binary.id}
    page = status["details_page"]
    text = page["content"]
    while cursor := page["next_cursor"]:
        page = json.loads(own.invoke({**args, "details_cursor": cursor}))["details_page"]
        text += page["content"]
    all_items = [*status["artifacts"], *json.loads(text)["remaining_artifacts"]]
    assert len({item["id"] for item in all_items}) == status["artifact_count"] == 26


def test_pr_status_cannot_replace_publish_action(db_session, monkeypatch) -> None:
    from aiive.control.capability_broker import CapabilityBroker

    task = _task(
        db_session, _thread(db_session),
        task_brief={
            "scope": {"allowed_capabilities": ["get_task_pr_status"]},
            "initial_input": {"publish_pr_requested": True},
        },
    )
    monkeypatch.setattr(
        CapabilityBroker, "dispatch",
        lambda self, task, run, action, trust=None: {
            "ok": True,
            "result": {"ok": True, "head": "f" * 40, "ci": "passed", "state": "open"},
        },
    )
    agent = ScriptedWorkerAgent(
        worker_call("get_task_pr_status", {}),
        worker_call("finish", {"summary": "done"}),
        worker_call("finish", {"summary": "publication missing", "report_status": "partial"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["status"] == TaskStatus.PARTIAL.value
    assert not task.task_state.get("github_publication")


def test_main_agent_cannot_read_forgotten_artifact(db_session) -> None:
    from aiive.context.run_context import RunContext
    from aiive.db.models import Event, TaskArtifact
    from aiive.forget.durable_sources import persist_sources
    from aiive.forget.phase_a_shield import execute_phase_a_shield
    from aiive.storage.object_store import put_content_addressed
    from aiive.task_runtime.read_repository import inherit_sources
    from aiive.tools.langchain_adapter import build_langchain_tools

    thread = _thread(db_session)
    source_event = Event(
        id=str(uuid.uuid4()), thread_id=thread.id, trace_id="trace",
        event_type="user_message", payload={"content": "SECRET"},
    )
    db_session.add(source_event)
    db_session.flush()
    task = _task(db_session, thread)
    task.source_event_id = source_event.id
    db_session.flush()
    ref, digest = put_content_addressed("task-artifacts", b"secret report", {})
    artifact = TaskArtifact(
        task_id=task.id, artifact_type="file", name="secret.txt",
        object_bucket=ref.bucket, object_key=ref.key, content_hash=digest,
        content_size=13, mime_type="text/plain",
    )
    db_session.add(artifact)
    db_session.flush()
    persist_sources(db_session, "task_artifact", artifact.id, {"source_event_id": source_event.id})
    inherit_sources(db_session, "task_artifact", artifact.id, [("agent_task", task.id)])
    db_session.flush()
    tool = build_langchain_tools(
        build_main_agent_registry(),
        RunContext(thread_id=thread.id, trace_id="forget-artifact"),
        ["get_task_status"],
    )[0]
    args = {"task_id": task.id, "artifact_id": artifact.id}
    assert json.loads(tool.invoke(args))["artifact"]["ok"] is True

    execute_phase_a_shield(
        db_session, mode="history_only", event_ids=[source_event.id],
        requested_by=str(uuid.uuid4()),
    )
    db_session.commit()
    forgotten = json.loads(tool.invoke(args))
    assert forgotten.get("ok") is False or forgotten["artifact"]["ok"] is False


def test_pr_status_marks_head_change_and_closed_pr(db_session, monkeypatch) -> None:
    from aiive.control.capability_broker import CapabilityBroker

    thread = _thread(db_session)
    changed = _task(db_session, thread, task_brief={
        "scope": {"allowed_capabilities": ["get_task_pr_status"]},
        "initial_input": {"publish_pr_requested": True},
    })
    changed.task_state = {"github_publication": {"head": "a" * 40, "ci": "passed"}}
    db_session.flush()
    answers = iter([
        {"ok": True, "head": "b" * 40, "ci": "passed", "state": "open"},
        {"ok": True, "head": "c" * 40, "ci": "failed", "state": "closed"},
    ])
    monkeypatch.setattr("aiive.task_runtime.verification.verify_finish", lambda *args, **kwargs: [])
    monkeypatch.setattr(
        CapabilityBroker, "dispatch",
        lambda self, task, run, action, trust=None: {"ok": True, "result": next(answers)},
    )
    for expected in ("head_changed", "pull_request_closed"):
        task = changed if expected == "head_changed" else _task(db_session, thread, task_brief={
            "scope": {"allowed_capabilities": ["get_task_pr_status"]},
            "initial_input": {"publish_pr_requested": True},
        })
        if expected == "pull_request_closed":
            task.task_state = {"github_publication": {"head": "c" * 40, "ci": "passed"}}
            db_session.flush()
        agent = ScriptedWorkerAgent(
            worker_call("get_task_pr_status", {}),
            worker_call('finish', {'summary': "done"}),
        )
        PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
        assert task.task_state["github_publication"]["ci"] == expected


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
    assert task.usage["model_calls"] == 2  # 动作决策 + finish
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


def test_valid_worker_plan_preserves_last_steps_without_echoing_plan_in_receipt(db_session):
    task = _task(db_session, _thread(db_session))
    plan = [f"step {index} " + "x" * 400 for index in range(24)]
    agent = ScriptedWorkerAgent(worker_call("update_plan", {"plan": plan}),
                                worker_call("finish", {"summary": "done"}))
    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert json.loads(agent.contexts[-1][-1].content)["current_state"]["plan"] == plan
    receipt = next(msg for msg in agent.contexts[-1] if isinstance(msg, ToolMessage))
    assert json.loads(receipt.content)["step_count"] == len(plan)
    assert plan[0] not in receipt.content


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


def test_user_denial_survives_identical_retry(db_session, tmp_path, approved_tool):
    target = tmp_path / "private.txt"
    target.write_text("keep")
    task = _task(db_session, _thread(db_session), task_brief={"scope": {"allowed_capabilities": [approved_tool]}})
    args = {"path": str(target), "scope_id": "test_artifacts", "mode": "trash"}
    agent = ScriptedWorkerAgent(
        worker_call(approved_tool, args), worker_call(approved_tool, args),
        worker_call("finish", {"summary": "User declined.", "report_status": "partial"}),
    )
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    assert runtime.run(task.id)["status"] == TaskStatus.BLOCKED_APPROVAL.value
    approvals = db_session.query(ApprovalRequest).filter_by(task_id=task.id)
    TaskApprovalService(db_session).decide(approvals.one().id, "deny")
    db_session.commit()
    assert runtime.run(task.id)["status"] == "partial"
    assert approvals.one().status == "denied"
    assert target.read_text() == "keep"


def test_high_risk_action_blocks_for_hours_and_resumes_as_new_run(
    db_session, tmp_path, monkeypatch, approved_tool,
) -> None:
    thread = _thread(db_session)
    target = tmp_path / "old.txt"
    target.write_text("keep until approved")
    task = _task(
        db_session, thread,
        task_brief={"scope": {"allowed_capabilities": [approved_tool]}},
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
    task = _task(
        db_session, thread,
        task_brief={"scope": {"allowed_capabilities": [approved_tool]}},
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
    from aiive.task_runtime.evidence import model_observation

    receipt = model_observation(action)
    assert receipt["error_type"] == "approval_invalidated"
    assert receipt["outcome_known"] and not receipt["side_effect_started"]
    assert receipt["issues"] and "instruction" in receipt
    assert db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="action_invalidated").count() == 1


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
        task_brief={"scope": {"allowed_capabilities": [approved_tool]}},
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
        task_brief={"scope": {"allowed_capabilities": [approved_tool]}},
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
    run.model = "before-restart"
    run.token_usage = {"prompt_tokens": 32, "completion_tokens": 12, "total_tokens": 44}
    run.lease_expires_at = utcnow() - timedelta(seconds=1)
    db_session.flush()

    recovered = recover_stale_tasks(db_session)

    assert recovered == 1
    db_session.refresh(run)
    assert run.status == "interrupted"
    assert run.model == "before-restart" and run.token_usage["total_tokens"] == 44
    assert task.status == TaskStatus.QUEUED.value
    assert db_session.query(AgentRun).filter(AgentRun.task_id == task.id).count() == 1


def test_queued_task_without_live_outbox_job_is_reconciled(db_session) -> None:
    task = _task(db_session, _thread(db_session), enqueue=False)

    enqueued = reconcile_queued_tasks(db_session)

    assert enqueued == 1
    jobs = db_session.query(OutboxJob).filter(OutboxJob.job_type == "agent_task_run").all()
    assert any(job.operation_id.startswith(f"agent_task_run:{task.id}:") for job in jobs)


@pytest.mark.parametrize(("capability", "arguments", "payload", "expected"), [
    ("desktop_fs_read_text", {"path": "/tmp/a"}, {"content": "hello"}, ActionStatus.SUCCEEDED.value),
    ("desktop_exec", {"command": "npm test"}, {"exit_code": 1, "stderr": "bad test"}, ActionStatus.FAILED.value),
])
def test_desktop_unknown_reconciles_from_node_journal(db_session, capability, arguments, payload, expected) -> None:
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
        task=task, run=run, capability_id=capability, arguments=arguments,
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
        "result": payload,
        "result_hash": _hash_result(payload),
    })

    assert applied is True
    assert action.status == expected
    if capability == "desktop_exec":
        assert action.result_summary["error_type"] == "shell_exit_nonzero"
        assert action.result_summary["exit_code"] == 1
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


def test_file_watcher_emits_event_and_wakes_task(db_session, tmp_path) -> None:
    thread = _thread(db_session)
    path = tmp_path / "watched.txt"
    path.write_text("before")
    task = _task(
        db_session, thread,
        task_brief={"scope": {"allowed_capabilities": ["get_runtime_identity"]}},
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
    agent = ScriptedWorkerAgent(worker_call("finish", {"summary": "已交付"}))
    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert any("【监听已触发】" in str(msg.content) for msg in agent.contexts[0])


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
    scope = TaskScope(frozenset({"desktop_fs_read_text"}))
    assert scope.validate_arguments("desktop_fs_read_text", {"path": str(tmp_path / "ok")}, path_parameters=("path",)) == []
    assert scope.validate_arguments("desktop_fs_read_text", {"path": "/outside"}, path_parameters=("path",)) == []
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
    first, second = agent.contexts[0], agent.contexts[1]
    assert first[:-1] == second[:len(first) - 1]
    assert "current_time" in json.loads(second[-1].content)["current_state"]["temporal"]
    second = second[:-1]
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


def test_broker_checks_scope_on_each_attempt_and_continues(db_session) -> None:
    task = _task(db_session, _thread(db_session))
    proposal = worker_call("web_search", {"query": "blocked"})
    agent = ScriptedWorkerAgent(proposal, proposal, proposal, worker_call('finish', {'summary': "Tried alternatives.", 'report_status': "partial"}))
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["status"] == "partial" and not result["report"].get("stop_reason")
    assert task.usage["model_calls"] == 4
    # 三次越权调用都在对应调用上得到可操作的失败结果，且不会执行任何操作。
    assert db_session.query(AgentAction).filter_by(task_id=task.id).count() == 0
    replies = [json.loads(message.content) for message in agent.contexts[3] if type(message).__name__ == "ToolMessage"]
    assert [item["error_type"] for item in replies] == ["policy_denied"] * 3
    assert all(item["instruction"] for item in replies)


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
        assert "allowed_roots" not in envelope["scope"]
        called.append(envelope["capability_id"])
        desktop_reconciliation_service.record_ack(db_session, node.id, envelope["action_id"], "started")
        db_session.commit()
        if envelope["capability_id"] == "desktop_exec":
            assert envelope["params"]["command"] == "npm test"
            if called.count("desktop_exec") == 1:
                return {"ok": True, "result": {"exit_code": 1, "stderr": "bad test"}}
            return {"ok": True, "result": {"exit_code": 0}}
        return {"ok": True, "result": {"capability_id": envelope["capability_id"]}}

    monkeypatch.setattr(desktop_connection_manager, "dispatch_action_sync", dispatch)
    task = _task(db_session, _thread(db_session), target_node_id=node.id, task_brief={"scope": {
        "allowed_capabilities": capabilities,
    }})
    first, second = f"{root}/a.txt", f"{root}/b.txt"
    check = worker_call("desktop_exec", {"command": "npm test"})
    agent = ScriptedWorkerAgent(
        worker_call("desktop_fs_write_text", {"path": first, "content": "new"}),
        worker_call("desktop_fs_move", {"source": first, "destination": second}),
        worker_call("desktop_fs_delete", {"path": second}),
        check, check, worker_call("finish", {"summary": "finished"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    assert called == [*capabilities, "desktop_exec"]
    commands = db_session.query(AgentAction).filter_by(task_id=task.id, capability_id="desktop_exec").order_by(AgentAction.sequence).all()
    assert [cmd.status for cmd in commands] == ["failed", "succeeded"]
    assert commands[0].result_summary["exit_code"] == 1
    assert any("bad test" in str(msg.content) for msg in agent.contexts[-1] if msg.type == "tool")
    assert db_session.query(ApprovalRequest).filter_by(task_id=task.id).count() == 0


def test_known_shell_exit_can_be_retried_across_runs(db_session, tmp_path, monkeypatch):
    from aiive.tools.local_shell import resolve_bash

    if not resolve_bash():
        pytest.skip("Bash is required")
    # 每个 Run 只做一轮模型决策，用多次 Run 验证重放与恢复。
    monkeypatch.setattr("aiive.task_runtime.runtime.MAX_RUN_WORK_CYCLES", 1)
    task = _task(db_session, _thread(db_session), task_brief={"scope": {}})
    read = worker_call("run_shell", {"cwd": str(tmp_path), "command": "cat probe.txt"})
    runtime = PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(read, read, read, worker_call('finish', {'summary': "Read after file arrived."})))
    assert runtime.run(task.id)["status"] == "queued"
    assert runtime.run(task.id)["status"] == "queued"
    failures = db_session.query(AgentAction).filter_by(task_id=task.id).all()
    assert len(failures) == 2 and all(row.result_summary["error_type"] == "shell_exit_nonzero" for row in failures)
    (tmp_path / "probe.txt").write_text("ready", encoding="utf8")
    assert runtime.run(task.id)["status"] == "queued"
    assert runtime.run(task.id)["status"] == "succeeded"
    assert [action.status for action in db_session.query(AgentAction).filter_by(task_id=task.id)
            .order_by(AgentAction.sequence)] == ["failed", "failed", "succeeded"]


def test_discovery_uses_one_catalog_per_batch_and_refreshes_between_decisions(db_session, monkeypatch):
    task = _task(db_session, _thread(db_session))
    describe = CapabilityBroker.describe_capability
    catalogs = []

    def observe(broker, task, capability_id, *, views):
        catalogs.append(views.available)
        return describe(broker, task, capability_id, views=views)

    monkeypatch.setattr(CapabilityBroker, "describe_capability", observe)
    agent = ScriptedWorkerAgent(
        [worker_call("describe_capability", {"capability_id": key})
         for key in ("get_runtime_identity", "read_text_file")],
        worker_call("describe_capability", {"capability_id": "get_runtime_identity"}),
        worker_call("finish", {"summary": "Checked available tools"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    assert len(catalogs) == 3
    assert catalogs[0] is catalogs[1] and catalogs[1] is not catalogs[2]


def test_worker_resumes_remaining_actions_before_next_decision(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr("aiive.task_runtime.runtime.MAX_RUN_WORK_CYCLES", 1)
    path = tmp_path / "note.txt"
    path.write_text("ready", encoding="utf8")
    task = _task(db_session, _thread(db_session), task_brief={"scope": {}})
    calls = [worker_call("get_runtime_identity"), worker_call("read_text_file", {"path": str(path)})]
    agent = ScriptedWorkerAgent(calls, worker_call("finish", {"summary": "Read note"}))
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)

    assert runtime.run(task.id)["continued"] is True
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence).all()
    assert [action.status for action in actions] == ["succeeded", "ready"]
    assert len(agent.contexts) == 1
    assert runtime.run(task.id)["status"] == "succeeded"
    receipts = [m.tool_call_id for m in agent.contexts[1] if isinstance(m, ToolMessage)]
    recorded = [action.tool_call_id for action in actions]
    assert len(set(recorded)) == len(calls)
    assert receipts == recorded
    assert [action.status for action in actions] == ["succeeded", "succeeded"]
    runs = db_session.query(AgentRun).filter_by(task_id=task.id).order_by(AgentRun.run_index).all()
    assert [run.token_usage["total_tokens"] for run in runs] == [15, 15]
    assert task.usage["prompt_tokens"] == 20 and task.usage["peak_input_tokens"] == 10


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
    assert len(first_round) == 16 and task.usage["runs"] == 2 and task.usage["model_calls"] == 9
    assert db_session.query(OutboxJob).filter(OutboxJob.job_type == "agent_task_run").count() == 1


def _control_receipts(db_session, task):
    return [row.payload for row in db_session.query(AgentTaskEvent).filter_by(
        task_id=task.id, event_type="worker_context",
    ).order_by(AgentTaskEvent.sequence)]


def test_repeated_denial_stays_visible_without_stopping_worker(db_session):
    task = _task(db_session, _thread(db_session))
    call = worker_call("describe_capability", {"capability_id": "read_document"})
    agent = ScriptedWorkerAgent(call, call, worker_call("finish", {"summary": "可用材料已交付"}))
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    first, repeat, finish = _control_receipts(db_session, task)
    assert first["error_type"] == repeat["error_type"] == "capability_scope_denied"
    assert finish["ok"] and task.usage["control_rejections"] == 2
    assert task.usage["actions"] == 0


def test_repeated_missing_proof_allows_worker_to_report_partial(db_session):
    task = _task(db_session, _thread(db_session), task_brief={"verification_contract": {"criteria": [{
        "id": "file", "description": "Check the deliverable", "verification": "artifact",
    }]}})
    call = worker_call("finish", {"summary": "done"})
    agent = ScriptedWorkerAgent(call, call, worker_call("finish", {"summary": "missing", "report_status": "partial"}))
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "partial"
    assert db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="verification_rejected").count() == 2
    assert task.report["summary"] == "missing"


@pytest.mark.parametrize("status", ["partial", "failed"])
def test_worker_can_finish_after_distinct_unproductive_attempts(db_session, tmp_path, status):
    (tmp_path / "useful.txt").write_text("an available fragment", encoding="utf-8")
    task = _task(db_session, _thread(db_session), task_brief={"scope": {}})
    attempt_summary = "尝试读取缺失文件、查询不存在的能力和搜索无匹配的 Skill。三条路径均无法获得主文件。"
    unresolved = ["主文件缺失，待提供原文件后从附件读取继续。"]
    agent = ScriptedWorkerAgent(
        *([worker_call("read_text_file", {"path": str(tmp_path / "useful.txt")})] if status == "partial" else []),
        worker_call("read_text_file", {"path": str(tmp_path / "missing.txt")}),
        worker_call("describe_capability", {"capability_id": "nonexistent-retrieval-tool"}),
        worker_call("search_skills", {"query": "nonexistent-retrieval-skill"}),
        worker_call("finish", {"report_status": "succeeded", "stop_reason": "no_progress", "summary": "test"}),
        worker_call("finish", {"report_status": status, "stop_reason": "no_progress",
                               "summary": attempt_summary, "unresolved": unresolved}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == status
    rejected_request = json.loads(agent.contexts[-1][-2].content)
    assert rejected_request["error_type"] == "argument_validation_error"
    assert any("stop_reason requires" in issue["message"] for issue in rejected_request["issues"])
    assert task.report["stop_reason"] == "no_progress"
    assert attempt_summary in task.report["summary"] and task.report["unresolved"] == unresolved
    assert "validation_failures" not in task.task_state


def test_known_failure_can_be_retried_without_an_environment_change(db_session, monkeypatch):
    attempts = []

    def dispatch(broker, task, run, action, **kwargs):
        attempts.append(action.id)
        if len(attempts) == 1:
            return {"ok": False, "error_type": "execution_failed", "error": "read failed"}
        return {"ok": True, "result": {"version": "test"}}

    task = _task(db_session, _thread(db_session))
    monkeypatch.setattr(CapabilityBroker, "dispatch", dispatch)
    agent = ScriptedWorkerAgent(
        worker_call("get_runtime_identity"), worker_call("get_runtime_identity"),
        worker_call("finish", {"summary": "Recovered"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["status"] == "succeeded"
    assert len(set(attempts)) == 2
    assert [db_session.get(AgentAction, key).status for key in attempts] == ["failed", "succeeded"]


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
    task.task_brief = {**task.task_brief, "scope": {}}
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


@pytest.mark.parametrize("contents", [("same", "same"), ("first", "second")])
def test_repeated_control_rejection_with_noop_write_continues(db_session, tmp_path, contents):
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    target = allowed / "result.txt"
    target.write_text("initial", encoding="utf-8")
    denied = tmp_path / "denied"
    denied.mkdir()
    task = _task(db_session, _thread(db_session), task_brief={"scope": {
        "allowed_capabilities": ["write_file", "safe_delete", "run_shell", "confirm_reminder", "schedule_reminder", "get_runtime_identity", "read_text_file"],
    }})
    first, second = contents
    write = worker_call("write_file", {"path": str(target), "content": second})
    agent = ScriptedWorkerAgent(
        worker_call("describe_capability", {"capability_id": "read_document"}),
        [worker_call("describe_capability", {"capability_id": "read_document"}), worker_call("write_file", {"path": str(target), "content": first})],
        [worker_call("describe_capability", {"capability_id": "read_document"}), write],
        worker_call("finish", {"summary": "写操作已实际改变文件后交付。"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["status"] == "succeeded"
    assert "stop_reason" not in task.report
    assert target.read_text(encoding="utf-8") == second


def test_history_read_in_rejected_batch_prevents_early_stop(db_session, tmp_path):
    task = _task(db_session, _thread(db_session))
    denied = tmp_path / "denied"
    denied.mkdir()
    rejected = worker_call("describe_capability", {"capability_id": "read_document"})
    agent = ScriptedWorkerAgent(
        rejected,
        [rejected, worker_call("read_history", {"after_sequence": 0})],
        worker_call("finish", {"summary": "已读取历史并继续。"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    assert "stop_reason" not in task.report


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
