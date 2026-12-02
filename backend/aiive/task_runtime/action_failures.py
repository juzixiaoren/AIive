"""Remember failed operations and suppress exact replays within the same resource state."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from aiive.control.scope import PATH_ARGUMENTS
from aiive.db.models import AgentAction, AgentTask
from aiive.task_runtime.repository import sha256_json
from aiive.task_runtime.workspace import inventory, local_workspace, read_metadata, snapshot_hash, workspace_stamp


def operation_key(
    capability: str, args: dict[str, Any], descriptor: str, preconditions: dict[str, Any], node: str | None,
) -> str:
    return sha256_json([capability, args, descriptor, preconditions, node])


def _environment(
    task: AgentTask, key: str, capability: str, args: dict[str, Any], node: str | None, block_reason: str | None,
) -> str:
    workspace = local_workspace(task)
    signature: list[Any] = [key, (task.task_brief or {}).get("scope"), workspace, block_reason]
    if block_reason or node:
        return sha256_json(signature)
    root = workspace.get("path")
    if root and capability in {"run_shell", "run_selfdev_repair", "write_file", "edit_file", "apply_patch"}:
        path = Path(root)
        try:
            if capability == "run_selfdev_repair":
                signature.append(snapshot_hash(inventory(path, git=read_metadata(path)["git"])))
            else:
                signature.append(workspace_stamp(path))
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            signature.append("workspace_unavailable")
    for name in sorted(PATH_ARGUMENTS & args.keys()):
        value = args[name]
        if isinstance(value, str) and value:
            path = Path(value)
            try:
                stat = path.stat()
                signature.append([name, str(path.resolve()), stat.st_size, stat.st_mtime_ns, stat.st_ino])
            except OSError:
                signature.append([name, value, "unavailable"])
    return sha256_json(signature)


def previous_failure(
    task: AgentTask, key: str, args: dict[str, Any], block_reason: str | None,
) -> dict[str, Any] | None:
    for row in reversed((task.task_state or {}).get("action_failures") or []):
        if row.get("operation_key") == key and row["fingerprint"] == _environment(
            task, key, row["capability"], args, row.get("node_id"), block_reason,
        ):
            return row
    return None


def record_failure(
    task: AgentTask, action: AgentAction, outcome: str, reason: str, args: dict[str, Any],
    block_reason: str | None, result: dict[str, Any] | None,
) -> None:
    error_type = (result or {}).get("error_type")
    if error_type in {"resource_busy", "desktop_node_offline"} or (
        error_type == "timeout" and not (result or {}).get("side_effect_started")
    ):
        return
    state = dict(task.task_state or {})
    key = operation_key(action.capability_id, action.arguments, action.descriptor_hash,
                        action.preconditions or {}, action.target_node_id)
    fingerprint = _environment(task, key, action.capability_id, args, action.target_node_id, block_reason)
    history = list(state.get("action_failures") or [])
    state["action_failures"] = [
        *(row for row in history if row.get("fingerprint") != fingerprint),
        {"operation_key": key, "fingerprint": fingerprint, "capability": action.capability_id,
         "outcome": outcome, "reason": reason[:600], "action_id": action.id, "node_id": action.target_node_id,
         "error_type": error_type},
    ]
    task.task_state = state
