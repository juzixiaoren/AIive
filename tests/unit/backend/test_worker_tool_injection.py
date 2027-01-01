"""工具注册、发现与原生绑定契约测试（离线，无外部 API）。"""
from __future__ import annotations

import json

import pytest

from aiive.control.capability_broker import CapabilityBroker
from aiive.control.scope import TaskScope
from aiive.db.models import AgentAction, Event, TaskEvidence, Thread, TurnRecord
from aiive.task_runtime.context_engine import ContextEngine
from aiive.task_runtime.control_tools import DEFERRED_CONTROLS, ControlRegistry
from aiive.task_runtime.handoff import declared_reference, visible_message
from aiive.task_runtime.repository import TaskRepository
from aiive.task_runtime.router import normalize_task_brief
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.task_runtime.schemas import HandoffContext, TaskStatus
from aiive.task_runtime.tool_injection import (
    activate_tools,
    bound_capabilities,
    discovery_state,
    merge_state,
    record_search,
    resident_definitions,
)
from aiive.tools.base import BaseTool
from aiive.tools.registry import (
    CapabilitySafetySchema,
    ToolDefinition,
    ToolRegistry,
    get_tool_registry,
)
from tests.support import ScriptedWorkerAgent, worker_call


def _task(db_session, scope: dict, goal: str = "发现并使用工具"):
    thread = Thread(title="tool injection")
    db_session.add(thread)
    db_session.flush()
    return TaskRepository(db_session).create_task(
        thread_id=thread.id, goal=goal, task_brief={"goal": goal, "scope": scope}, enqueue=False,
    )


def _probe_registration(description: str = "probe tool", key: str = "probe_tool") -> BaseTool:
    class FakeTool24(BaseTool):

        def _run(self, **_):
            return {"ok": True}

    return FakeTool24(ToolDefinition(
        safety=CapabilitySafetySchema(capability_id=key, definition_source="local_builtin",
                                      definition_trust_level="trusted", risk_level="low"),
        description=description, parameters={"query": {"type": "str", "required": True}},
    ))


def _bound_ids(registry: ToolRegistry, state: dict | None = None) -> set[str]:
    return {item.safety.capability_id for item in bound_capabilities(registry, discovery_state(state))}


def test_catalog_is_lightweight_and_definition_is_complete() -> None:
    registry = get_tool_registry()
    catalog = registry.catalog()
    assert catalog
    assert all("parameters" not in item and "input_schema" not in item for item in catalog)
    definition = registry.definition("web_search")
    assert definition is not None and definition["descriptor_hash"]
    assert "parameters" in definition and "input_schema" in definition
    assert registry.definition("not_a_capability") is None


def test_search_is_deterministic_and_respects_limit() -> None:
    registry = get_tool_registry()
    first = registry.search("web", limit=3)
    assert first == registry.search("web", limit=3)
    assert len(first) <= 3
    assert {"web_search", "fetch_web_page"} & {item["capability_id"] for item in first}
    assert registry.search("   ") == [] and registry.search("web", limit=0) == []


def test_discovery_prioritizes_executable_tools_before_the_page_limit():
    from aiive.tool_discovery.service import DiscoveryService

    catalog = ToolRegistry()
    for index in range(10):
        catalog.register(_probe_registration(key=f"probe_{index}"))
    service = DiscoveryService()
    last = service.search(catalog, "probe", limit=10)["tools"][-1]["capability_id"]
    page = service.search(catalog, "probe", limit=1, executable=frozenset({last}))
    assert [tool["capability_id"] for tool in page["tools"]] == [last]


def test_unregister_removes_tool_from_catalog_and_search() -> None:
    registry = ToolRegistry()
    registry.register(_probe_registration())
    assert [item["capability_id"] for item in registry.catalog()] == ["probe_tool"]
    assert registry.search("probe")
    assert registry.unregister("probe_tool") is True
    assert registry.catalog() == [] and registry.search("probe") == []
    assert registry.definition("probe_tool") is None
    assert registry.unregister("probe_tool") is False


