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
    for key in ("prompt_tokens", "completion_tokens", "estimated_token_calls"):
        if key in usage:
            totals[key] = int(totals.get(key, 0)) + usage[key]
    task.usage = totals
