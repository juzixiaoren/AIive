"""Worker 工具注入策略：常驻核心能力 + 按需发现，不注入全量 Schema。

模型以工具的原生名称和原生输入 Schema 调用；这里只决定“本轮绑定哪些定义”。
"""
from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from typing import Any, Literal

from aiive.config import settings
from aiive.core.function_calling import function_definition, model_function_name
from aiive.runtime.context_budget import ContextBudget
from aiive.runtime.token_counter import LiteLLMTokenCounter
from aiive.task_runtime.control_tools import CONTROL_NAMES
from aiive.tool_discovery import MAX_LIMIT, MAX_QUERY_CHARS
from aiive.tools.base import BaseTool
from aiive.tools.registry import ToolRegistry

WORKER_RESIDENT_CAPABILITIES: tuple[str, ...] = (
    "run_shell", "shell_session", "read_file", "list_files", "search_files", "edit_file", "write_file",
    "apply_patch", "safe_delete", "read_text_file",
    "read_task_evidence", "read_task_artifact", "list_task_files", "read_continuation_report",
    "read_experience_episode", "report_harness_issue",
)
# 仅保留最近几次搜索的精简回执，完整历史在任务事件中。
RECENT_QUERY_RESULTS = 6
STATE_KEY = "tool_discovery"


worker_tool_name = model_function_name


def normalize_query(query: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", query).casefold().split())[:MAX_QUERY_CHARS]


def resident_definitions(
    registry: ToolRegistry,
    capability_ids: tuple[str, ...] = WORKER_RESIDENT_CAPABILITIES,
) -> list[dict[str, Any]]:
    """从给定（授权）视图中取出实际存在的常驻能力完整定义。"""
    definitions: list[dict[str, Any]] = []
    for capability_id in capability_ids:
        definition = registry.definition(capability_id)
        if definition is not None:
            definitions.append(definition)
    return definitions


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


def wire_definition(tool: BaseTool) -> dict[str, Any]:
    return {"type": "function", "function": {
        **function_definition(tool), "name": worker_tool_name(tool.safety.capability_id),
    }}


def _schema_tokens(tool: BaseTool) -> int:
    return LiteLLMTokenCounter.count_text(json.dumps(wire_definition(tool), ensure_ascii=False))


def _active(execution: ToolRegistry, discovery: dict[str, Any]) -> dict[str, BaseTool]:
    """任务只持久化引用。权限、在线状态和契约指纹以本轮快照为准。"""
    active = {}
    for item in discovery.get("loaded", []):
        key = item.get("capability_id")
        if not key or key in WORKER_RESIDENT_CAPABILITIES:
            continue
        tool = execution.get(key)
        if tool is not None and tool.safety.descriptor_hash == item.get("descriptor_hash"):
            active[key] = tool
    return active


def bound_capabilities(execution: ToolRegistry, discovery: dict[str, Any]) -> list[BaseTool]:
    """绑定只投影当前有效的清单，保持顺序，不在发送前再次裁剪。"""
    resident = [tool for key in WORKER_RESIDENT_CAPABILITIES if (tool := execution.get(key)) is not None]
    return [*resident, *_active(execution, discovery).values()]


@dataclass
class BindingChanges:
    loaded: list[str]
    deferred: list[str]
    released: list[str]


def activate_tools(
    execution: ToolRegistry, discovery: dict[str, Any], requested: list[str], *,
    mode: Literal["search", "describe", "call"] = "search",
) -> BindingChanges:
    """搜索、缓存命中、显式加载和直接调用共用同一份任务清单。

    搜索和直接调用只增不减。只有按 ID 显式加载才可换出旧定义，
    先换出未使用的搜索结果，再按实际调用或显式加载时间从早到晚换出。
    """
    active = _active(execution, discovery)
    used = [key for key in discovery.get("used", []) if key in active]
    changes = BindingChanges([], [], [])
    resident = {k for k in WORKER_RESIDENT_CAPABILITIES if execution.get(k) is not None}
    slots = settings.aiive_worker_max_tools - len(CONTROL_NAMES) - len(resident)
    input_limit = ContextBudget.worker().hard_input_limit
    budget = int(input_limit * settings.aiive_worker_tool_budget_ratio)
    sizes: dict[str, int] | None = None
    for key in dict.fromkeys(requested):
        tool = execution.get(key)
        if tool is None:
            continue
        if key in resident:
            changes.loaded.append(key)
            continue
        if key not in active:
            if sizes is None:
                sizes = {k: _schema_tokens(t) for k, t in active.items()}
            size = _schema_tokens(tool)
            if slots <= 0 or size >= input_limit:
                changes.deferred.append(key)
                continue
            if mode == "describe":
                # 一个大定义允许单独超出自动加载预算，仍受完整请求的上下文预算约束。
                victims = [k for k in active if k not in used] + used
                for victim in victims:
                    if len(active) < slots and sum(sizes.values()) + size <= budget:
                        break
                    del active[victim], sizes[victim]
                    changes.released.append(victim)
            elif len(active) >= slots or sum(sizes.values()) + size > budget:
                changes.deferred.append(key)
                continue
            sizes[key] = size
            active[key] = tool
        if mode != "search":
            used = [k for k in used if k != key and k in active] + [key]
        changes.loaded.append(key)
    discovery["used"] = used
    discovery["loaded"] = [
        {"capability_id": k, "descriptor_hash": tool.safety.descriptor_hash} for k, tool in active.items()
    ]
    return changes
