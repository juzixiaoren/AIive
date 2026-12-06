"""Task Action 到本地或 Desktop Node 的唯一执行边界。"""
from __future__ import annotations

import hashlib
import logging
import ntpath
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from aiive.context.run_context import RunContext
from aiive.control.scope import TASK_READ_CAPABILITIES, TaskScope, action_resource_keys, blocked_local_path, path_within
from aiive.control.task_policy import ActionPolicyDecision, TaskPolicyEngine
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.db.models import AgentAction, AgentRun, AgentTask, ApprovalRequest, Capability
from aiive.desktop.registry_overlay import build_registry_for_thread
from aiive.mcp.bootstrap import MCPTool, registered_tool_ids
from aiive.task_runtime.resource_locks import ResourceBusyError, ResourceLockService
from aiive.task_runtime.workspace import backend_workspaces, effective_scope, local_workspace, protected_path, protected_repository, protected_workspace
from aiive.task_runtime.tool_injection import WORKER_RESIDENT_CAPABILITIES
from aiive.tools.base import BaseTool, outcome_is_unknown
from aiive.tools.registry import ToolRegistry
from aiive.tools.tool_validation import validate_tool_params
from aiive.tool_discovery import DEFAULT_LIMIT
from aiive.runtime.agent_core import discover_capabilities

logger = logging.getLogger(__name__)
SELFDEV_LONG_ACTIONS = frozenset({"create_selfdev_plan", "apply_patch_to_inactive_slot", "run_selfdev_repair",
                                 "publish_task_pr", "get_task_pr_status"})
SELFDEV_HEARTBEAT_SECONDS = 30

WORKSPACE_TOOLS = frozenset({"read_file", "list_files", "search_files", "edit_file", "write_file", "apply_patch", "shell_session"})
OUTSIDE_WRITE_TOOLS = frozenset({"edit_file", "write_file", "safe_delete"})
PROTECTED_SOURCE_TOOLS = frozenset({
    "create_selfdev_plan", "apply_patch_to_inactive_slot", "run_selfdev_repair",
    "promote_slot", "publish_task_pr", "get_task_pr_status",
})

@dataclass(frozen=True)
class PreparedCapability:
    registration: BaseTool | None
    decision: ActionPolicyDecision
    workspace_arguments: dict[str, Any] | None = None
    workspace_id: str | None = None
    outside_workspace: bool = False


