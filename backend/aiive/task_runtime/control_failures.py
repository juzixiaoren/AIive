"""Control receipts and replay guards for failures tied to observable policy inputs."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from aiive.control.scope import TaskScope
from aiive.db.models import AgentAction, AgentTask
from aiive.project_paths import slots_root, source_root
from aiive.storage.data_paths import data_path
from aiive.task_runtime.repository import sha256_json
from aiive.task_runtime.schemas import ControlDecision
from aiive.task_runtime.workspace import (
    WorkspaceManager, backend_workspaces, configured_local_roots, effective_scope, protected_repository, workspace_requests,
)

_MAX_RECEIPTS = 32
_SCOPE_DENIALS = {
    "workspace_root_outside_task_scope": "workspace_scope_denied",
    "watch_path_outside_task_scope": "watch_scope_denied",
    "desktop_watch_path_outside_task_scope": "watch_scope_denied",
}
_WORKSPACE_CONFLICTS = {
    "duplicate_workspace_id", "duplicate_backend_workspace_root", "overlapping_backend_workspace_roots",
    "managed_workspace_cannot_be_requested_as_source", "one_protected_candidate_workspace_per_task",
    "workspace_contains_protected_source", "protected_source_requires_isolated_repository",
}
_ARGUMENT_ERRORS = {
    "backend_workspace_id_reserved", "desktop_workspace_requires_absolute_directory",
    "git_worktree_requires_git_repository", "snapshot_requires_backend_directory",
    "watch_path_requires_absolute_backend_path", "node_watch_requires_node_id",
    "replacement_requires_backend_workspace",
}
# 替换失败工作区的判定还依赖该工作区上的 Action 使用状态，指纹必须覆盖它。
_STATEFUL_WORKSPACE_CONFLICTS = {"workspace_replacement_requires_failed_unused_workspace"}
_FIXED_VERIFICATION_ISSUES = {
    "unknown_criterion", "duplicate_verification_claim", "agent_judgment_rationale_required",
    "acceptance_contract_missing", "required_criterion_missing",
}


def control_error(
    error_type: str, error: str, instruction: str, *, retryable: bool = False,
    state_changed: bool | None = False, **details: Any,
) -> dict[str, Any]:
    return {
        "ok": False, "error_type": error_type, "error": error, "retryable": retryable,
        "instruction": instruction, "state_changed": state_changed, **details,
    }


def exception_receipt(error: Exception) -> dict[str, Any]:
    reason = str(error)[:600]
    if isinstance(error, ValidationError):
        return control_error("invalid_control_arguments", reason, "请按工具 Schema 修正参数。")
    if isinstance(error, ValueError):
        if reason in _SCOPE_DENIALS:
            return control_error(_SCOPE_DENIALS[reason], reason,
                                 "请使用已授权的路径，或请用户调整任务授权范围。本次请求未保存。")
        if reason in _WORKSPACE_CONFLICTS or reason in _STATEFUL_WORKSPACE_CONFLICTS:
            return control_error("workspace_request_rejected", reason,
                                 "请检查现有工作区、隔离模式和申请路径，并按原因调整申请。本次请求未保存。")
        if reason in _ARGUMENT_ERRORS:
            return control_error("invalid_control_arguments", reason, "请按拒绝原因和工具 Schema 修正参数。")
        if reason in {
            "desktop_workspace_requires_selected_device", "execution_resource_missing", "desktop_watch_node_changed",
            "desktop_watch_stat_failed", "node_watch_unknown_node", "desktop_node_or_capability_unavailable",
        }:
            return control_error("control_resource_unavailable", reason,
                                 "请检查执行设备或资源，可在资源恢复后重试。", retryable=True)
        if reason in {"skill_not_found", "loaded_skill_limit"}:
            return control_error("skill_unavailable", reason, "请查找可用 Skill，或卸载不再需要的 Skill 后重新评估。")
        if reason.partition(":")[0] in {
            "handoff_message_unavailable", "handoff_task_file_unavailable", "subagent_unavailable",
            "subagent_context_message_unavailable", "subagent_context_file_unavailable",
            "event_watch_target_unavailable", "event_watch_target_already_terminal", "watch_source_unavailable",
        }:
            return control_error("control_reference_unavailable", reason, "请检查引用，选择当前可见且适用的对象。")
    if isinstance(error, (TimeoutError, ConnectionError, subprocess.TimeoutExpired)):
        return control_error("control_temporarily_unavailable", reason, "请检查当前状态，资源恢复后再重试。",
                             retryable=True, retry_after=30, state_changed=None)
    return control_error("control_failed", reason, "请检查当前状态和错误原因，再选择是否修正参数或改用其他路径。",
                         state_changed=None)


def _local_path(value: str) -> tuple[bool, str]:
    path = Path(value).expanduser()
    return path.is_absolute(), os.path.normcase(str(path.resolve()))


def control_replay_inputs(db: Session, task: AgentTask, proposal: ControlDecision) -> tuple[str, str] | None:
    """Fingerprint only controls whose deterministic rejections we can safely re-evaluate."""
    brief = task.task_brief or {}
    requests = workspace_requests(task)
    scope = TaskScope.from_brief(brief)
    node = task.target_node_id
    try:
        if proposal.decision == "request_workspace" and proposal.workspace_request is not None:
            from aiive.config import settings

            request = proposal.workspace_request.model_dump(mode="json")
            remote = any(item["resource"] == "desktop_directory" for item in [*requests, request])
            device = WorkspaceManager(db).request_device(task.thread_id, node, remote=remote) if remote or node else None
            local = [item for item in [*requests, request] if item["resource"] != "desktop_directory"]
            protection = [
                protected_repository(Path(item["root"]).expanduser().resolve())
                for item in local if item["isolation"] == "git_worktree" or item["access"] == "read_write"
            ]
            root = request["root"] if request["resource"] == "desktop_directory" else _local_path(request["root"])
            arguments = [{**request, "root": root}, proposal.replace_workspace_id]
            environment: list[Any] = [
                scope.as_envelope(), scope.resolve_roots, node, requests, backend_workspaces(task),
                [_local_path(path) for path in (*scope.allowed_roots, *(r["root"] for r in local))],
                configured_local_roots() if scope.resolve_roots else [],
                [device.id, device.platform, settings.aiive_task_desktop_roots.get(device.id, [])] if device else None,
                protection, source_root(), slots_root(), data_path("task-worktrees").resolve(),
            ]
            if proposal.replace_workspace_id:
                environment.append([
                    [row.workspace_id, row.status, bool(row.started_at)]
                    for row in db.query(
                        AgentAction.workspace_id, AgentAction.status, AgentAction.started_at,
                    ).filter(
                        AgentAction.task_id == task.id,
                        AgentAction.workspace_id == proposal.replace_workspace_id,
                    ).order_by(AgentAction.sequence)
                ])
        elif proposal.decision == "watch" and proposal.watch.get("watch_type") == "file":
            arguments = proposal.watch
            backend = effective_scope(task)
            desktop = effective_scope(task, desktop=True)
            environment = [node, desktop.as_envelope(), backend.as_envelope(),
                           [_local_path(root) for root in backend.allowed_roots],
                           _local_path(str(proposal.watch["config"]["path"]))]
        elif proposal.decision == "describe_capability":
            from aiive.control.capability_broker import CapabilityBroker

            capability = proposal.capability_id.strip()
            registration = CapabilityBroker(db).available_registry(task).get(capability)
            if registration is None:
                return None
            arguments = capability
            environment = [scope.as_envelope(), node, registration.safety.descriptor_hash]
        elif proposal.decision == "finish":
            arguments = [proposal.report_status, [claim.model_dump(mode="json") for claim in proposal.verification_claims]]
            environment = [scope.as_envelope(), brief.get("verification_contract"), brief.get("acceptance_criteria")]
        else:
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    return sha256_json([proposal.decision, arguments]), sha256_json(environment)


def previous_control_rejection(task: AgentTask, inputs: tuple[str, str] | None) -> dict[str, Any] | None:
    if inputs is None:
        return None
    operation, environment = inputs
    records = (task.task_state or {}).get("control_failure_receipts", [])
    record = next((row for row in records if row["operation"] == operation), None)
    if not record or record["fingerprint"] != sha256_json([environment, record["receipt"]["error_type"]]):
        return None
    receipt = record["receipt"]
    return {**receipt, "repeated": True, "instruction": receipt["instruction"] +
            "相同条件下的拒绝已记录，本次未再次执行。请改用独立路径，或结束当前执行。"}


def remember_control_rejection(
    task: AgentTask, inputs: tuple[str, str] | None, receipt: dict[str, Any],
) -> bool:
    replayable = (_SCOPE_DENIALS.keys() | _WORKSPACE_CONFLICTS | _STATEFUL_WORKSPACE_CONFLICTS
                  | _ARGUMENT_ERRORS | {"capability_not_in_task_scope"})
    issues = receipt.get("issues", []) if receipt["error_type"] == "verification_rejected" else []
    # Evidence and delivery checks can change independently of the finish call.
    fixed_verification = bool(issues) and all(issue.partition(":")[0] in _FIXED_VERIFICATION_ISSUES for issue in issues)
    if inputs is None or not (receipt["error"] in replayable or fixed_verification):
        return False
    operation, environment = inputs
    state = dict(task.task_state or {})
    records = [row for row in state.get("control_failure_receipts", []) if row["operation"] != operation]
    records.append({"operation": operation, "fingerprint": sha256_json([environment, receipt["error_type"]]),
                    "receipt": receipt})
    task.task_state = {**state, "control_failure_receipts": records[-_MAX_RECEIPTS:]}
    return True


def observe_control_result(task: AgentTask, name: str, receipt: dict[str, Any]) -> bool:
    """Identify changed resources and novel observations for a mixed batch's replay decision."""
    if not receipt["ok"]:
        return False
    if receipt.get("state_changed"):
        return True
    observations = {
        "task_search_capabilities": "matched_tools" if receipt.get("any_in_scope") else "",
        "task_describe_capability": "descriptor_hash",
        "task_search_skills": "results",
        "task_load_skill": "skill",
        "task_read_handoff_message": "content",
        "task_find_sources": "items",
        "task_list_subagents": "subagents",
        "task_read_history": "events",
    }
    if name == "task_get_subagent":
        value = {key: value for key, value in receipt.items() if key != "instruction"}
    else:
        value = receipt.get(observations.get(name, ""))
    if not value:
        return False
    signature = sha256_json([name, value])
    state = dict(task.task_state or {})
    seen = state.get("control_observations", [])
    if signature in seen:
        return False
    task.task_state = {**state, "control_observations": [*seen, signature][-_MAX_RECEIPTS:]}
    return True


def action_observation(db: Session, action: AgentAction) -> dict[str, Any] | None:
    """Read the completed observation without per-execution transport metadata."""
    import json

    from aiive.task_runtime.evidence import EvidenceStore
    from aiive.task_runtime.read_repository import TaskReadRepository

    reference = next((ref for ref in reversed(action.evidence_refs or []) if ref.get("kind") == "tool_result"), None)
    if reference is None:
        return None
    evidence = TaskReadRepository(db).get_evidence(action.task_id, reference["evidence_id"])
    if evidence is None:
        return None
    try:
        data, more = EvidenceStore.read(db, evidence, 0, 1_048_576)
        receipt = json.loads(data) if not more else None
    except (OSError, ValueError, RuntimeError):
        return None
    if not isinstance(receipt, dict):
        return None
    return {key: value for key, value in receipt.items() if key != "execution_id"}
