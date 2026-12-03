"""Replay policy for known failures. Uncertain calls must be reconciled first."""
from __future__ import annotations

import json
import ntpath
import posixpath
import re
import subprocess
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from aiive.control.tool_trust import ToolTrustPolicy
from aiive.db.models import AgentAction, AgentTask, DesktopNode, TaskEvidence
from aiive.desktop.protocol import classify_pending_error
from aiive.task_runtime.evidence import EvidenceStore
from aiive.task_runtime.read_repository import TaskReadRepository
from aiive.task_runtime.repository import sha256_json, utcnow
from aiive.task_runtime.workspace import inventory, local_workspace, read_metadata, snapshot_hash, workspace_stamp
from aiive.tools.base import outcome_is_unknown
from aiive.tools.shell_policy import shell_path_violations

_TRANSIENT_TYPES = frozenset({
    "resource_busy", "desktop_node_offline", "timeout", "timed_out", "connection_error",
    "network_error", "network_timeout", "read_receipt_unavailable", "rate_limited", "service_unavailable",
    "temporarily_unavailable", "main_loop_unavailable", "etimedout", "econnreset",
    "econnrefused", "econnaborted", "ehostunreach", "enetunreach", "eai_again",
    "connection_timeout", "connection_reset", "connection_refused",
})
_DETERMINISTIC_PATH_TYPES = frozenset({
    "enoent", "enotdir", "eacces", "eperm", "einval", "err_invalid_arg_type", "file_not_found",
    "path_not_found", "permission_denied", "access_denied", "invalid_arguments", "invalid_tool_arguments",
})
_GENERIC_ERROR_TYPES = {"", "execution_failed", "desktop_action_failed", "desktop_operation_failed", "http_error"}
_TRANSIENT_MARKERS = (
    "timeout", "timed out", "connecterror", "connection refused", "connection reset", "connection aborted",
    "temporary failure", "temporarily unavailable", "econnreset", "econnrefused", "etimedout", "rate limit",
    "host_resolution_failed", "yuanbao_search_request_failed", "concurrent_repair_in_progress",
)
_TRANSIENT_EXCEPTIONS = frozenset({
    "ConnectionError", "ConnectionRefusedError", "ConnectionResetError", "BrokenPipeError",
    "ConnectError", "NetworkError", "ReadError", "WriteError", "RemoteProtocolError",
    "TimeoutError", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout", "gaierror",
})
_RETRY_DELAY = timedelta(seconds=30)


def operation_key(
    capability: str, args: dict[str, Any], descriptor: str, preconditions: dict[str, Any],
    node: str | None, workspace_id: str | None = None,
) -> str:
    return sha256_json([capability, args, descriptor, preconditions, node, workspace_id])


def _remote_path(value: str, platform: str) -> str:
    return ntpath.normcase(ntpath.normpath(value)) if platform == "win32" else posixpath.normpath(value)


def _remote_observations(db: Session, task: AgentTask, node: str, paths: list[str]) -> list[Any]:
    desktop = db.get(DesktopNode, node, populate_existing=True)
    if desktop is None:
        return ["missing_node"]
    lease = desktop.lease_expires_at
    if lease is not None and lease.tzinfo is None:
        lease = lease.replace(tzinfo=timezone.utc)
    online = desktop.status == "online" and bool(lease and lease > utcnow())
    normalized_paths = {_remote_path(raw, desktop.platform) for raw in paths}
    signature: list[Any] = [desktop.platform, desktop.arch, desktop.app_version, online, desktop.capabilities]
    if not normalized_paths:
        return signature
    reader = TaskReadRepository(db)
    rows = db.execute(select(AgentAction, TaskEvidence).join(
        TaskEvidence, TaskEvidence.action_id == AgentAction.id,
    ).where(
        AgentAction.task_id == task.id, AgentAction.target_node_id == node, AgentAction.status == "succeeded",
        AgentAction.capability_id == "desktop_fs_stat",
        TaskEvidence.task_id == task.id, TaskEvidence.kind.in_(["tool_result", "desktop_reconciliation"]),
    ).order_by(AgentAction.sequence.desc()).limit(200))
    observations = {}
    for action, evidence in rows:
        path = _remote_path(str(action.arguments.get("path") or ""), desktop.platform)
        if path not in normalized_paths or not reader.visible_child("agent_action", action) or not reader.get_evidence(task.id, evidence.id):
            continue
        try:
            data, more = EvidenceStore.read(db, evidence, 0, 16384)
            receipt = json.loads(data) if not more else {}
            result = receipt.get("result") if receipt.get("ok") is True else None
        except (OSError, ValueError, RuntimeError):
            continue
        if isinstance(result, dict):
            observations[path] = {key: result[key] for key in (
                "path", "exists", "real_path", "size", "type", "mode", "modified_at", "created_at", "mtime_ns", "file_id",
            ) if key in result}
            normalized_paths.remove(path)
            if not normalized_paths:
                break
    return [*signature, observations]


