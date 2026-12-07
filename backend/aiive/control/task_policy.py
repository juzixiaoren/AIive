"""Action 的确定性策略决策；LLM 不参与授权。"""
from __future__ import annotations

import ntpath
from dataclasses import dataclass
from typing import Any

from pathlib import Path

from aiive.control.scope import TaskScope, blocked_local_path
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.tools.base import BaseTool
from aiive.tools.shell_policy import (
    SHELL_CAPABILITIES,
    classify_shell_command,
    shell_path_violations,
)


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
        workspace_root: str | None = None,
        canonical_source_root: str = "",
    ) -> ActionPolicyDecision:
        if registration is None:
            return ActionPolicyDecision("block", "unknown_capability")
        issues = scope.validate_arguments(capability_id, arguments, path_parameters=registration.definition.path_parameters)
        if issues:
            return ActionPolicyDecision("block", ";".join(issues))
        safety = registration.safety
        if scope.read_only and safety.writes_external_world and capability_id not in SHELL_CAPABILITIES:
            return ActionPolicyDecision("block", "task_scope_is_read_only")
        if safety.can_access_secret and not scope.allow_secrets:
            return ActionPolicyDecision("block", "secret_access_not_in_task_scope")
        if capability_id == "install_mcp_sandbox" and arguments.get("env_keys") and not scope.allow_secrets:
            return ActionPolicyDecision("block", "mcp_environment_access_not_in_task_scope")
        configured_connection = (
            capability_id in {"publish_task_pr", "get_task_pr_status", "search_mcp", "install_mcp_sandbox",
                              "manage_mcp_capability", "web_search", "fetch_web_page"}
            or safety.definition_source == "remote_mcp"
        )
        if safety.uses_network and not (scope.allow_network or (scope.resolve_network and configured_connection)):
            return ActionPolicyDecision("block", "network_access_not_in_task_scope")
        if capability_id in SHELL_CAPABILITIES:
            command = str(arguments.get("command") or "")
            cwd = str(arguments.get("cwd") or "")
            remote = capability_id == "desktop_exec"
            if not cwd or not (scope.allowed_roots or scope.unrestricted_local):
                return ActionPolicyDecision("block", "shell_requires_scoped_cwd", "execution_resource_missing")
            verdict = classify_shell_command(command, windows_shell=remote and bool(ntpath.splitdrive(cwd)[0]))
            if scope.read_only and (not verdict.read_only or arguments.get("env") or arguments.get("background")):
                return ActionPolicyDecision("block", "task_scope_is_read_only")
            if not remote and arguments.get("env") and (
                not isinstance(arguments["env"], dict)
                or any(key not in scope.env for key in arguments["env"])
            ):
                return ActionPolicyDecision("block", "shell_environment_not_in_task_scope")
            if verdict.uses_network and not scope.allow_network:
                return ActionPolicyDecision("block", "network_access_not_in_task_scope")
            observed: list[str] = []
            violations, dynamic = shell_path_violations(
                command,
                cwd=cwd,
                allowed_roots=None if scope.unrestricted_local else (
                    (*scope.allowed_roots, workspace_root) if workspace_root else scope.allowed_roots
                ),
                remote=remote, excluded_root=canonical_source_root if workspace_root else "",
                workspace_exception=workspace_root or "",
                observed_paths=observed,
            )
            if violations:
                detail = ",".join(violations[:3])
                return ActionPolicyDecision("block", f"shell_path_outside_task_scope:{detail}", "shell_path_outside_task_scope")
            if not remote and any(blocked_local_path(Path(path)) for path in (cwd, *observed)):
                return ActionPolicyDecision("block", "protected_system_path")
            if dynamic and (trust or ToolTrustPolicy()).mode != "full_trust":
                return ActionPolicyDecision("approval", "shell_dynamic_path_requires_approval")
        scoped = registration.executor_kind != "desktop_node" and bool(scope.allowed_roots or scope.unrestricted_local)
        if reason := (trust or ToolTrustPolicy()).approval_reason(registration, arguments, scoped=scoped):
            return ActionPolicyDecision("approval", reason)
        return ActionPolicyDecision("allow", "task_scope_and_policy_allow")
