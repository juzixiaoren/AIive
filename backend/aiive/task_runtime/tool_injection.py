"""Worker 工具注入策略：常驻核心能力 + 按需发现，不注入全量 Schema。

模型以工具的原生名称和原生输入 Schema 调用；这里只决定“本轮绑定哪些定义”。
"""
from __future__ import annotations

import unicodedata
from typing import Any, Literal

from aiive.core.function_calling import model_function_name
from aiive.db.models import AgentTask
from aiive.runtime.context_budget import ContextBudget
from aiive.runtime.tool_bindings import BindingChanges, DynamicTools, search_bindings
from aiive.task_runtime.control_tools import MODEL_CONTROL_NAMES
from aiive.tool_discovery import MAX_LIMIT, MAX_QUERY_CHARS
from aiive.tools.base import BaseTool
from aiive.tools.registry import ToolRegistry

WORKER_RESIDENT_CAPABILITIES: tuple[str, ...] = (
    "run_shell", "shell_session", "read_file", "list_files", "search_files", "edit_file", "write_file",
    "apply_patch", "safe_delete",
    "read_task_evidence", "read_task_artifact", "list_task_files",
)
# 仅保留最近几次搜索的精简回执，完整历史在任务事件中。
RECENT_QUERY_RESULTS = 6
STATE_KEY = "tool_discovery"


worker_tool_name = model_function_name


def normalize_query(query: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", query).casefold().split())[:MAX_QUERY_CHARS]


def _resident(execution: ToolRegistry, task: AgentTask | None) -> dict[str, BaseTool]:
    """Initial bindings only. A deferred tool can still be loaded through normal discovery."""
    brief = task.task_brief if task is not None else None
    scope = (brief or {}).get("scope") or {}
    tools = {key: tool for key in WORKER_RESIDENT_CAPABILITIES if (tool := execution.get(key)) is not None}
    if task is not None and (task.task_state or {}).get("required_attachment_ids"):
        if reader := execution.get("read_attachment"):
            tools["read_attachment"] = reader
    if scope.get("read_only") and scope.get("capability_policy") != "explicit":
        tools = {key: tool for key, tool in tools.items() if not tool.safety.writes_external_world}
    if "read_file" not in tools and (legacy := execution.get("read_text_file")) is not None:
        tools["read_text_file"] = legacy
    return tools


def resident_definitions(registry: ToolRegistry) -> list[dict[str, Any]]:
    return [definition for key in _resident(registry, None) if (definition := registry.definition(key)) is not None]


def discovery_state(task_state: dict[str, Any] | None) -> dict[str, Any]:
    """读取并规范化工具发现状态；结构损坏时退回空状态。"""
    raw = (task_state or {}).get(STATE_KEY)
    raw = raw if isinstance(raw, dict) else {}
    queries = raw.get("queries")
    loaded = raw.get("loaded")
    used = raw.get("used")
    return {
        "used": list(used) if isinstance(used, list) else [],
        "queries": [item for item in queries if isinstance(item, dict)] if isinstance(queries, list) else [],
        "loaded": [item for item in loaded if isinstance(item, dict)] if isinstance(loaded, list) else [],
    }


def record_search(
    task_state: dict[str, Any] | None, query: str, capability_ids: list[str],
    *, namespace_ids: list[str] | None = None, matched_namespace_ids: list[str] | None = None,
) -> dict[str, Any]:
    """记录查询与匹配的 ID，工具 Schema 每次按当前注册表重新解析。"""
    state = discovery_state(task_state)
    entry = {
        "query": normalize_query(query),
        "capability_ids": list(dict.fromkeys(capability_ids))[:MAX_LIMIT],
        "namespace_ids": sorted(set(namespace_ids or []))[:MAX_LIMIT],
        "matched_namespace_ids": list(dict.fromkeys(matched_namespace_ids or []))[:MAX_LIMIT],
    }
    queries = [
        item for item in state["queries"]
        if (item.get("query"), item.get("namespace_ids") or []) != (entry["query"], entry["namespace_ids"])
    ]
    queries.append(entry)
    state["queries"] = queries[-RECENT_QUERY_RESULTS:]
    return state


def merge_state(task_state: dict[str, Any] | None, discovery: dict[str, Any]) -> dict[str, Any]:
    """把发现状态写回 task_state，保留其他键不变。"""
    merged = dict(task_state or {})
    merged[STATE_KEY] = discovery
    return merged


def _active(execution: ToolRegistry, discovery: dict[str, Any], resident: dict[str, BaseTool]) -> dict[str, BaseTool]:
    """任务只持久化引用。权限、在线状态和契约指纹以本轮快照为准。"""
    active = {}
    for item in discovery.get("loaded", []):
        key = item.get("capability_id")
        if not key or key in resident:
            continue
        tool = execution.get(key)
        if tool is not None and tool.safety.descriptor_hash == item.get("descriptor_hash"):
            active[key] = tool
    return active


def bound_capabilities(
    execution: ToolRegistry, discovery: dict[str, Any], *, task: AgentTask | None = None,
) -> list[BaseTool]:
    """绑定只投影当前有效的清单，保持顺序，不在发送前再次裁剪。"""
    resident = _resident(execution, task)
    return [*resident.values(), *_active(execution, discovery, resident).values()]


def activate_tools(
    execution: ToolRegistry, discovery: dict[str, Any], requested: list[str], *,
    mode: Literal["search", "describe", "call"] = "search", task: AgentTask | None = None,
) -> BindingChanges:
    """搜索、缓存命中、显式加载和直接调用共用同一份任务清单。

    搜索和直接调用只增不减。只有按 ID 显式加载才可换出旧定义，
    先换出未使用的搜索结果，再按实际调用或显式加载时间从早到晚换出。
    """
    fixed = _resident(execution, task)
    resident = set(fixed)
    active = _active(execution, discovery, fixed)
    # Reserve the complete control set so activating a child or skill cannot evict previously loaded tools.
    bindings = DynamicTools(
        len(MODEL_CONTROL_NAMES) + len(resident), ContextBudget.worker().hard_input_limit,
        active=active, used=[k for k in discovery.get("used", []) if k in active],
    )
    authorized = {key: tool for key in requested if (tool := execution.get(key)) is not None}
    selected = search_bindings(list(authorized), resident.union(active)) if mode == "search" else list(authorized)
    changes = bindings.activate({key: authorized[key] for key in selected if key not in resident}, mode=mode)
    visible = resident.union(changes.loaded)
    changes.loaded = [key for key in dict.fromkeys(requested) if key in visible]
    discovery["used"] = bindings.used
    discovery["loaded"] = [
        {"capability_id": k, "descriptor_hash": tool.safety.descriptor_hash} for k, tool in bindings.active.items()
    ]
    return changes
