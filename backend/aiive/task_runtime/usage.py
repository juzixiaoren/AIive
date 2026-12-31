"""Task 用量统计：只累计事实，不做任何上限判定或暂停。"""
from __future__ import annotations

from aiive.db.models import AgentRun, AgentTask


def change_model_calls(task: AgentTask, delta: int) -> None:
    totals = dict(task.usage or {})
    totals["model_calls"] = int(totals.get("model_calls", 0)) + delta
    task.usage = totals


def record_control_call(task: AgentTask) -> None:
    totals = dict(task.usage or {})
    totals["control_calls"] = int(totals.get("control_calls", 0)) + 1
    task.usage = totals


def record_control_rejection(task: AgentTask) -> None:
    totals = dict(task.usage or {})
    totals["control_rejections"] = int(totals.get("control_rejections", 0)) + 1
    task.usage = totals


def merge_tokens(previous: dict[str, int], usage: dict[str, int]) -> dict[str, int]:
    """逐次累加用量，输入峰值取单次请求的最大值。"""
    totals = dict(previous)
    for key, value in usage.items():
        if key != "peak_input_tokens":
            totals[key] = totals.get(key, 0) + value
    if "prompt_tokens" in usage or "peak_input_tokens" in usage:
        totals["peak_input_tokens"] = max(
            totals.get("peak_input_tokens", 0), usage.get("peak_input_tokens", usage.get("prompt_tokens", 0)),
        )
    return totals


def record_tokens(task: AgentTask, usage: dict[str, int], *, run: AgentRun | None = None) -> None:
    task.usage = merge_tokens(task.usage or {}, usage)
    if run is not None:
        run.token_usage = merge_tokens(run.token_usage, usage)
