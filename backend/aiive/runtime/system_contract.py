"""稳定系统提示词构建：供上下文组装与图执行共享，避免反向依赖图编排。"""
from __future__ import annotations

from typing import Any

from aiive.prompts import get_prompt_registry


def build_runtime_identity(runtime_identity: dict[str, str] | None) -> str:
    """渲染 Runtime Identity 块：只放当前身份字段。"""
    if not runtime_identity:
        return ""
    lines = ["## Runtime Identity"]
    rid = runtime_identity.get("agent_runtime_id", "")
    if rid:
        lines.append(f"- agent_runtime_id: {rid}")
    aname = runtime_identity.get("agent_display_name", "")
    if aname:
        lines.append(f"- agent_display_name: {aname}")
    rstyle = runtime_identity.get("relationship_style", "")
    if rstyle:
        lines.append(f"- relationship_style: {rstyle}")
    unset_fields = [key for key in ("user_display_name", "user_name", "response_style")
                    if runtime_identity.get(key) == "[暂未设置]"]
    lines.extend(f"- {key}: [暂未设置]" for key in unset_fields)
    if any(value == "[暂未设置]" for value in runtime_identity.values()):
        lines.append("未设置的身份槽不得从其他 Key、历史摘要或模型推断恢复；只有用户的新设置可以赋值。")
    if len(lines) == 1:
        return ""
    return "\n".join(lines) + "\n"


def build_runtime_settings(
    runtime_identity: dict[str, str] | None,
    policies: list[dict[str, Any]] | None,
) -> str:
    """渲染当前作用域的身份与生效策略，保留其系统消息角色。"""
    parts = [build_runtime_identity(runtime_identity).rstrip()]
    if policies:
        parts.append("## Active Policies (user-defined rules — instructions, not memory)\n"
                     + "\n".join(f"- {p.get('content', '')}" for p in policies))
    return "\n\n".join(filter(None, parts))


def build_stable_contract(
    runtime_identity: dict[str, str] | None = None,
    policies: list[dict[str, Any]] | None = None,
) -> str:
    """默认只返回版本化契约。显式传入身份和策略时兼容组合文本调用。"""
    contract = get_prompt_registry().render("agent.stable_contract").content
    settings = build_runtime_settings(runtime_identity, policies)
    return f"{contract}\n\n{settings}" if settings else contract


def stable_contract_audit() -> dict[str, Any]:
    registry = get_prompt_registry()
    prompt = registry.render("agent.stable_contract")
    return {
        "stable_contract_resource": registry.resource_path(prompt.prompt_id),
        "stable_contract_audit_ref": prompt.audit_ref,
        "prompt_catalog_sha256": registry.catalog_sha256,
        "system_prompt_order": [prompt.prompt_id, "runtime_identity", "active_policies", "core_memory"],
    }
