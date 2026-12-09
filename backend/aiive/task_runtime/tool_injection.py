"""Worker 工具注入策略：常驻核心能力 + 按需发现，不注入全量 Schema。

模型以工具的原生名称和原生输入 Schema 调用；这里只决定“本轮绑定哪些定义”。
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import Any

from aiive.core.function_calling import FUNCTION_NAME_PATTERN
from aiive.tool_discovery import MAX_LIMIT, MAX_QUERY_CHARS
from aiive.tools.base import BaseTool
from aiive.tools.registry import ToolRegistry

WORKER_RESIDENT_CAPABILITIES: tuple[str, ...] = (
    "run_shell", "shell_session", "read_file", "list_files", "search_files", "edit_file", "write_file",
    "apply_patch", "safe_delete", "read_text_file",
    "read_task_evidence", "read_task_artifact", "list_task_files", "read_continuation_report",
    "read_experience_episode",
)
FULL_INJECTION_MAX_CHARS = 36_000
MAX_LOADED_DEFINITIONS = 16
# Bound only the results shown in Context. The deduplication index and event history survive across Runs.
RECENT_QUERY_RESULTS = 6
STATE_KEY = "tool_discovery"


def worker_tool_name(capability_id: str) -> str:
    """Provider-compatible function name for capability IDs containing namespaces or versions."""
    if FUNCTION_NAME_PATTERN.fullmatch(capability_id):
        return capability_id
    stem = re.sub(r"[^a-zA-Z0-9_-]", "_", capability_id)[:47]
    suffix = hashlib.sha256(capability_id.encode("utf-8")).hexdigest()[:16]
    return f"{stem}_{suffix}"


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
    return {
        "queries": [item for item in queries if isinstance(item, dict)] if isinstance(queries, list) else [],
        "loaded": [item for item in loaded if isinstance(item, dict)] if isinstance(loaded, list) else [],
    }


def record_search(
    task_state: dict[str, Any] | None, query: str, capability_ids: list[str],
    *, namespace_ids: list[str] | None = None, matched_namespace_ids: list[str] | None = None,
    loaded: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """记录一次目录检索结果（只存 id，Schema 每次重新解析，避免陈旧缓存）。"""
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
    if loaded:
        _update_loaded(state, loaded)
    return state


def record_definition(
    task_state: dict[str, Any] | None, capability_id: str, descriptor_hash: str,
) -> dict[str, Any]:
    """记录已加载定义，只保存 id 与指纹；Schema 在绑定时按当前注册表重建。"""
    state = discovery_state(task_state)
    _update_loaded(state, [{"capability_id": capability_id, "descriptor_hash": descriptor_hash}])
    return state


def _update_loaded(state: dict[str, Any], entries: list[dict[str, str]]) -> None:
    updated_ids = {item["capability_id"] for item in entries}
    loaded = [item for item in state["loaded"] if item.get("capability_id") not in updated_ids]
    state["loaded"] = (loaded + entries)[-MAX_LOADED_DEFINITIONS:]


def merge_state(task_state: dict[str, Any] | None, discovery: dict[str, Any]) -> dict[str, Any]:
    """把发现状态写回 task_state，保留其他键不变。"""
    merged = dict(task_state or {})
    merged[STATE_KEY] = discovery
    return merged


def _definition_size(definition: dict[str, Any]) -> int:
    return len(json.dumps({
        "capability_id": definition["capability_id"],
        "description": definition.get("description", ""),
        "input_schema": definition["input_schema"],
    }, ensure_ascii=False))


def select_search_definitions(
    execution: ToolRegistry, candidates: list[dict[str, Any]],
    *, resident_ids: tuple[str, ...] = WORKER_RESIDENT_CAPABILITIES,
) -> list[dict[str, str]]:
    """按检索顺序选择能与常驻定义一同绑定的 Schema 引用。"""
    remaining = FULL_INJECTION_MAX_CHARS
    bound_resident = set()
    for definition in resident_definitions(execution, resident_ids):
        size = _definition_size(definition)
        if size <= remaining:
            remaining -= size
            bound_resident.add(definition["capability_id"])
    selected = []
    for candidate in candidates:
        if candidate.get("in_scope") is not True:
            continue
        capability_id = candidate["capability_id"]
        definition = execution.definition(capability_id)
        if definition is None or definition["descriptor_hash"] != candidate["descriptor_hash"]:
            continue
        if capability_id in bound_resident:
            continue
        size = _definition_size(definition)
        if size <= remaining:
            remaining -= size
            selected.append({"capability_id": capability_id, "descriptor_hash": definition["descriptor_hash"]})
            if len(selected) == MAX_LOADED_DEFINITIONS:
                break
    return selected


def bound_capabilities(
    execution: ToolRegistry,
    discovery: dict[str, Any],
    *,
    resident_ids: tuple[str, ...] = WORKER_RESIDENT_CAPABILITIES,
) -> list[BaseTool]:
    """本轮直接绑定给模型的工具：常驻能力 + 已加载定义，按当前注册表重建。

    已加载项只保存 id 与定义指纹；工具被卸载或定义变化时不绑定旧 Schema，
    模型需要重新 task_describe_capability。最近显式加载的一个定义总是绑定，
    其余按剩余空间装填。
    """
    selected: list[BaseTool] = []
    seen: set[str] = set()
    remaining = FULL_INJECTION_MAX_CHARS
    for capability_id in resident_ids:
        registration = execution.get(capability_id)
        definition = execution.definition(capability_id)
        if registration is None or definition is None:
            continue
        seen.add(capability_id)
        remaining -= _definition_size(definition)
        selected.append(registration)
    loaded = list(discovery.get("loaded") or [])
    for index, item in enumerate(loaded):
        capability_id = str(item.get("capability_id") or "")
        expected = str(item.get("descriptor_hash") or "")
        registration = execution.get(capability_id) if capability_id else None
        definition = execution.definition(capability_id) if registration is not None else None
        if registration is None or definition is None or definition["descriptor_hash"] != expected or capability_id in seen:
            continue
        size = _definition_size(definition)
        if size > remaining and index != len(loaded) - 1:
            continue
        seen.add(capability_id)
        remaining -= size
        selected.append(registration)
    return selected
