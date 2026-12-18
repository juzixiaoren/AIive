"""Character-based pages bound to the task and exact report text."""
from __future__ import annotations

import hashlib
from typing import TypedDict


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
