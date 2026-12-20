"""Task 用量统计：只累计事实，不做任何上限判定或暂停。"""
from __future__ import annotations

from aiive.db.models import AgentTask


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


def record_tokens(task: AgentTask, usage: dict[str, int]) -> None:
    totals = dict(task.usage or {})
    if "prompt_tokens" in usage:
        totals["peak_input_tokens"] = max(int(totals.get("peak_input_tokens", 0)), usage["prompt_tokens"])
    for key in ("prompt_tokens", "completion_tokens", "estimated_token_calls", "model_latency_ms",
                "cache_read_tokens", "cache_write_tokens"):
        if key in usage:
            totals[key] = int(totals.get(key, 0)) + usage[key]
    task.usage = totals
