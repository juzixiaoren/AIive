"""Task Action 到本地或 Desktop Node 的唯一执行边界。"""
from __future__ import annotations

import hashlib
import logging
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from sqlalchemy.orm import Session

from aiive.context.run_context import RunContext
from aiive.control.scope import TaskScope, action_resource_keys
from aiive.control.task_policy import ActionPolicyDecision, TaskPolicyEngine
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.db.models import AgentAction, AgentRun, AgentTask, ApprovalRequest, Capability
from aiive.desktop.registry_overlay import build_registry_for_thread
from aiive.mcp.bootstrap import MCPTool, registered_tool_ids
from aiive.project_paths import scratch_root, source_root, task_checkout, task_scratch, worker_cwd
from aiive.task_runtime.resource_locks import ResourceBusyError, ResourceLockService
from aiive.tools.base import BaseTool, outcome_is_unknown
from aiive.tools.registry import ToolRegistry
from aiive.tools.tool_validation import validate_tool_params
from aiive.tool_discovery import DEFAULT_LIMIT
from aiive.runtime.agent_core import discover_capabilities

logger = logging.getLogger(__name__)
SELFDEV_LONG_ACTIONS = frozenset({"create_selfdev_plan", "apply_patch_to_inactive_slot", "run_selfdev_tests",
                                 "publish_task_pr", "get_task_pr_status"})
SELFDEV_HEARTBEAT_SECONDS = 30

@dataclass(frozen=True)
class PreparedCapability:
    registration: BaseTool | None
    decision: ActionPolicyDecision
    workspace_arguments: dict[str, Any] | None = None

    def local_file_read(self, action: AgentAction) -> bool:
        """The same dispatch contract permits parallel reads and recovery without reconciliation."""
        tool = self.registration
        if (tool is None or action.target_node_id or action.requires_approval
                or self.decision.outcome != "allow" or tool.safety.descriptor_hash != action.descriptor_hash
                or not tool.definition.idempotent or tool.safety.writes_external_world or tool.safety.can_delete
                or tool.safety.uses_network or tool.safety.can_access_secret):
            return False
        arguments = self.workspace_arguments or {}
        return any(isinstance(arguments.get(key), str) for key in tool.definition.path_parameters)


class CapabilityViews(NamedTuple):
    """同一时刻的发现目录和任务授权视图，仅在单次决策或同批调用内使用。"""

    available: ToolRegistry
    execution: ToolRegistry