def _file_state(raw: str) -> list[Any]:
    path = Path(raw)
    try:
        stat = path.stat()
        return [str(path.resolve()), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_mode]
    except (OSError, ValueError):
        # Failed creation and later permission changes can be visible on the parent.
        try:
            parent = path.parent.stat()
            return [raw, "unavailable", parent.st_mtime_ns, parent.st_ctime_ns, parent.st_mode]
        except (OSError, ValueError):
            return [raw, "unavailable"]


def _environment(
    db: Session, task: AgentTask, key: str, capability: str, args: dict[str, Any], node: str | None,
    workspace_id: str | None, block_reason: str | None, trust: ToolTrustPolicy | None,
    path_parameters: tuple[str, ...],
) -> str:
    workspace = local_workspace(task, workspace_id)
    signature: list[Any] = [key, (task.task_brief or {}).get("scope"), workspace, block_reason]
    if block_reason and trust is not None:
        signature.append([trust.mode, sorted(sha256_json(item.model_dump()) for item in trust.approval_exempt_capabilities)])
    if block_reason:
        return sha256_json(signature)
    paths = [args[name] for name in sorted(path_parameters)
             if isinstance(args.get(name), str) and args[name]]
    if node:
        return sha256_json([*signature, _remote_observations(db, task, node, paths)])
    root = workspace.get("path")
    if root and capability in {"run_shell", "run_selfdev_repair", "apply_patch"}:
        path = Path(root)
        try:
            if capability == "run_selfdev_repair":
                signature.append(snapshot_hash(inventory(path, git=read_metadata(path)["git"])))
            else:
                signature.append(workspace_stamp(path))
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            signature.append("workspace_unavailable")
    paths = [raw for raw in paths if Path(raw).is_absolute()]
    if capability == "run_shell" and (cwd := args.get("cwd") or root):
        shell_path_violations(str(args.get("command") or ""), cwd=cwd, allowed_roots=None, observed_paths=paths)
    signature.extend(_file_state(raw) for raw in dict.fromkeys(paths))
    return sha256_json(signature)


def _action_key(action: AgentAction) -> str:
    return operation_key(action.capability_id, action.arguments, action.descriptor_hash,
                         action.preconditions or {}, action.target_node_id, action.workspace_id)


def clear_failure_on_success(task: AgentTask, action: AgentAction) -> None:
    history = (task.task_state or {}).get("action_failures") or []
    if history:
        key = _action_key(action)
        remaining = [row for row in history if row.get("operation_key") != key]
        if len(remaining) != len(history):
            task.task_state = {**task.task_state, "action_failures": remaining}


def _superseded_by_success(db: Session, task: AgentTask, failed_id: str, key: str) -> bool:
    failed = db.get(AgentAction, failed_id)
    if failed is None or failed.task_id != task.id:
        return True
    successes = db.scalars(select(AgentAction).filter_by(
        task_id=task.id, status="succeeded", capability_id=failed.capability_id, descriptor_hash=failed.descriptor_hash,
        arguments_hash=failed.arguments_hash, target_node_id=failed.target_node_id, workspace_id=failed.workspace_id,
    ).where(AgentAction.sequence >= failed.sequence))
    return any(_action_key(action) == key for action in successes)


def _known_deterministic(code: str) -> bool:
    return code in _DETERMINISTIC_PATH_TYPES or code.startswith(("precondition_", "scope_", "invalid_", "protected_"))