class CapabilityBroker:
    """Broker 同时强制 capability allowlist、路径 scope、policy、锁和定义指纹。"""

    def __init__(
        self,
        db: Session,
        *,
        policy: TaskPolicyEngine | None = None,
        locks: ResourceLockService | None = None,
    ) -> None:
        self.db: Session = db
        self.policy: TaskPolicyEngine = policy or TaskPolicyEngine()
        self.locks: ResourceLockService = locks or ResourceLockService()

    def registry_for(self, task: AgentTask, *, available: ToolRegistry | None = None) -> ToolRegistry:
        """执行视图：restricted 时裁剪到授权白名单，unified 时返回全部可用能力。"""
        scope = TaskScope.from_brief(task.task_brief or {})
        registry = available if available is not None else self.available_registry(task)
        if scope.capability_policy == "unified":
            return registry
        return registry.scoped(scope.allowed_capabilities | TASK_READ_CAPABILITIES)

    def available_registry(self, task: AgentTask) -> ToolRegistry:
        """发现视图：内置 + 在线桌面 + MCP 的完整可用能力，不按任务收窄。

        发现只回答"系统里有什么"，不代表获得执行授权；实际调用仍由
        registry_for 的授权视图与 TaskPolicyEngine 判定。
        """
        return build_registry_for_thread(self.db, task.thread_id, task.target_node_id)

    def search_capabilities(
        self, task: AgentTask, query: str, *, namespace_ids: list[str] | None = None,
        limit: int = DEFAULT_LIMIT,
        available: ToolRegistry | None = None,
    ) -> dict[str, Any]:
        """检索同一快照中的目录，为 Worker 选择预算内的执行定义引用。"""
        from aiive.task_runtime.tool_injection import select_search_definitions

        available = (available if available is not None else self.available_registry(task)).snapshot()
        execution = self.registry_for(task, available=available)
        from aiive.experience.families import family_for
        result = discover_capabilities(
            self.db, available, execution, query, family_for(task.goal), namespace_ids=namespace_ids, limit=limit,
        )
        if result.get("experience_uses"):
            from aiive.experience.insights import source_payload
            from aiive.forget.durable_sources import persist_sources

            refs = source_payload(self.db, result["experience_uses"])
            persist_sources(self.db, "agent_task", task.id, {
                "source_turn_record_id": refs.get("turn_record", []),
                "source_event_ids": refs.get("event", []),
                "memory_ids": refs.get("memory_record", []),
            })
        from aiive.task_runtime.read_repository import inherit_sources
        from aiive.tools.derived_capabilities import transform_parents

        inherit_sources(self.db, "agent_task", task.id, transform_parents(
            self.db, (entry["capability_id"] for entry in result["tools"]),
        ))
        for entry in result["tools"]:
            entry["in_scope"] = execution.get(entry["capability_id"]) is not None
        result["loaded"] = select_search_definitions(
            execution, result["tools"], resident_ids=WORKER_RESIDENT_CAPABILITIES,
        )
        return result

    def describe_capability(
        self, task: AgentTask, capability_id: str, *, available: ToolRegistry | None = None,
    ) -> dict[str, Any] | None:
        """从执行视图读取定义，授权范围外仅返回目录摘要。"""
        available = (available if available is not None else self.available_registry(task)).snapshot()
        definition = self.registry_for(task, available=available).definition(capability_id)
        summary = available.summary(capability_id)
        if definition is not None or summary is not None:
            from aiive.task_runtime.read_repository import inherit_sources
            from aiive.tools.derived_capabilities import transform_parents

            inherit_sources(self.db, "agent_task", task.id, transform_parents(self.db, [capability_id]))
        if definition is not None:
            return {**definition, "in_scope": True}
        if summary is not None:
            return {**summary, "description": summary["description"][:500], "in_scope": False}
        return None

    def list_capabilities(self, task: AgentTask) -> list[dict[str, Any]]:
        return self.registry_for(task).list_all()

    def prepare(
        self, task: AgentTask, capability_id: str, arguments: dict[str, Any],
        *, available: ToolRegistry | None = None, trust: ToolTrustPolicy | None = None,
        workspace_id: str | None = None,
    ) -> PreparedCapability:
        available = available if available is not None else self.available_registry(task)
        registration = available.get(capability_id)
        if registration is None:
            if capability_id.startswith("desktop_"):
                return PreparedCapability(None, ActionPolicyDecision(
                    "block", "desktop_node_or_capability_unavailable", "execution_resource_missing",
                ))
            reason = "capability_disabled" if self._is_disabled(capability_id=capability_id) else "unknown_capability"
            return PreparedCapability(None, ActionPolicyDecision("block", reason))
        if isinstance(registration, MCPTool) and self.db.query(Capability.id).filter(
            Capability.capability_id == registration.db_capability_id, Capability.state == "disabled",
        ).first() is not None:
            return PreparedCapability(None, ActionPolicyDecision("block", "capability_disabled"))
        if not validate_tool_params(registration, arguments).ok:
            return PreparedCapability(registration, ActionPolicyDecision("block", "invalid_tool_arguments"))
        desktop = registration.executor_kind == "desktop_node"
        if desktop and workspace_id is not None:
            return PreparedCapability(registration, ActionPolicyDecision("block", "backend_workspace_not_valid_for_desktop"))
        workspaces = backend_workspaces(task)
        placement_tools = WORKSPACE_TOOLS | {"run_shell", "read_text_file"}
        if not desktop and workspace_id is None:
            if capability_id in PROTECTED_SOURCE_TOOLS:
                protected = protected_workspace(task)
                workspace_id = next((identity for identity, entry in workspaces.items() if entry is protected), None)
            elif capability_id == "shell_session" and workspaces:
                from aiive.tools.shell_sessions import session_workspace

                try:
                    workspace_id = session_workspace(task.id, arguments["session_id"])
                except (ValueError, OSError):
                    return PreparedCapability(registration, ActionPolicyDecision("block", "shell_session_not_found"))
            elif capability_id in placement_tools:
                operands = [Path(value).expanduser().resolve() for name, value in arguments.items()
                            if name in registration.definition.path_parameters and isinstance(value, str)
                            and Path(value).expanduser().is_absolute()]
                matches = [identity for identity, item in workspaces.items()
                           if operands and all(any(path.is_relative_to(Path(root)) for root in
                                                  (item.get("path"), item.get("request_root")) if root)
                                               for path in operands)]
                if len(matches) == 1:
                    workspace_id = matches[0]
                elif operands and len(matches) == 0 and (
                    effective_scope(task).unrestricted_local or (
                        capability_id in OUTSIDE_WRITE_TOOLS and effective_scope(task).approve_outside_workspace
                    )
                ):
                    pass
                elif len(workspaces) == 1:
                    workspace_id = next(iter(workspaces))
                elif workspaces:
                    return PreparedCapability(registration, ActionPolicyDecision("block", "workspace_id_required"))
            else:
                operands = [Path(value).expanduser().resolve() for name, value in arguments.items()
                            if name in registration.definition.path_parameters and isinstance(value, str) and Path(value).expanduser().is_absolute()]
                matches = []
                for identity, item in workspaces.items():
                    root = item.get("path") or (item.get("request_root") if item.get("isolation") == "shared" else None)
                    if root and any(path.is_relative_to(Path(root).resolve()) for path in operands):
                        matches.append(identity)
                if len(matches) == 1:
                    workspace_id = matches[0]
                elif len(matches) > 1:
                    return PreparedCapability(registration, ActionPolicyDecision("block", "multiple_workspace_operands"))
        workspace = local_workspace(task, workspace_id) if workspace_id is not None else {}
        scope = effective_scope(task, desktop=desktop, workspace_id=workspace_id, node_id=registration.executor_node_id)
        outside_write = (
            not desktop and workspace_id is None and scope.approve_outside_workspace
            and capability_id in OUTSIDE_WRITE_TOOLS and Path(str(arguments.get("path", ""))).is_absolute()
            and not any(path_within(str(arguments["path"]), root) for root in scope.allowed_roots)
        )
        if outside_write:
            scope = replace(scope, unrestricted_local=True)
        if workspace_id is not None and not scope.allowed_roots:
            reason = workspace.get("error")
            return PreparedCapability(registration, ActionPolicyDecision(
                "block", f"task_workspace_unavailable:{reason}" if reason else "task_workspace_unavailable",
                "execution_resource_missing",
            ), workspace_id=workspace_id)
        if capability_id == "manage_mcp_capability" and arguments.get("action") in {"verify", "enable"}:
            managed = self.db.query(Capability).filter_by(capability_id=arguments.get("capability_id")).one_or_none()
            if managed and ((managed.definition or {}).get("launch") or {}).get("env_keys") and not scope.allow_secrets:
                return PreparedCapability(registration, ActionPolicyDecision("block", "secret_access_not_in_task_scope"))
        protected = bool(workspace.get("protected_source"))
        workspace_root = workspace.get("path") if capability_id in placement_tools else None
        if capability_id in WORKSPACE_TOOLS and not (workspace_root or scope.unrestricted_local):
            return PreparedCapability(registration, ActionPolicyDecision(
                "block", "task_workspace_required: select an authorized directory or discovered project",
                "execution_resource_missing",
            ))
        if capability_id in PROTECTED_SOURCE_TOOLS and (
            not protected or workspace.get("isolation") != "git_worktree" or workspace.get("path") not in scope.allowed_roots
        ):
            return PreparedCapability(registration, ActionPolicyDecision(
                "block", "protected_source_workspace_required", "execution_resource_missing",
            ))
        try:
            logical = dict(arguments)
            if protected and workspace_root:
                canonical = Path(workspace["source_repository"])
                for key in registration.definition.path_parameters:
                    value = logical.get(key)
                    if isinstance(value, str) and Path(value).is_absolute():
                        path = Path(value).resolve()
                        if path.is_relative_to(canonical) and not path.is_relative_to(Path(workspace_root)):
                            logical[key] = str(path.relative_to(canonical))
            resolved = self.resolve_arguments(scope, workspace_root, registration, capability_id, logical)
        except (ValueError, OSError, RuntimeError) as exc:
            return PreparedCapability(registration, ActionPolicyDecision("block", str(exc)), workspace_id=workspace_id)
        if not desktop and any(blocked_local_path(Path(value)) for name, value in resolved.items()
                               if name in registration.definition.path_parameters and isinstance(value, str) and value):
            return PreparedCapability(registration, ActionPolicyDecision("block", "protected_system_path"),
                                      resolved, workspace_id)
        lifecycle_block = self._lifecycle_block(task, registration, capability_id, resolved, workspace, workspace_id)
        if lifecycle_block:
            return PreparedCapability(registration, ActionPolicyDecision("block", lifecycle_block), resolved, workspace_id)
        if self._read_only_workspace(task, registration, capability_id, resolved, workspace, scope):
            return PreparedCapability(registration, ActionPolicyDecision("block", "workspace_is_read_only"), resolved, workspace_id)
        if workspace_id and registration.safety.writes_external_world and capability_id != "shell_session":
            from aiive.tools.shell_sessions import task_has_live_sessions

            if task_has_live_sessions(task.id, workspace_id=workspace_id):
                return PreparedCapability(registration, ActionPolicyDecision("block", "workspace_shell_session_active"),
                                          resolved, workspace_id)
        trust = trust or ToolTrustPolicy.load(self.db)
        decision = self.policy.decide(
            registration, scope, capability_id, resolved, trust=trust,
            workspace_root=workspace_root, canonical_source_root=workspace.get("source_repository") or "",
        )
        if outside_write and decision.outcome != "block" and trust.approval_reason(registration, resolved):
            decision = ActionPolicyDecision("approval", "outside_workspace_write_requires_approval")
        return PreparedCapability(registration, decision, workspace_arguments=resolved, workspace_id=workspace_id,
                                  outside_workspace=outside_write)

    @staticmethod
    def workspace_context(task: AgentTask, workspace_id: str | None) -> dict[str, Any]:
        workspace = local_workspace(task, workspace_id) if workspace_id is not None else {}
        return {
            "task_workspace": workspace.get("path") or "",
            "canonical_source_root": workspace.get("source_repository") or "",
            "workspace_env": effective_scope(task, workspace_id=workspace_id).env,
            "task_workspace_id": workspace_id or "",
        }

    def resolve_arguments(
        self, scope: TaskScope, workspace: str | None, registration: BaseTool,
        capability_id: str, arguments: dict[str, Any],
    ) -> dict[str, Any]:
        if registration.executor_kind == "desktop_node":
            return arguments
        if workspace and capability_id == "run_shell":
            from aiive.tools.shell_policy import scoped_shell_cwd

            return {**arguments, "cwd": scoped_shell_cwd(workspace, arguments.get("cwd") or ".", scope.allowed_roots)}
        if workspace and capability_id in WORKSPACE_TOOLS | {"read_text_file"}:
            return self.workspace_arguments(workspace, registration.definition.path_parameters, arguments)
        if scope.unrestricted_local and capability_id in WORKSPACE_TOOLS | {"read_text_file", "run_shell"}:
            from aiive.task_runtime.workspace import default_worker_directory

            key = "cwd" if capability_id == "run_shell" else "path"
            if key in registration.definition.path_parameters:
                return {**arguments, key: str((Path(default_worker_directory()) /
                                               Path(arguments.get(key) or ".").expanduser()).resolve())}
        return {
            key: str(Path(value).expanduser().resolve()) if key in registration.definition.path_parameters and isinstance(value, str) and value
            else value for key, value in arguments.items()
        }

    @staticmethod
    def _read_only_workspace(
        task: AgentTask, registration: BaseTool, capability_id: str, arguments: dict[str, Any],
        workspace: dict[str, Any], scope: TaskScope,
    ) -> bool:
        from aiive.tools.shell_policy import SHELL_CAPABILITIES, classify_shell_command, shell_path_violations

        if not registration.safety.writes_external_world:
            return False
        remote = registration.executor_kind == "desktop_node"
        if remote:
            restricted = [item["root"] for item in (task.task_brief or {}).get("workspace_requests", [])
                          if item["resource"] == "desktop_directory" and item["access"] == "read_only"]
        else:
            restricted = [item["path"] for item in backend_workspaces(task).values()
                          if item.get("access") == "read_only" and item.get("path")]
        if not restricted:
            return False
        selected_read_only = workspace.get("access") == "read_only"
        if capability_id in SHELL_CAPABILITIES:
            cwd = str(arguments.get("cwd") or "")
            command = str(arguments.get("command") or "")
            verdict = classify_shell_command(command, windows_shell=remote and bool(ntpath.splitdrive(cwd)[0]))
            if verdict.read_only and not (arguments.get("env") or arguments.get("background")):
                return False
            for root in restricted:
                if selected_read_only or path_within(cwd, root):
                    return True
                paths, dynamic = shell_path_violations(command, cwd=cwd, allowed_roots=None, excluded_root=root, remote=remote)
                if paths or (dynamic and any(path_within(root, grant) or path_within(grant, root) for grant in scope.allowed_roots)):
                    return True
            return False
        return (selected_read_only and capability_id in WORKSPACE_TOOLS | PROTECTED_SOURCE_TOOLS
                or any(key in registration.definition.path_parameters and isinstance(value, str)
                       and any(path_within(value, root) or path_within(root, value) for root in restricted)
                       for key, value in arguments.items()))

    @staticmethod
    def workspace_arguments(workspace: str, path_parameters: tuple[str, ...], arguments: dict[str, Any]) -> dict[str, Any]:
        root = Path(workspace).resolve()
        resolved = dict(arguments)
        for key in path_parameters:
            if key not in arguments:
                continue
            target = (root / (arguments[key] or ".")).resolve()
            if not target.is_relative_to(root):
                raise ValueError("path_outside_task_workspace")
            resolved[key] = str(target)
        return resolved

    def _lifecycle_block(
        self, task: AgentTask, registration: BaseTool, capability_id: str, arguments: dict[str, Any],
        workspace: dict[str, Any], workspace_id: str | None,
    ) -> str | None:
        from aiive.project_paths import slots_root, source_root
        from aiive.tools.shell_policy import SHELL_CAPABILITIES, classify_shell_command, shell_path_violations

        remote = registration.executor_kind == "desktop_node"
        if not remote and capability_id in SHELL_CAPABILITIES and not workspace.get("protected_source"):
            command = str(arguments.get("command") or "")
            cwd = str(arguments.get("cwd") or "")
            verdict = classify_shell_command(command)
            if cwd and (not verdict.read_only or arguments.get("env") or arguments.get("background")):
                directory = Path(cwd)
                if protected_path(directory) or any(protected_repository(root) for root in (directory, *directory.parents)):
                    return "protected_source_requires_candidate_tools"
                for root in (source_root(), slots_root()):
                    paths, _ = shell_path_violations(
                        command, cwd=cwd, allowed_roots=None, excluded_root=str(root),
                    )
                    if paths:
                        return "protected_source_requires_candidate_tools"
        if not remote and registration.safety.writes_external_world and capability_id not in SHELL_CAPABILITIES:
            for name, value in arguments.items():
                if name not in registration.definition.path_parameters or not isinstance(value, str) or not value:
                    continue
                path = Path(value).resolve()
                if workspace.get("protected_source") and workspace.get("isolation") == "git_worktree" and (
                    capability_id in WORKSPACE_TOOLS and path.is_relative_to(Path(workspace["path"]))
                ):
                    continue
                if protected_path(path) or any(root.is_relative_to(path) for root in (source_root(), slots_root())) or any(
                    protected_repository(root) for root in (path, *path.parents)
                ):
                    return "protected_source_requires_candidate_tools"
        initial = (task.task_brief or {}).get("initial_input") or {}
        if capability_id == "publish_task_pr" and not initial.get("publish_pr_requested"):
            return "publication_not_requested"
        promotes = capability_id == "promote_slot" or (
            capability_id == "run_selfdev_repair" and arguments.get("promote") is True
        )
        if promotes and not initial.get("promote_requested"):
            return "promotion_not_requested"
        if capability_id == "rollback_slot" and not initial.get("rollback_requested"):
            return "rollback_not_requested"
        if capability_id in {"publish_task_pr", "promote_slot"}:
            from aiive.task_runtime.workspace import verified_workspace_hash
            from aiive.task_runtime.verification import verified_delivery

            delivery = (task.task_state or {}).get("workspace_delivery") or {}
            digest = delivery.get("hash")
            if not digest or not verified_delivery(self.db, task, digest) or verified_workspace_hash(task.id, workspace_id) != digest:
                return "candidate_requires_passing_isolated_evaluation"
            if capability_id == "publish_task_pr" and arguments.get("workspace_hash") != digest:
                return "publication_requires_current_verified_workspace_hash"
            if capability_id == "promote_slot":
                from aiive.supervisor.slot_manager import SlotManager

                candidate = next(item for item in SlotManager().list_slots() if not item.active)
                if (candidate.manifest.get("workspace_task_id") != task.id
                        or candidate.manifest.get("workspace_hash") != digest):
                    return "candidate_does_not_match_verified_workspace"
        return None

    def _is_disabled(self, *, capability_id: str) -> bool:
        """该工具是否属于某个已被显式停用的能力。"""
        rows = self.db.query(Capability).filter(Capability.state == "disabled").yield_per(100)
        return any(capability_id in registered_tool_ids(cap) for cap in rows)

    def has_approval(self, action: AgentAction) -> bool:
        return action.requires_approval and self.db.query(ApprovalRequest.id).filter(
            ApprovalRequest.action_id == action.id,
            ApprovalRequest.status == "succeeded",
            ApprovalRequest.decision == "approve",
        ).first() is not None

    @staticmethod
    def validate_preconditions(action: AgentAction, prepared: PreparedCapability) -> list[str]:
        """对服务端可观察的文件 preconditions 做 TOCTOU 前置校验。

        Desktop 文件仍会在 Node 紧邻副作用前重验同一 preconditions。
        """
        if prepared.registration is None or prepared.decision.outcome == "block":
            return []
        issues: list[str] = []
        pre = action.preconditions or {}
        if not pre:
            return []
        if set(pre) - {"exists", "sha256", "size", "mtime_ns", "file_id"}:
            return ["precondition_unsupported_field"]
        arguments = prepared.workspace_arguments or action.arguments
        path_value = next((arguments[name] for name in prepared.registration.definition.path_parameters
                           if isinstance(arguments.get(name), str) and arguments[name]), None)
        if path_value is None:
            return ["precondition_path_required"]
        if action.target_node_id:
            return issues
        path = Path(path_value).expanduser()
        if pre.get("exists") is True and not path.exists():
            issues.append("precondition_missing_path")
        if pre.get("exists") is False and path.exists():
            issues.append("precondition_path_already_exists")
        expected = pre.get("sha256")
        if expected and not path.is_file():
            issues.append("precondition_sha256_requires_file")
        elif expected:
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            if actual.casefold() != str(expected).casefold():
                issues.append("precondition_sha256_changed")
        if not path.exists() and any(pre.get(key) is not None for key in ("size", "mtime_ns", "file_id")):
            issues.append("precondition_metadata_requires_path")
        if path.exists():
            stat = path.stat()
            expected_size = pre.get("size")
            if expected_size is not None:
                try:
                    if stat.st_size != int(expected_size):
                        issues.append("precondition_size_changed")
                except (TypeError, ValueError):
                    issues.append("precondition_size_invalid")
            expected_mtime = pre.get("mtime_ns")
            if expected_mtime is not None:
                try:
                    if stat.st_mtime_ns != int(expected_mtime):
                        issues.append("precondition_mtime_changed")
                except (TypeError, ValueError):
                    issues.append("precondition_mtime_invalid")
            expected_file_id = pre.get("file_id")
            actual_file_id = f"{stat.st_dev}:{stat.st_ino}"
            if expected_file_id is not None and str(expected_file_id) != actual_file_id:
                issues.append("precondition_file_id_changed")
        return issues

    def dispatch(
        self, task: AgentTask, run: AgentRun, action: AgentAction, *, trust: ToolTrustPolicy | None = None,
    ) -> dict[str, Any]:
        from aiive.worker.outbox_execution_auth import require_execution_authorization
        from aiive.worker.job_source_guard import task_sources_visible

        require_execution_authorization()
        from aiive.task_runtime.read_repository import TaskReadRepository
        if not task_sources_visible(self.db, task.id) or not TaskReadRepository(self.db).visible_child("agent_action", action):
            return {"ok": False, "error": "forget_source_blocked", "error_type": "source_blocked"}
        available = self.available_registry(task)
        registry = self.registry_for(task, available=available)
        prepared = self.prepare(task, action.capability_id, action.arguments or {}, available=available, trust=trust,
                                workspace_id=action.workspace_id)
        registration = prepared.registration
        if registration is None:
            # 停用与"从未存在"必须区分：停用是用户显式动作，任务应按可恢复错误处理，
            # 不能当成工具名写错（unknown_tool）。
            if prepared.decision.reason == "capability_disabled":
                return {
                    "ok": False,
                    "error": "capability_disabled",
                    "error_type": "capability_disabled",
                }
            return {"ok": False, "error": prepared.decision.reason,
                    "error_type": prepared.decision.error_code or "unknown_tool"}
        if registration.executor_kind == "desktop_node" and registration.executor_node_id != action.target_node_id:
            return {"ok": False, "error": "desktop_node_changed", "error_type": "descriptor_changed"}
        if registration.safety.descriptor_hash != action.descriptor_hash:
            return {"ok": False, "error": "descriptor_changed", "error_type": "descriptor_changed"}
        if prepared.decision.outcome == "block" or (
            prepared.decision.outcome == "approval" and not self.has_approval(action)
        ):
            return {"ok": False, "error": prepared.decision.reason, "error_type": "policy_denied",
                    "error_code": prepared.decision.error_code}
        workspace = self.workspace_context(task, prepared.workspace_id)
        arguments = action.arguments or {}
        scope = effective_scope(task, desktop=registration.executor_kind == "desktop_node",
                                workspace_id=prepared.workspace_id, node_id=registration.executor_node_id)
        if prepared.outside_workspace:
            scope = replace(scope, unrestricted_local=True)
        if action.capability_id == "run_selfdev_repair":
            workspace["workspace_validation_network"] = scope.allow_network
        if action.capability_id == "run_shell" and prepared.workspace_id and local_workspace(task, prepared.workspace_id).get("protected_source"):
            workspace["workspace_env"] = {}
            workspace["isolate_shell"] = True
            workspace["isolated_shell_network"] = scope.allow_network
            workspace["isolated_shell_read_only"] = (
                scope.read_only or local_workspace(task, prepared.workspace_id).get("access") == "read_only"
            )
        resource_arguments = prepared.workspace_arguments if prepared.workspace_arguments is not None else arguments
        issues = self.validate_preconditions(action, prepared)
        if issues:
            return {"ok": False, "error": ";".join(issues), "error_type": "precondition_failed"}

        resources = action_resource_keys(
            action.capability_id,
            resource_arguments,
            action.target_node_id,
            mutates_resources=registration.safety.writes_external_world,
            path_parameters=registration.definition.path_parameters,
        )
        if workspace["task_workspace"] and registration.safety.writes_external_world:
            resources = sorted(set(resources) | {f"server:workspace:{workspace['task_workspace']}"})
        try:
            grant = self.locks.acquire(
                self.db,
                task_id=task.id,
                action_id=action.id,
                resource_keys=resources,
            )
            # 锁必须在外部副作用前可被其他 Worker 看到。
            self.db.commit()
        except ResourceBusyError as error:
            self.db.rollback()
            return {"ok": False, "error": str(error), "error_type": "resource_busy"}
        except Exception:
            self.db.rollback()
            raise

        release_grant = True
        try:
            from aiive.tools.executor import ToolExecutor
            from aiive.task_runtime.repository import TaskRepository

            next_heartbeat = time.monotonic() + SELFDEV_HEARTBEAT_SECONDS

            def renew_execution() -> None:
                nonlocal next_heartbeat
                if time.monotonic() < next_heartbeat:
                    return
                next_heartbeat = time.monotonic() + SELFDEV_HEARTBEAT_SECONDS
                try:
                    TaskRepository(self.db).renew_run(run, lease_seconds=900)
                    if self.locks.renew(self.db, grant, lease_seconds=900) != len(grant.resource_keys):
                        logger.error("SelfDev Action %s lost a resource lease", action.id)
                    self.db.commit()
                except Exception:
                    self.db.rollback()
                    logger.exception("Failed to renew SelfDev Action lease")

            result = ToolExecutor(registry).execute(
                action.capability_id,
                arguments if registration.executor_kind == "desktop_node" else resource_arguments,
                "task_runtime",
                RunContext(thread_id=task.thread_id, trace_id=task.id, source="task_runtime",
                           task_id=task.id, agent_run_id=run.id, action_id=action.id,
                           unrestricted_local=scope.unrestricted_local,
                           shell_allowed_roots=scope.allowed_roots, **workspace, user_timezone=(task.task_brief.get("initial_input") or {}).get("user_timezone")),
                expected_descriptor_hash=action.descriptor_hash, channel="task_action",
                on_wait=renew_execution if action.capability_id in SELFDEV_LONG_ACTIONS | {"run_shell"} else None,
                authorization={
                    "node_id": registration.executor_node_id, "task_id": task.id, "run_id": run.id,
                    "action_id": action.id, "idempotency_key": action.idempotency_key,
                    "arguments_hash": action.arguments_hash, "capability_id": action.capability_id,
                    "params": action.arguments or {}, "preconditions": action.preconditions or {},
                    "scope": scope.as_envelope(), "fencing_token": action.execution_token or str(uuid.uuid4()),
                    "timeout_seconds": registration.safety.timeout_seconds or 30,
                },
            )
            if outcome_is_unknown(result):
                # 结果未知的 Action 保留资源锁，避免后续 Action 与未确认副作用并发。
                release_grant = False
            return result
        except Exception:
            release_grant = False
            raise
        finally:
            if release_grant:
                try:
                    self.locks.release(self.db, grant)
                    self.db.commit()
                except Exception:
                    self.db.rollback()
