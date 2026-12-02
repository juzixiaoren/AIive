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

from aiive.control.scope import PATH_ARGUMENTS
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.db.models import AgentAction, AgentTask, DesktopNode, TaskEvidence
from aiive.task_runtime.evidence import EvidenceStore
from aiive.task_runtime.read_repository import TaskReadRepository
from aiive.task_runtime.repository import sha256_json, utcnow
from aiive.task_runtime.workspace import inventory, local_workspace, read_metadata, snapshot_hash, workspace_stamp
from aiive.tools.shell_policy import shell_path_violations

_TRANSIENT_TYPES = frozenset({
    "resource_busy", "desktop_node_offline", "timeout", "timed_out", "connection_error",
    "network_error", "http_error", "read_receipt_unavailable", "rate_limited", "service_unavailable", "temporarily_unavailable",
})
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


def _remote_observations(db: Session, task: AgentTask, node: str, args: dict[str, Any]) -> list[Any]:
    desktop = db.get(DesktopNode, node, populate_existing=True)
    if desktop is None:
        return ["missing_node"]
    lease = desktop.lease_expires_at
    if lease is not None and lease.tzinfo is None:
        lease = lease.replace(tzinfo=timezone.utc)
    online = desktop.status == "online" and bool(lease and lease > utcnow())
    paths = {_remote_path(args[name], desktop.platform) for name in PATH_ARGUMENTS & args.keys()
             if isinstance(args[name], str) and args[name]}
    signature: list[Any] = [desktop.platform, desktop.arch, desktop.app_version, online, desktop.capabilities]
    if not paths:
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
        if path not in paths or not reader.visible_child("agent_action", action) or not reader.get_evidence(task.id, evidence.id):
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
            paths.remove(path)
            if not paths:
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
) -> str:
    workspace = local_workspace(task, workspace_id)
    signature: list[Any] = [key, (task.task_brief or {}).get("scope"), workspace, block_reason]
    if block_reason and trust is not None:
        signature.append([trust.mode, sorted(sha256_json(item.model_dump()) for item in trust.approval_exempt_capabilities)])
    if block_reason:
        return sha256_json(signature)
    if node:
        return sha256_json([*signature, _remote_observations(db, task, node, args)])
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
    paths = [args[name] for name in sorted(PATH_ARGUMENTS & args.keys())
             if isinstance(args[name], str) and args[name] and Path(args[name]).is_absolute()]
    if capability == "run_shell" and (cwd := args.get("cwd") or root):
        shell_path_violations(str(args.get("command") or ""), cwd=cwd, allowed_roots=None, observed_paths=paths)
    signature.extend(_file_state(raw) for raw in dict.fromkeys(paths))
    return sha256_json(signature)


def previous_failure(
    db: Session, task: AgentTask, key: str, args: dict[str, Any], block_reason: str | None,
    *, trust: ToolTrustPolicy | None = None,
) -> dict[str, Any] | None:
    for row in reversed((task.task_state or {}).get("action_failures") or []):
        if row.get("operation_key") != key:
            continue
        if row.get("classification") == "transient" and utcnow().timestamp() >= row.get("retry_at", 0):
            continue
        if row["fingerprint"] == _environment(
            db, task, key, row["capability"], args, row.get("node_id"), row.get("workspace_id"), block_reason, trust,
        ):
            return row
    return None


def record_failure(
    db: Session, task: AgentTask, action: AgentAction, outcome: str, reason: str, args: dict[str, Any],
    block_reason: str | None, result: dict[str, Any] | None, *, trust: ToolTrustPolicy | None = None,
) -> None:
    result = result or {}
    error_type = result.get("error_type")
    details = result.get("details")
    exception = details.get("exception_type") if isinstance(details, dict) else None
    if result.get("outcome_known") is False or outcome == "execution_unknown":
        classification = "unknown"
    elif block_reason == "workspace_shell_session_active" or error_type in _TRANSIENT_TYPES or (
        outcome == "execution_failed" and (
            action.target_node_id or exception in _TRANSIENT_EXCEPTIONS
            or any(marker in reason.casefold() for marker in _TRANSIENT_MARKERS)
            or re.search(r"(?:http[\s_:]+(?:(?:error|status)[:_ ]+)?)(?:429|5\d\d)\b", reason, re.I)
        )
    ):
        classification = "transient"
    else:
        classification = "deterministic"
    state = dict(task.task_state or {})
    key = operation_key(action.capability_id, action.arguments, action.descriptor_hash,
                        action.preconditions or {}, action.target_node_id, action.workspace_id)
    fingerprint = _environment(
        db, task, key, action.capability_id, args, action.target_node_id, action.workspace_id, block_reason, trust,
    )
    history = list(state.get("action_failures") or [])
    retry = utcnow() + _RETRY_DELAY if classification == "transient" else None
    record = {
        "operation_key": key, "fingerprint": fingerprint, "capability": action.capability_id,
        "classification": classification, "outcome": outcome, "reason": reason[:600], "action_id": action.id,
        "node_id": action.target_node_id, "workspace_id": action.workspace_id, "error_type": error_type,
        **({"retry_at": retry.timestamp(), "retry_after": retry.isoformat()} if retry else {}),
    }
    state["action_failures"] = [*(row for row in history if row.get("operation_key") != key), record][-256:]
    task.task_state = state
