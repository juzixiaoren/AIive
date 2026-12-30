"""Character-based pages bound to the task and exact report text."""
from __future__ import annotations

import hashlib
from typing import Any, TypedDict

from aiive.db.models import AgentTask


REPORT_PAGE_CHARS = 8_000
REPORT_PREVIEW_CHARS = 2_000


class ReportPage(TypedDict):
    content: str
    next_cursor: str | None


def report_page(task_id: str, summary: str, *, limit: int, cursor: str = "") -> ReportPage:
    if not cursor and len(summary) <= limit:
        return {"content": summary, "next_cursor": None}
    version = hashlib.sha256(f"{task_id}:{summary}".encode()).hexdigest()
    start = 0
    if cursor:
        token, _, position = cursor.partition(":")
        if token != version or not position.isascii() or not position.isdecimal():
            raise ValueError("invalid_report_cursor")
        start = int(position)
        if not 0 < start < len(summary):
            raise ValueError("invalid_report_cursor")
    end = start + limit
    return {"content": summary[start:end], "next_cursor": f"{version}:{end}" if end < len(summary) else None}


def report_overview(task: AgentTask) -> dict[str, Any]:
    """The same first page and outstanding work for the work center and main agent."""
    report = task.report or {}
    summary = report.get("summary")
    page = report_page(task.id, summary if isinstance(summary, str) else "执行结果已记录。",
                       limit=REPORT_PREVIEW_CHARS)
    return {
        "summary": page["content"], "next_cursor": page["next_cursor"],
        "risks": report.get("risks", []), "unresolved": report.get("unresolved", []),
        "stop_reason": report.get("stop_reason"),
    }