def test_discovery_covers_tools_outside_restricted_scope(db_session) -> None:
    task = _task(db_session, {"allowed_capabilities": ["get_runtime_identity"]})
    results = CapabilityBroker(db_session).search_capabilities(task, "web", limit=5)
    web = next(item for item in results["tools"] if item["capability_id"] == "web_search")
    assert web["in_scope"] is False
    denied = activate_tools(CapabilityBroker(db_session).registry_for(task), {}, ["web_search"])
    assert denied.loaded == denied.deferred == []
    definition = CapabilityBroker(db_session).describe_capability(task, "web_search")
    assert definition is not None and definition["in_scope"] is False
    assert "input_schema" not in definition and "parameters" not in definition
    assert CapabilityBroker(db_session).describe_capability(task, "not_a_capability") is None


def test_unified_policy_allows_all_and_restricted_limits_capabilities() -> None:
    unified = TaskScope.from_brief({"scope": {"capability_policy": "unified"}})
    assert unified.allows_capability("safe_delete")
    assert unified.validate_arguments("safe_delete", {"path": "/tmp/x"}, path_parameters=("path",)) == []
    restricted = TaskScope.from_brief({"scope": {"allowed_capabilities": ["echo"]}})
    assert restricted.allows_capability("echo") and restricted.allows_capability("safe_delete")
    assert not restricted.allows_capability("web_search")
    assert restricted.validate_arguments("safe_delete", {"path": "/tmp/x"}, path_parameters=("path",)) == []
    assert restricted.validate_arguments("web_search", {}, path_parameters=()) == [
        "capability_not_in_task_scope:web_search"]


def test_scope_normalization_restricts_only_explicit_grants() -> None:
    unified = normalize_task_brief("research", {})
    assert unified.scope.allowed_capabilities == [] and unified.scope.capability_policy == "unified"
    restricted = normalize_task_brief("research", {"scope": {"allowed_capabilities": ["web_search"]}})
    assert restricted.scope.capability_policy == "restricted"


def test_loaded_definition_is_rebuilt_and_stale_hash_is_flagged() -> None:
    registry = ToolRegistry()
    registry.register(_probe_registration())
    # 旧任务没有 used 字段，恢复时也要严格按原指纹重建。
    state = merge_state({}, {"loaded": [
        {"capability_id": "probe_tool", "descriptor_hash": registry.definition("probe_tool")["descriptor_hash"]},
    ]})
    assert "probe_tool" in _bound_ids(registry, state)

    registry.register(_probe_registration("probe tool v2"))
    assert "probe_tool" not in _bound_ids(registry, state)  # 指纹变化后不绑定旧 Schema
    registry.unregister("probe_tool")
    assert "probe_tool" not in _bound_ids(registry, state)


def test_discovery_state_keeps_only_ids_and_normalizes_queries() -> None:
    registry = ToolRegistry()
    registry.register(_probe_registration())
    state = record_search({}, "  PROBE ", ["probe_tool", "gone_tool"])
    assert state["queries"][0]["query"] == "probe"
    # 只保存 id；工具的实际定义每次从当前注册表重建，消失的 id 不会被注入。
    assert state["queries"][0]["capability_ids"] == ["probe_tool", "gone_tool"]
    assert _bound_ids(registry, state) == set()


def test_worker_prompt_exposes_native_control_tools_not_capability_schemas(db_session) -> None:
    task = _task(db_session, {"capability_policy": "unified"})
    agent = ScriptedWorkerAgent(worker_call("finish", {"summary": "done"}))
    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    definitions = [item["function"]["name"] for item in agent.tools[0]]
    assert "task_search_capabilities" in definitions and "task_finish" in definitions
    assert "read_task_evidence" in definitions
    assert "safe_delete" in definitions
    assert all("input_schema" not in definition for definition in agent.tools[0])
    assert "safe_delete" not in str(agent.contexts[0][1].content)


