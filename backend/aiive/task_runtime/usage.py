"""Task 用量统计：只累计事实，不做任何上限判定或暂停。"""
from __future__ import annotations

from collections.abc import Mapping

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


def merge_tokens(previous: Mapping[str, int], usage: Mapping[str, int | None]) -> dict[str, int]:
    """逐次累加用量，输入峰值取单次请求的最大值。

    cache_reported_input_tokens 只累计明确上报了 cache_read_tokens（含 0）的调用输入；
    缺失或为 None 视为未上报，旧聚合记录缺少该字段时也不反推，避免把未知当已知。
    """
    totals = dict(previous)
    for key, value in usage.items():
        if key not in ("peak_input_tokens", "cache_reported_input_tokens") and value is not None:
            totals[key] = totals.get(key, 0) + value
    if "prompt_tokens" in usage or "peak_input_tokens" in usage:
        totals["peak_input_tokens"] = max(
            totals.get("peak_input_tokens", 0),
            usage.get("peak_input_tokens", usage.get("prompt_tokens")) or 0,
        )
    if usage.get("cache_reported_input_tokens") is not None:
        # usage 已是聚合结果：沿用其中的覆盖量，不再按 prompt_tokens 重复计入。
        reported = usage["cache_reported_input_tokens"]
    elif usage.get("cache_read_tokens") is not None and usage.get("prompt_tokens") is not None:
        reported = usage["prompt_tokens"]
    else:
        reported = None
    if reported is not None:
        totals["cache_reported_input_tokens"] = totals.get("cache_reported_input_tokens", 0) + reported
    return totals


def record_tokens(task: AgentTask, usage: Mapping[str, int | None], *, run: AgentRun | None = None) -> None:
    task.usage = merge_tokens(task.usage or {}, usage)
    if run is not None:
        run.token_usage = merge_tokens(run.token_usage, usage)
