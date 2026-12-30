"""Normalize control errors for the Worker conversation."""
from __future__ import annotations

import subprocess
from typing import Any

from pydantic import ValidationError


_SCOPE_DENIALS = {
    "watch_scope_denied": "watch_scope_denied",
}
_ARGUMENT_ERRORS = {
    "watch_path_requires_absolute_backend_path", "node_watch_requires_node_id",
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
        if reason in {"subagent_question_changed", "subagent_question_pending", "invalid_report_cursor"}:
            return control_error("subagent_state_changed", reason,
                                 "用 task_get_subagent 重新查询子任务，不传 cursor。按最新问题序号答复或读取报告。")
        if reason == "subagent_cannot_wait_for_parent_completion":
            return control_error("invalid_control_arguments", reason,
                                 "父任务需要你的结果。需要父任务补充信息时用 task_ask_user。")
        if reason.startswith("event_watch_target_already_terminal:"):
            return control_error("control_reference_unavailable", reason,
                                 "该任务已结束，无需等待。直接子任务用 task_get_subagent 读取报告。")
        if reason in _SCOPE_DENIALS:
            return control_error(_SCOPE_DENIALS[reason], reason,
                                 "请检查目标资源后重试。本次请求未保存。")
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
