"""Action 的确定性策略决策；LLM 不参与授权。

Worker 的文件/Shell/网络访问不受 TaskScope 的路径或域名限制；
这里只判定 capability 白名单、密钥授权与实例级信任审批。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aiive.control.scope import TaskScope
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.tools.base import BaseTool


@dataclass(frozen=True)
class ActionPolicyDecision:
    outcome: str  # allow | approval | block
    reason: str
    error_code: str = ""


class TaskPolicyEngine:
    def decide(
        self,
        registration: BaseTool | None,
        scope: TaskScope,
        capability_id: str,
        arguments: dict[str, Any],
        *,
        trust: ToolTrustPolicy | None = None,
    ) -> ActionPolicyDecision:
        if registration is None:
            return ActionPolicyDecision("block", "unknown_capability")
        issues = scope.validate_arguments(capability_id, arguments, path_parameters=registration.definition.path_parameters)
        if issues:
            return ActionPolicyDecision("block", ";".join(issues))
        safety = registration.safety
        uses_credential = capability_id == "http_request" and bool(arguments.get("credential"))
        if (safety.can_access_secret or uses_credential) and not scope.allow_secrets:
            return ActionPolicyDecision("block", "secret_access_not_in_task_scope")
        if capability_id == "install_mcp_sandbox" and arguments.get("env_keys") and not scope.allow_secrets:
            return ActionPolicyDecision("block", "mcp_environment_access_not_in_task_scope")
        # Worker 直接操作真实文件系统，视为已 scoped；不因文件写入或项目命令追加人工审批。
        if reason := (trust or ToolTrustPolicy()).approval_reason(
            registration, arguments, scoped=True, worker_local=True,
        ):
            return ActionPolicyDecision("approval", reason)
        return ActionPolicyDecision("allow", "task_scope_and_policy_allow")