def previous_failure(
    db: Session, task: AgentTask, key: str, args: dict[str, Any], block_reason: str | None,
    *, trust: ToolTrustPolicy | None = None, path_parameters: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    history: list[dict[str, Any]] = (task.task_state or {}).get("action_failures") or []
    for row in reversed(history):
        failed_id = row.get("action_id")
        if row.get("operation_key") != key or not isinstance(failed_id, str):
            continue
        if row.get("classification") == "unknown":
            action = db.get(AgentAction, failed_id)
            if action is not None and action.task_id == task.id and action.status == "unknown":
                return row
            continue
        # Some old failures with a generic error type still carry an errno in the message.
        if row.get("classification") == "transient":
            legacy_type = str(row.get("error_type") or "")
            if legacy_type.casefold() in _GENERIC_ERROR_TYPES:
                legacy_type = classify_pending_error(row.get("reason", ""))
            if _known_deterministic(legacy_type.casefold()):
                updated: dict[str, Any] = {**row, "classification": "deterministic", "error_type": legacy_type,
                                           "retry_at": None, "retry_after": None}
                row = updated
        retry_at = row.get("retry_at")
        if row.get("classification") == "transient" and (
            not isinstance(retry_at, (int, float)) or utcnow().timestamp() >= retry_at
        ):
            continue
        if (row["fingerprint"] == _environment(
            db, task, key, row["capability"], args, row.get("node_id"), row.get("workspace_id"), block_reason, trust, path_parameters,
        ) and not _superseded_by_success(db, task, failed_id, key)):
            return row
    return None


def _failure_classification(
    outcome: str, reason: str, block_reason: str | None, result: dict[str, Any],
) -> str:
    if outcome_is_unknown(result) or outcome == "execution_unknown":
        return "unknown"
    code = str(result.get("error_type") or "").casefold()
    if block_reason == "workspace_shell_session_active" or code in _TRANSIENT_TYPES:
        return "transient"
    if outcome == "execution_failed" and code in _GENERIC_ERROR_TYPES:
        legacy_code = classify_pending_error(reason).casefold()
        if _known_deterministic(legacy_code):
            return "deterministic"
        if legacy_code in _TRANSIENT_TYPES:
            return "transient"
        details = result.get("details")
        exception = details.get("exception_type") if isinstance(details, dict) else None
        status = details.get("status_code") if isinstance(details, dict) else None
        if type(status) is int and (status == 429 or 500 <= status < 600):
            return "transient"
        if (exception in _TRANSIENT_EXCEPTIONS or any(marker in reason.casefold() for marker in _TRANSIENT_MARKERS)
                or re.search(r"(?:http[\s_:]+(?:(?:error|status)[:_ ]+)?)(?:429|5\d\d)\b", reason, re.I)):
            return "transient"
    return "deterministic"


def record_failure(
    db: Session, task: AgentTask, action: AgentAction, outcome: str, reason: str, args: dict[str, Any],
    block_reason: str | None, result: dict[str, Any] | None, *, trust: ToolTrustPolicy | None = None, path_parameters: tuple[str, ...] = (),
) -> None:
    result = result or {}
    classification = _failure_classification(outcome, reason, block_reason, result)
    state = dict(task.task_state or {})
    key = _action_key(action)
    fingerprint = _environment(
        db, task, key, action.capability_id, args, action.target_node_id, action.workspace_id, block_reason, trust, path_parameters,
    )
    history = list(state.get("action_failures") or [])
    retry = utcnow() + _RETRY_DELAY if classification == "transient" else None
    record = {
        "operation_key": key, "fingerprint": fingerprint, "capability": action.capability_id,
        "classification": classification, "outcome": outcome, "reason": reason[:600], "action_id": action.id,
        "node_id": action.target_node_id, "workspace_id": action.workspace_id, "error_type": result.get("error_type"),
        **({"retry_at": retry.timestamp(), "retry_after": retry.isoformat()} if retry else {}),
    }
    state["action_failures"] = [*(row for row in history if row.get("operation_key") != key), record][-256:]
    task.task_state = state