def test_worker_control_definitions_follow_available_targets(db_session):
    task = _task(db_session, {"capability_policy": "unified"})
    controls = ControlRegistry()

    def names():
        return {item["function"]["name"] for item in controls.definitions(task)}

    dependent = {"task_list_subagents", "task_get_subagent", "task_answer_subagent", "task_unload_skill", "task_read_input"}
    initial = names()
    assert dependent.isdisjoint(initial)
    assert {"spawn_subagent", "task_load_skill", "task_finish", "task_search_capabilities"} <= initial
    assert initial.isdisjoint(DEFERRED_CONTROLS)
    task.task_state = {**task.task_state, "has_subagents": True, "loaded_skill_ids": ["document_processing"]}
    task.task_brief = {**task.task_brief, "initial_input": {"files": ["README.md"]}}
    assert names() == initial | dependent | {"task_watch"}


def test_deferred_controls_keep_full_schemas_and_survive_resume(db_session):
    task = _task(db_session, {"capability_policy": "unified"})
    agent = ScriptedWorkerAgent(
        [worker_call("search_capabilities", {"query": name}) for name in ("task_watch", "task_find_sources")],
        worker_call("ask_user", {"question": "Continue?"}),
        worker_call("search_capabilities", {"query": "task_update_handoff"}),
        worker_call("finish", {"summary": "Done"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "blocked_user"
    TaskRepository(db_session).send_input(task.id, "Yes")
    db_session.commit()
    db_session.expire_all()
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"

    first, loaded, resumed, last = agent.tools
    assert first == loaded[:len(first)] and loaded == resumed
    initial = {d["function"]["name"]: d["function"] for d in first}
    assert initial.keys().isdisjoint(DEFERRED_CONTROLS)
    assert all(k in initial["task_search_capabilities"]["description"] for k in DEFERRED_CONTROLS)
    assert {d["function"]["name"] for d in loaded[len(first):]} == {
        "task_watch", "task_find_sources", "task_read_handoff_message",
    }
    canonical = {d["function"]["name"]: d for d in ControlRegistry().definitions()}
    for item in last[len(first):]:
        assert item == canonical[item["function"]["name"]]
    assert canonical["task_update_handoff"] in last
    assert "binding_update" not in json.loads(agent.contexts[1][-1].content)["current_state"]
    assert not db_session.query(AgentAction).filter_by(task_id=task.id).count()


def test_prior_control_call_exposes_schema_even_when_argument_rejected(db_session):
    task = _task(db_session, {"capability_policy": "unified"})
    agent = ScriptedWorkerAgent(
        worker_call("task_watch", {"unexpected": True}),
        worker_call("finish", {"summary": "Done"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    assert "task_watch" not in {item["function"]["name"] for item in agent.tools[0]}
    assert "task_watch" in {item["function"]["name"] for item in agent.tools[1]}
    assert task.usage["control_rejections"] == 1


def test_read_only_worker_can_load_deferred_tools_and_keep_them(db_session):
    task = _task(db_session, {"read_only": True})
    agent = ScriptedWorkerAgent(
        [worker_call("search_capabilities", {"query": name}) for name in ("run_shell", "read_text_file")],
        worker_call("update_plan", {"plan": ["Check files"]}),
        worker_call("finish", {"summary": "Checked definitions"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    first, second, third = [{item["function"]["name"] for item in batch} for batch in agent.tools]
    assert {"search_files", "read_file", "task_search_capabilities"} <= first
    assert "task_describe_capability" not in first
    query = next(item["function"]["parameters"] for item in agent.tools[0]
                 if item["function"]["name"] == "task_search_capabilities")
    assert set(query["properties"]) == {"query"} and query["required"] == ["query"]
    assert {"write_file", "edit_file", "apply_patch", "read_text_file", "run_shell"}.isdisjoint(first)
    assert second == third == first | {"run_shell", "read_text_file"}
    assert not db_session.query(AgentAction).filter_by(task_id=task.id).count()


def test_runtime_discovery_creates_no_action_and_records_state(db_session, monkeypatch) -> None:
    registry = ToolRegistry()
    registry.register(_probe_registration())
    registry.register(get_tool_registry().get("get_runtime_identity"))
    monkeypatch.setattr(CapabilityBroker, "available_registry", lambda *_: registry)
    task = _task(db_session, {"allowed_capabilities": ["get_runtime_identity", "probe_tool"]})
    agent = ScriptedWorkerAgent(
        worker_call("search_capabilities", {"query": "probe"}),
        worker_call("search_capabilities", {"query": "probe_tool"}),
        worker_call("get_runtime_identity"),
        worker_call("finish", {"summary": "done"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    assert result["status"] == TaskStatus.SUCCEEDED.value
    assert [item.capability_id for item in db_session.query(AgentAction).filter_by(task_id=task.id)] == [
        "get_runtime_identity"]
    db_session.refresh(task)
    discovery = discovery_state(task.task_state)
    assert task.usage["discovery_queries"] == 1
    assert discovery["queries"][0]["query"] == "probe"
    assert "probe_tool" in discovery["queries"][0]["capability_ids"]
    assert [item["capability_id"] for item in discovery["loaded"]] == ["probe_tool", "get_runtime_identity"]
    assert "get_runtime_identity" in {item["function"]["name"] for item in agent.tools[-1]}
    assert task.usage["discovery_steps"] == 2
    # 搜索结果作为 Tool 消息进入对话，下一轮仍在模型视野内。
    assert any("probe_tool" in str(message.content) for message in agent.contexts[1])


def test_duplicate_discovery_does_not_spend_search_or_end_task(db_session):
    task = _task(db_session, {})
    agent = ScriptedWorkerAgent(
        *(worker_call("search_capabilities", {"query": query})
          for query in ["unfindableqzx", "  UNFINDABLEQZX ", " ＵＮＦＩＮＤＡＢＬＥＱＺＸ "]),
        worker_call("finish", {"summary": "No matches.", "report_status": "partial"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "partial"
    assert task.usage["discovery_queries"] == 1 and task.usage["model_calls"] == 4


def test_discovery_continues_across_runs_after_more_than_eight_misses(db_session):
    task = _task(db_session, {})
    agent = ScriptedWorkerAgent(
        *(worker_call("search_capabilities", {"query": f"unfindableqx{s}"}) for s in "abcdefghij"),
        worker_call("finish", {"summary": "Checked alternatives.", "report_status": "partial"}),
    )
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    assert runtime.run(task.id)["continued"]
    result = runtime.run(task.id)
    assert result["status"] == "partial" and not result["report"].get("stop_reason")
    assert task.usage["discovery_queries"] == 10 and task.usage["model_calls"] == 11


def test_worker_binds_best_match_and_retains_candidates_across_runs(db_session, monkeypatch):
    registry = ToolRegistry()
    first = ["get_task_pr_status", *(f"alpha_{i}" for i in range(7))]
    second = [f"beta_{i}" for i in range(10)]
    for key in first + second:
        registry.register(_probe_registration(key=key))
    monkeypatch.setattr(CapabilityBroker, "available_registry", lambda *_: registry)

    def search(self, task, query, **kwargs):
        keys = first if query == "alpha" else second
        return {"tools": [{"capability_id": key, "in_scope": True} for key in keys],
                "mode": "lexical", "namespaces": [], "status": "ready"}

    monkeypatch.setattr(CapabilityBroker, "search_capabilities", search)
    task = _task(db_session, {"capability_policy": "unified"})
    agent = ScriptedWorkerAgent(
        worker_call("search_capabilities", {"query": "alpha"}),
        worker_call("search_capabilities", {"query": "beta", "limit": 10}),
        *(worker_call("search_capabilities", {"query": "alpha"}) for _ in range(6)),
        worker_call("finish", {"summary": "done"}),
    )
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    assert runtime.run(task.id)["continued"]
    assert runtime.run(task.id)["status"] == "succeeded"
    assert task.usage["discovery_queries"] == 2
    names = [[t["function"]["name"] for t in tools] for tools in agent.tools]
    assert names[1] == names[0] + first[:1]
    assert all(items == names[1] + second[:1] for items in names[2:])
    receipt = json.loads(next(m.content for m in agent.contexts[1] if m.type == "tool"))
    assert receipt["loaded"] == ["get_task_pr_status"] and not receipt["deferred"]
    assert [row["capability_id"] for row in receipt["matched_tools"]] == first[1:]
    assert "binding_update" not in task.task_state


def test_cached_search_rechecks_capacity_and_describe_reports_replacement(db_session, monkeypatch):
    from aiive.config import settings
    from aiive.task_runtime.control_tools import MODEL_CONTROL_NAMES

    registry = ToolRegistry()
    for key in ["alpha_tool", "beta_tool"]:
        registry.register(_probe_registration(key=key))
    monkeypatch.setattr(CapabilityBroker, "available_registry", lambda *_: registry)
    monkeypatch.setattr(settings, "aiive_llm_max_tools", len(MODEL_CONTROL_NAMES) + 1)
    task = _task(db_session, {"capability_policy": "unified"})
    search = worker_call("search_capabilities", {"query": "alpha"})
    agent = ScriptedWorkerAgent(
        search, worker_call("search_capabilities", {"query": "beta_tool"}), search,
        worker_call("finish", {"summary": "done"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    first, described, repeated = [json.loads(m.content) for m in agent.contexts[-1] if m.type == "tool"]
    assert first["loaded"] == ["alpha_tool"]
    assert described["released"] == ["alpha_tool"]
    assert repeated["reason"] == "duplicate_query"
    assert repeated["loaded"] == [] and repeated["deferred"] == ["alpha_tool"]
    assert agent.tools[-1][-1]["function"]["name"] == "beta_tool"


def test_same_batch_replacement_reports_final_binding_in_current_state(db_session, monkeypatch):
    from aiive.config import settings
    from aiive.task_runtime.control_tools import MODEL_CONTROL_NAMES

    registry = ToolRegistry()
    for key in ("alpha_tool", "beta_tool"):
        registry.register(_probe_registration(key=key))
    monkeypatch.setattr(CapabilityBroker, "available_registry", lambda *_: registry)
    monkeypatch.setattr(settings, "aiive_llm_max_tools", len(MODEL_CONTROL_NAMES) + 1)
    task = _task(db_session, {"capability_policy": "unified"})
    agent = ScriptedWorkerAgent(
        [worker_call("search_capabilities", {"query": "alpha_tool"}),
         worker_call("search_capabilities", {"query": "beta_tool"})],
        worker_call("finish", {"summary": "done"}),
    )
    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    update = json.loads(agent.contexts[-1][-1].content)["current_state"]["binding_update"]
    assert update["available"] == ["beta_tool"] and update["deferred"] == ["alpha_tool"]


def test_explicit_load_preserves_used_tools_and_residents_under_pressure(monkeypatch):
    from aiive.config import settings
    from aiive.task_runtime.control_tools import MODEL_CONTROL_NAMES

    registry = ToolRegistry()
    for key in ("read_file", "used_tool", "unused_tool", "new_tool"):
        registry.register(_probe_registration(key=key))
    monkeypatch.setattr(settings, "aiive_llm_max_tools", len(MODEL_CONTROL_NAMES) + 3)
    state = discovery_state({})
    assert activate_tools(registry, state, ["read_file", "used_tool"]).loaded == ["read_file"]
    assert activate_tools(registry, state, ["denied", "used_tool", "unused_tool"]).loaded == ["used_tool"]
    assert activate_tools(registry, state, ["unused_tool", "used_tool"]).loaded == ["unused_tool", "used_tool"]
    activate_tools(registry, state, ["used_tool"], mode="call")
    assert activate_tools(registry, state, ["new_tool"]).deferred == ["new_tool"]
    assert activate_tools(registry, state, ["new_tool"], mode="describe").released == ["unused_tool"]
    restored = json.loads(json.dumps(merge_state({}, state)))
    assert _bound_ids(registry, restored) == {"read_file", "used_tool", "new_tool"}


def test_finish_schema_only_offers_declared_criteria(db_session):
    task = _task(db_session, {"capability_policy": "unified"})
    controls = ControlRegistry()

    def parameters():
        return next(item["function"]["parameters"] for item in controls.definitions(task)
                    if item["function"]["name"] == "task_finish")

    task.task_brief = {**task.task_brief, "acceptance_criteria": ["说明运行版本"], "verification_contract": {}}
    assert "verification_claims" not in parameters()["properties"]
    assert "VerificationClaim" not in parameters().get("$defs", {})
    assert "evidence_refs" not in parameters()["properties"]
    task.task_brief = {**task.task_brief, "verification_contract": {"criteria": [
        {"id": "version", "description": "说明运行版本", "verification": "tool_result"},
    ]}}
    structured = parameters()
    assert "verification_claims" in structured["properties"]
    assert structured["$defs"]["VerificationClaim"]["properties"]["criterion_id"]["enum"] == ["version"]
    task.task_brief = {**task.task_brief, "verification_contract": {"criteria": []}}
    assert "verification_claims" not in parameters()["properties"]


def test_control_arguments_are_strict() -> None:
    controls = ControlRegistry()
    assert not controls.validate("task_search_capabilities", {}).ok
    assert not controls.validate("task_search_capabilities", {"query": "web", "capability_id": "read_file"}).ok
    assert not controls.validate("task_search_capabilities", {"capability_id": "  "}).ok
    assert not ControlRegistry().validate("task_search_capabilities", {"query": "  "}).ok
    assert not ControlRegistry().validate("task_describe_capability", {"capability_id": ""}).ok
    assert ControlRegistry().validate("task_search_capabilities", {"query": "web"}).ok
    watch = ControlRegistry().validate("task_watch", {"watch": {"watch_type": "time", "config": {"when": "now"}}})
    assert {(issue.path, issue.code) for issue in watch.issues} == {
        ("watch.config.when", "extra_forbidden"), ("watch.config.at", "missing"),
    }


def test_repeated_search_reloads_results_and_missing_id_reaches_repair(db_session):
    from aiive.task_runtime.capability_gap import gap_evidence

    task = _task(db_session, {})
    search = worker_call("search_capabilities", {"query": "get_runtime_identity"})
    agent = ScriptedWorkerAgent(search, search,
        worker_call("search_capabilities", {"capability_id": "missing_export_widget"}),
        worker_call("finish", {"report_status": "partial", "summary": "Export unavailable"}))
    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    first, second = [json.loads(msg.content) for msg in agent.contexts[2] if msg.type == "tool"]
    assert first == second
    assert first["loaded"] == ["get_runtime_identity"]
    assert "matched_tools" not in first
    assert not task.usage.get("discovery_queries")
    assert "get_runtime_identity" in {item["function"]["name"] for item in agent.tools[2]}
    gap = gap_evidence(db_session, task)
    assert gap["missing"] == ["missing_export_widget"]


def test_exact_query_rejects_out_of_scope_without_falling_back(db_session, monkeypatch):
    task = _task(db_session, {"capability_policy": "explicit", "allowed_capabilities": ["echo"]})
    monkeypatch.setattr(CapabilityBroker, "search_capabilities", lambda *_a, **_kw: pytest.fail("unexpected search"))
    agent = ScriptedWorkerAgent(
        worker_call("search_capabilities", {"query": "get_runtime_identity"}),
        worker_call("finish", {"summary": "Out of scope", "report_status": "partial"}),
    )
    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    receipt = json.loads(next(m.content for m in agent.contexts[1] if m.type == "tool"))
    assert receipt["error_type"] == "capability_scope_denied"
    assert "get_runtime_identity" not in {item["function"]["name"] for item in agent.tools[-1]}


def test_execution_does_not_depend_on_injection(db_session) -> None:
    task = _task(db_session, {"capability_policy": "unified"})
    agent = ScriptedWorkerAgent(
        worker_call("get_runtime_identity"), worker_call("finish", {"summary": "done"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    assert result["status"] == TaskStatus.SUCCEEDED.value
    action = db_session.query(AgentAction).filter(AgentAction.task_id == task.id).one()
    assert action.capability_id == "get_runtime_identity" and action.status == "succeeded"


def test_restricted_scope_still_blocks_unlisted_capability(db_session) -> None:
    task = _task(db_session, {"allowed_capabilities": ["echo"]})
    agent = ScriptedWorkerAgent(
        worker_call("get_runtime_identity"), worker_call("finish", {"summary": "blocked"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["status"] in {"partial", "succeeded"}
    assert db_session.query(AgentAction).filter_by(task_id=task.id).count() == 0


def test_dynamically_registered_tool_is_discoverable_without_prompt_change(db_session) -> None:
    registry = get_tool_registry()
    registry.register(_probe_registration("mcp 桥接工具：读取远端资源"))
    try:
        task = _task(db_session, {"capability_policy": "unified"})
        broker = CapabilityBroker(db_session)
        hits = broker.search_capabilities(task, "probe")
        assert "probe_tool" in [item["capability_id"] for item in hits["tools"]]
        definition = broker.describe_capability(task, "probe_tool")
        assert definition is not None and definition["descriptor_hash"] and definition["in_scope"]
    finally:
        registry.unregister("probe_tool")


def test_resident_entries_stay_visible_when_scope_is_restricted(db_session) -> None:
    task = _task(db_session, {"allowed_capabilities": ["get_runtime_identity"]})
    broker = CapabilityBroker(db_session)
    resident = {item["capability_id"] for item in resident_definitions(broker.available_registry(task))}
    assert "read_task_evidence" in resident
    agent = ScriptedWorkerAgent(worker_call("finish", {"summary": "done"}))
    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert "read_task_evidence" in {item["function"]["name"] for item in agent.tools[0]}


def test_historical_loaded_definition_respects_current_scope(db_session) -> None:
    task = _task(db_session, {"allowed_capabilities": ["echo"]})
    broker = CapabilityBroker(db_session)
    discovered = broker.available_registry(task)
    state = discovery_state({})
    assert activate_tools(discovered, state, ["web_search"], mode="describe").loaded == ["web_search"]
    assert "web_search" not in _bound_ids(broker.registry_for(task), state)


def test_auto_load_budget_and_explicit_oversized_definition(monkeypatch) -> None:
    from aiive.config import settings
    from aiive.runtime.token_counter import LiteLLMTokenCounter
    from aiive.tool_discovery.documents import DiscoveryMetadata
    from aiive.tool_discovery.service import DiscoveryService

    class BudgetTool(BaseTool):
        def _run(self, **kwargs):
            return kwargs

    registry = ToolRegistry()
    for index in range(8):
        key = f"budget_{index}"
        registry.register(BudgetTool(ToolDefinition(
            CapabilitySafetySchema(key, "local_builtin", "trusted", "low"),
            input_schema={"type": "object", "properties": {
                "text": {"type": "string", "description": "x" * (40_000 if index == 0 else 2_000)},
            }},
            discovery=DiscoveryMetadata(aliases=("find budget test",)),
        )))
    # 固定计数器，让是否超预算不依赖本机 tokenizer 或 fallback。
    def definition_size(text, *, padded):
        assert padded is False
        return len(text)

    monkeypatch.setattr(LiteLLMTokenCounter, "count_text", staticmethod(definition_size))
    monkeypatch.setattr(settings, "aiive_llm_context_window", 300_000)
    monkeypatch.setattr(settings, "aiive_tool_budget_ratio", 0.10)
    candidates = DiscoveryService().search(registry, "find budget test", limit=8)["tools"]
    discovery = discovery_state({})
    choices = [activate_tools(registry, discovery, [item["capability_id"]]) for item in candidates]
    loaded = [key for choice in choices for key in choice.loaded]
    assert len(loaded) == 7
    assert [key for choice in choices for key in choice.deferred] == ["budget_0"]

    oversized = registry.definition("budget_0")
    described = activate_tools(registry, discovery, ["budget_0"], mode="describe")
    assert described.released == loaded
    assert described.loaded == ["budget_0"]
    state = merge_state({}, discovery)
    assert "budget_0" in _bound_ids(registry, state)  # 最近显式加载的定义不截断
    assert next(item for item in bound_capabilities(registry, discovery_state(state))
                if item.safety.capability_id == "budget_0").definition.input_schema == oversized["input_schema"]


def test_worker_discovery_does_not_change_main_turn_definitions(db_session):
    from aiive.core.function_calling import function_definitions
    from aiive.runtime.turn_tool_surface import build_turn_tool_registry

    def main_definitions():
        return [function_definitions(build_turn_tool_registry(questions)) for questions in ([], [object()])]

    before = main_definitions()
    registry = get_tool_registry()
    registry.register(_probe_registration())
    try:
        task = _task(db_session, {"capability_policy": "unified"})
        broker = CapabilityBroker(db_session)
        matches = broker.search_capabilities(task, "probe_tool")["tools"]
        changes = activate_tools(broker.registry_for(task), {}, [item["capability_id"] for item in matches])
        assert "probe_tool" in changes.loaded
        assert main_definitions() == before
    finally:
        registry.unregister("probe_tool")


def test_worker_loads_two_skills_and_repairs_finish_evidence(db_session):
    from aiive.skills.catalog import selected_skill_ids
    from aiive.task_runtime.schemas import VerificationClaim

    thread = Thread(title="Skills and verification")
    db_session.add(thread)
    db_session.flush()
    repo = TaskRepository(db_session)
    task = repo.create_task(thread_id=thread.id, goal="Read runtime identity.",
                            task_brief={"verification_contract": {"criteria": [{
                                "id": "probe", "description": "Runtime identity receipt",
                                "verification": "tool_result", "capability_id": "get_runtime_identity",
                            }]}}, enqueue=False)
    other = repo.create_task(thread_id=thread.id, goal="Different task", enqueue=False)
    assert PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(
        worker_call("get_runtime_identity"), worker_call("finish", {"summary": "Other task."}),
    )).run(other.id)["status"] == "succeeded"
    unrelated = db_session.query(TaskEvidence).filter_by(task_id=other.id).one().id

    class Agent(ScriptedWorkerAgent):
        def decide(self, current, tools, *, execution=None, available=None):
            step = self.steps[0]
            if step["name"] == "task_finish" and step["args"].get("summary") == "Verified":
                local = db_session.query(TaskEvidence).filter_by(task_id=task.id).one()
                step["args"]["verification_claims"] = [
                    VerificationClaim(criterion_id="probe", refs=[local.id]).model_dump(mode="json")]
            return super().decide(current, tools, execution=execution, available=available)

    agent = Agent(
        worker_call("search_skills", {"query": "web_research"}),
        worker_call("load_skill", {"skill_id": "web_research"}),
        worker_call("load_skill", {"skill_id": "mcp_management"}),
        worker_call("get_runtime_identity"),
        worker_call("finish", {"summary": "Missing proof"}),
        worker_call("finish", {"summary": "Verified"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    assert result["status"] == "succeeded"
    assert unrelated not in result["report"]["evidence_refs"]
    assert selected_skill_ids(db_session.get(type(task), task.id)) == ["web_research", "mcp_management"]
    context = json.dumps(ContextEngine(db_session).task_context(db_session.get(type(task), task.id)))
    assert "allow_network" not in context and "allow_secrets" in context


def test_handoff_reads_only_declared_same_thread_message(db_session):
    thread, outside = Thread(title="Handoff"), Thread(title="Private")
    db_session.add_all([thread, outside])
    db_session.flush()
    events = []
    for origin, content in ((thread, "Use only read access"), (thread, "Unrelated transcript"),
                            (outside, "Private transcript")):
        turn = TurnRecord(thread_id=origin.id, turn_id=content[:20], status="completed")
        db_session.add(turn)
        db_session.flush()
        event = Event(thread_id=origin.id, turn_id=turn.turn_id, trace_id=turn.id,
                      event_type="user_message", payload={"content": content})
        db_session.add(event)
        db_session.flush()
        turn.request_event_id = event.id
        events.append(event)
    note = HandoffContext.model_validate({"user_constraints": [{"text": "Read access only", "sources": [
        {"kind": "message", "id": events[0].id},
    ]}]})
    repo = TaskRepository(db_session)
    task = repo.create_task(thread_id=thread.id, goal="Summarize", enqueue=False,
                            task_brief={"handoff_context": note.model_dump()})
    assert declared_reference(task, "message", events[0].id)
    assert not declared_reference(task, "message", events[1].id)
    assert visible_message(db_session, task, note.user_constraints[0].sources[0]) == events[0]
    context = ContextEngine(db_session).task_context(task)
    assert context["handoff"]["user_constraints"][0]["text"] == "Read access only"
    assert "Unrelated transcript" not in json.dumps(context)
    with pytest.raises(ValueError, match="handoff_message_unavailable"):
        repo.create_task(thread_id=thread.id, goal="Reject", enqueue=False, task_brief={"handoff_context": {
            "references": [{"kind": "message", "id": events[2].id}],
        }})
