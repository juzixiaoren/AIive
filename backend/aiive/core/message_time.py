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


# Only strip the assistant's own projection at the start of a response.
_STAMP = re.compile(
    r"^\[time=(?:unknown|\d{4}-\d{2}-\d{2}T[\d:.]+(?:Z|[+-]\d\d:\d\d)) "
    + r"zone=[\w./+-]+ source=assistant(?: basis=turn)?\]$"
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
        head, newline, body = text.partition("\n")
        if (not newline and not final and len(text) <= 192
                and ("[time=".startswith(text) or text.startswith("[time="))):
            self.pending = text
            return ""
        self.done = True
        self.pending = ""
        return body if _STAMP.fullmatch(head.rstrip("\r")) else text