class CapabilityBroker:
    """Broker 强制 capability allowlist、policy、锁和定义指纹；文件路径由工具与 OS 权限决定。"""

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
        """执行视图：与派发时的 TaskScope 使用同一份能力集合。"""
        scope = TaskScope.from_brief(task.task_brief or {})
        registry = available if available is not None else self.available_registry(task)
        if scope.capability_policy == "unified":
            return registry
        return registry.scoped(scope.execution_ids)

    def available_registry(self, task: AgentTask) -> ToolRegistry:
        """发现视图：内置 + 在线桌面 + MCP 的完整可用能力，不按任务收窄。

        发现只回答"系统里有什么"，不代表获得执行授权；实际调用仍由
        registry_for 的授权视图与 TaskPolicyEngine 判定。
        """
        return build_registry_for_thread(self.db, task.thread_id, task.target_node_id)

    def snapshot(self, task: AgentTask) -> CapabilityViews:
        available = self.available_registry(task).snapshot()
        return CapabilityViews(available, self.registry_for(task, available=available))

    def search_capabilities(
        self, task: AgentTask, query: str, *, namespace_ids: list[str] | None = None,
        limit: int = DEFAULT_LIMIT,
        views: CapabilityViews | None = None,
    ) -> dict[str, Any]:
        """只返回目录匹配和当前授权。绑定由任务按已有清单决定。"""
        available, execution = views or self.snapshot(task)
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
        return result

    def describe_capability(
        self, task: AgentTask, capability_id: str, *, views: CapabilityViews | None = None,
    ) -> dict[str, Any] | None:
        """从执行视图读取定义，授权范围外仅返回目录摘要。"""
        available, execution = views or self.snapshot(task)
        definition = execution.definition(capability_id)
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
        trust = trust or ToolTrustPolicy.load(self.db)
        scope = TaskScope.from_brief(task.task_brief or {}, full_trust=trust.mode == "full_trust")
        if capability_id == "manage_mcp_capability" and arguments.get("action") in {"verify", "enable"}:
            managed = self.db.query(Capability).filter_by(capability_id=arguments.get("capability_id")).one_or_none()
            if managed and ((managed.definition or {}).get("launch") or {}).get("env_keys") and not scope.allow_secrets:
                return PreparedCapability(registration, ActionPolicyDecision("block", "secret_access_not_in_task_scope"))
        try:
            resolved = self.resolve_arguments(
                registration, arguments, task_checkout(task).get("path", ""), scratch=task_scratch(task),
            )
        except (ValueError, OSError, RuntimeError) as exc:
            return PreparedCapability(registration, ActionPolicyDecision("block", str(exc)))
        if lifecycle_block := self._lifecycle_block(task, capability_id):
            return PreparedCapability(registration, ActionPolicyDecision("block", lifecycle_block), resolved)
        decision = self.policy.decide(registration, scope, capability_id, resolved, trust=trust)
        return PreparedCapability(registration, decision, resolved)

    @staticmethod
    def resolve_arguments(
        registration: BaseTool, arguments: dict[str, Any], checkout: str = "", *, scratch: Path | None = None,
    ) -> dict[str, Any]:
        """先解析一次，再把同一组路径交给策略、锁和执行器。远端路径交给目标节点。"""
        paths = registration.definition.path_parameters
        if registration.executor_kind == "desktop_node" or not paths:
            return arguments
        # Explicit self-development tools address a repository even before a checkout exists.
        root = worker_cwd(checkout) if "workspace" in paths else scratch or worker_cwd(checkout)
        resolved = dict(arguments)
        properties = (registration.input_schema or {}).get("properties", {})
        for key in paths:
            value = arguments.get(key, properties.get(key, {}).get("default"))
            if isinstance(value, str) and value:
                target = root / Path(value).expanduser()
                if root == scratch and target.is_relative_to(root):
                    if root.is_symlink() or root.parent.is_symlink():
                        raise ValueError("invalid_task_directory")
                    root.mkdir(mode=0o700, parents=True, exist_ok=True)
                if checkout and target.is_relative_to(source_root()) and not target.is_relative_to(scratch_root()):
                    target = root / target.relative_to(source_root())
                # Exclusive creation must test the named entry, including a dangling symlink.
                if registration.safety.capability_id == "write_file" and arguments.get("create_only"):
                    resolved[key] = str(target.parent.resolve() / target.name)
                else:
                    resolved[key] = str(target.resolve())
        if checkout and registration.safety.capability_id == "apply_patch":
            # Translate only structured patch headers from a pre-allocation read.
            import re
            resolved["patch"] = re.sub(
                r"(?m)^(\*\*\* (?:Update|Add|Delete) File: )" + re.escape(str(source_root())) + r"(?=[/\\])",
                lambda m: m[1] + checkout, arguments.get("patch", ""),
            )
        return resolved

    @staticmethod
    def _lifecycle_block(task: AgentTask, capability_id: str) -> str | None:
        """仅保留显式的晋升/回滚用户请求校验，不再有 workspace/hash 门禁。"""
        initial = (task.task_brief or {}).get("initial_input") or {}
        promotes = capability_id == "promote_slot"
        if promotes and not initial.get("promote_requested"):
            return "promotion_not_requested"
        if capability_id == "rollback_slot" and not initial.get("rollback_requested"):
            return "rollback_not_requested"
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
        trust = trust or ToolTrustPolicy.load(self.db)
        prepared = self.prepare(task, action.capability_id, action.arguments or {}, available=available, trust=trust)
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
        arguments = action.arguments or {}
        scope = TaskScope.from_brief(task.task_brief or {}, full_trust=trust.mode == "full_trust")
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

            task_env = dict(scope.env)
            workspace = task_checkout(task)
            if action.capability_id == "run_shell" and (
                task_scratch(task) or Path(resource_arguments["cwd"]).is_relative_to(scratch_root())
            ):
                # Scratch commands keep the same Python environment even in a mixed checkout batch.
                workspace = {}
                task_env.setdefault("PYTHONPATH", None)
                task_env.setdefault("AIIVE_SOURCE_ROOT", None)
            result = ToolExecutor(registry).execute(
                action.capability_id,
                arguments if registration.executor_kind == "desktop_node" else resource_arguments,
                "task_runtime",
                RunContext(thread_id=task.thread_id, trace_id=task.id, source="task_runtime",
                           task_id=task.id, agent_run_id=run.id, action_id=action.id,
                           task_env=task_env, development_workspace=workspace,
                           user_timezone=(task.task_brief.get("initial_input") or {}).get("user_timezone")),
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
