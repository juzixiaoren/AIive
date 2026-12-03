"""工具流事件关联与执行回执契约；不依赖图编排、数据库或模型客户端。"""
from __future__ import annotations

import json as _json
import re
from dataclasses import dataclass, field
from typing import Any

from aiive.core.redaction import redact_credentials


@dataclass
class StreamToolCallMatcher:
    """将 LangGraph 流式工具事件关联到模型生成的真实工具调用标识。"""

    pending: list[dict[str, Any]] = field(default_factory=list)
    run_ids: dict[str, str] = field(default_factory=dict)

    def register_batch(self, tool_calls: list[Any]) -> None:
        """登记一个 tools 节点即将执行的模型工具调用批次。"""
        self.pending.extend(
            {
                "tool_call_id": str(call.get("id", "") or ""),
                "name": str(call.get("name", "") or ""),
                "params": call.get("args", {}) if isinstance(call.get("args"), dict) else {},
            }
            for call in tool_calls
            if isinstance(call, dict)
        )

    def start(
        self,
        run_id: str,
        name: str,
        params: dict[str, Any],
        event_tool_call_id: str = "",
    ) -> str:
        """优先按事件调用标识匹配，缺失时按名称、参数和登记顺序回退。"""
        if event_tool_call_id:
            for index, call in enumerate(self.pending):
                if call["tool_call_id"] == event_tool_call_id:
                    self.pending.pop(index)
                    self.run_ids[run_id] = event_tool_call_id
                    return event_tool_call_id
        for index, call in enumerate(self.pending):
            if call["name"] == name and call["params"] == params:
                matched = self.pending.pop(index)
                self.run_ids[run_id] = matched["tool_call_id"]
                return matched["tool_call_id"]
        return ""

    def finish(self, run_id: str, fallback_id: str = "") -> str:
        """返回工具结束事件对应的真实工具调用标识。"""
        return self.run_ids.pop(run_id, "") or fallback_id


# ---------------------------------------------------------------------------
# 模块级工具函数
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ToolExecutionReceipt:
    """工具返回内容解析后的统一执行回执。"""

    content: str
    ok: bool
    status: str
    execution_status: str = ""
    operation_id: str = ""
    error_type: str = ""
    side_effect_started: bool | None = None


def parse_tool_execution_receipt(content: str) -> ToolExecutionReceipt:
    """将 ToolMessage 内容解析为唯一的工具执行状态契约。"""
    is_error = content.startswith("Error:") if content else False
    execution_status = ""
    operation_id = ""
    error_type = ""
    unknown = False
    side_effect_started = None
    if not is_error and content.startswith("{"):
        try:
            parsed = _json.loads(content)
            if isinstance(parsed, dict):
                execution_status = str(parsed.get("execution_status", "") or "")
                operation_id = str(parsed.get("operation_id", "") or "")
                error_type = str(parsed.get("error_type", "") or "")
                unknown = parsed.get("outcome_known") is False
                started = parsed.get("side_effect_started")
                if isinstance(started, bool):
                    side_effect_started = started
                if not parsed.get("ok", True):
                    is_error = True
        except (ValueError, TypeError):
            pass
    status = (
        "execution_unknown"
        if unknown or error_type == "execution_unknown" or execution_status in ("queued", "running", "execution_unknown")
        else ("failed" if is_error else "completed")
    )
    return ToolExecutionReceipt(
        content=content,
        ok=status == "completed",
        status=status,
        execution_status=execution_status,
        operation_id=operation_id,
        error_type=error_type,
        side_effect_started=side_effect_started,
    )


def _receipt_json(content: str) -> dict[str, Any]:
    if content.startswith("{"):
        try:
            value = _json.loads(content)
        except ValueError:
            return {}
        if isinstance(value, dict):
            return value
    return {}


_PRIVATE_FRAGMENT = re.compile(
    r"""
    [a-z][a-z0-9+.-]{1,20}://[^\s"'<>]+
    | (?:[a-z]:[\\/]|(?<!\w)/)[^\s"',;<>]+
    | [\w.+-]+@[\w.-]+\.[a-z]{2,}
    | (?:sk|gh[pousr]|xox[baprs])[-_][\w-]+
    | [a-z0-9_+/=-]{28,}
    """,
    re.IGNORECASE | re.VERBOSE,
)


def summarize_tool_receipt(receipt: ToolExecutionReceipt) -> dict[str, Any]:
    """Bound the reusable portion of a receipt before output normalization."""
    payload = _receipt_json(receipt.content)
    view: dict[str, Any] = {}
    if receipt.side_effect_started is not None:
        view["side_effect_started"] = receipt.side_effect_started
    if receipt.execution_status in {"cancelled", "blocked", "denied", "validation_failed"}:
        return {"status": "not_executed", **view}
    if receipt.status in {"failed", "execution_unknown"}:
        code = receipt.error_type
        if re.fullmatch(r"[a-z][a-z0-9_]{0,47}", code):
            view["error_type"] = code
        else:
            view["error_type"] = "execution_unknown" if receipt.status == "execution_unknown" else "execution_failed"
        reason = payload.get("error") or payload.get("first_error")
        if not isinstance(reason, str) and receipt.content.startswith("Error:"):
            reason = receipt.content.removeprefix("Error:").strip()
        if isinstance(reason, str):
            text = next(iter(reason.splitlines()), "")[:2000]
            # Free-form output can contain logs or request bodies. Keep a short reason line only.
            masked = _PRIVATE_FRAGMENT.sub("[redacted]", redact_credentials(text) or "")
            view["error"] = " ".join(masked.split())[:180]
        return view
    # Describe the receipt shape or an explicit count. The underlying output remains in the Event/Artifact.
    view["summary"] = "Tool returned a successful receipt"
    counts = {field: payload[field] for field in ("result_count", "item_count", "row_count", "exit_code")
              if type(payload.get(field)) is int and abs(payload[field]) <= 1_000_000}
    if counts:
        view["summary"] += " (" + ", ".join(f"{key}={count}" for key, count in counts.items()) + ")"
    return view
