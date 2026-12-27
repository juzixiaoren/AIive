"""Timestamp formatting for model projections of UTC records."""
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo


def as_utc(value: datetime) -> datetime:
    # SQLite returns naive values from DateTime(timezone=True).
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def timestamp(value: datetime | None, zone: str = "UTC") -> str:
    return as_utc(value).astimezone(ZoneInfo(zone)).isoformat() if value is not None else "unknown"


def message_stamp(value: datetime | None, source: str, zone: str, *, from_turn: bool = False) -> str:
    basis = " basis=turn" if from_turn else ""
    return f"[time={timestamp(value, zone)} zone={zone} source={source}{basis}]"


def with_message_stamp(content: str, stamp: str) -> str:
    return f"{stamp}\n{content}" if content else stamp


def tool_timing(result_stamp: str, call_stamp: str | None) -> str:
    """Keep the observation payload after a single header line."""
    return f"{result_stamp} {call_stamp}" if call_stamp else result_stamp


_TIME = r"\[time=(?:unknown|\d{4}-\d{2}-\d{2}T[\d:.]+(?:Z|[+-]\d\d:\d\d)) zone=[\w./+-]+ source="
_END = r"(?: basis=turn)?\]"
_CALL = _TIME + "tool_call" + _END
_STAMP = re.compile(
    _TIME + "assistant" + _END
    + r"|call_[\w-]+ " + _CALL  # Legacy assistant tool-call header.
    + "|" + _TIME + "tool_result" + _END + "(?: " + _CALL + ")?"
)


class AssistantPrefix:
    """Withhold at most one possible metadata line, even across streamed tokens."""

    def __init__(self) -> None:
        self.pending: str = ""
        self.done: bool = False

    def feed(self, text: str, *, final: bool = False) -> str:
        if self.done:
            return text
        text = self.pending + text
        self.pending = ""
        while True:
            head, newline, body = text.partition("\n")
            if not newline and not final and len(head) <= 192 and any(
                prefix.startswith(head) or head.startswith(prefix) for prefix in ("[time=", "call_")
            ):
                self.pending = head
                return ""
            if not _STAMP.fullmatch(head.rstrip("\r")):
                self.done = True
                return text
            text = body
