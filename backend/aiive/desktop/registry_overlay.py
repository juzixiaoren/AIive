"""为单个 Turn 构建包含在线 Desktop Node 本地能力的工具注册表快照。"""
from __future__ import annotations

import logging
from typing import override, Any

from sqlalchemy.orm import Session

from aiive.desktop.connection_manager import desktop_connection_manager
from aiive.db.models import DesktopNode
from aiive.desktop.node_service import desktop_node_service
from aiive.desktop.protocol import definition_for
from aiive.desktop.schemas import DesktopCapability
from aiive.tool_discovery.documents import DiscoveryMetadata
from aiive.tools.registry import (
    CapabilitySafetySchema,
    ToolDefinition,
    ToolRegistry,
    get_tool_registry,
)

from aiive.tools.base import BaseTool, CancellationPolicy

logger = logging.getLogger(__name__)

def _json_type_to_parameter(value: Any) -> str:
    mapping = {
        "string": "str",
        "integer": "int",
        "number": "float",
        "boolean": "bool",
        "array": "list",
        "object": "dict",
    }
    if isinstance(value, list):
        value = next((item for item in value if item != "null"), "string")
    return mapping.get(str(value), "str")


def _schema_parameters(schema: dict[str, Any]) -> dict[str, Any]:
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return {}
    required = set(schema.get("required", []) or [])
    result: dict[str, Any] = {}
    for name, raw in properties.items():
        definition = raw if isinstance(raw, dict) else {}
        result[str(name)] = {
            "type": _json_type_to_parameter(definition.get("type", "string")),
            "description": str(definition.get("description", "")),
            "required": name in required,
            **({"enum": definition["enum"]} if isinstance(definition.get("enum"), list) else {}),
            **({"default": definition["default"]} if "default" in definition else {}),
        }
    return result


class DesktopTool(BaseTool):
    @override
    def _run(self, **params: Any) -> Any:
        return desktop_connection_manager.dispatch_sync(self.executor_node_id, self.safety.capability_id,
                                                        params, self.safety.timeout_seconds)


def build_registry_for_thread(
    db: Session, thread_id: str, target_node_id: str | None = None,
) -> ToolRegistry:
    """复制基础注册表，并叠加线程或 Task 显式指定的在线节点能力。"""
    from aiive.mcp.bootstrap import sync_registry_candidates
    registry = get_tool_registry().snapshot()
    sync_registry_candidates(db, registry)
    from aiive.tools.derived_capabilities import load_json_transforms

    load_json_transforms(db, registry)
    try:
        node = desktop_node_service.resolve_task_node(db, thread_id, target_node_id)
    except Exception:
        logger.exception("解析 Desktop Node 失败，本轮不注入桌面工具: thread_id=%s", thread_id)
        return registry
    if node is None or not desktop_connection_manager.is_connected(node.id):
        return registry
    register_desktop_tools(registry, node)
    return registry


def register_desktop_tools(registry: ToolRegistry, node: DesktopNode) -> None:
    for raw_capability in node.capabilities or []:
        try:
            capability = DesktopCapability.model_validate(raw_capability)
        except Exception:
            logger.warning("忽略无效 Desktop capability: node_id=%s", node.id, exc_info=True)
            continue
        definition = definition_for(capability.name)
        if definition is None:
            logger.warning(
                "忽略服务端未定义的 Desktop capability: node_id=%s capability=%s",
                node.id, capability.name,
            )
            continue
        registry.register(DesktopTool(ToolDefinition(
            safety=CapabilitySafetySchema(
                capability_id=capability.name,
                definition_source="desktop_node",
                definition_trust_level="server_defined",
                risk_level=definition.risk_level,
                requires_confirmation=definition.requires_confirmation,
                writes_external_world=definition.writes_external_world,
                can_access_secret=definition.can_access_secret,
                can_delete=definition.can_delete,
                allowed_instruction_sources=["task_runtime"],
                # WebSocket dispatcher 先收敛为确定结果或 execution_unknown；外层
                # Registry 多留 5 秒，避免两个相同截止时间互相竞态。
                timeout_seconds=definition.timeout_seconds,
                effect_mode=definition.effect_mode,
            ),
            description=f"[桌面:{node.name}] {definition.description}",
            parameters=_schema_parameters(definition.input_schema or {}),
            input_schema=definition.input_schema or {},
            path_parameters=definition.path_parameters,
            executor_kind="desktop_node",
            executor_node_id=node.id,
            cancellation_policy=CancellationPolicy.REMOTE if capability.name == "desktop_exec" and capability.cancellation_policy == "remote" else CancellationPolicy.NONE,
            supports_reconciliation=True,
            discovery=DiscoveryMetadata(
                namespace_id=f"desktop:{node.id}",
                namespace_name=node.name,
                namespace_description=f"在线桌面节点 {node.name} 提供的本地能力",
                raw_name=capability.name,
            ),
        )))
