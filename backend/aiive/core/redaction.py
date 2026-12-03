"""Mask common credential formats in derived text."""
import re

_REDACTED = "[已脱敏]"
_SECRET_PATTERNS = (
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|password|secret)\s*[:=]\s*)[^\s,;]+"),
)


def redact_credentials(value: str | None) -> str | None:
    """对诊断文本中的常见凭据进行服务端遮蔽。"""
    if value is None:
        return None
    redacted = value
    for pattern in _SECRET_PATTERNS:
        redacted = pattern.sub(lambda match: f"{match.group(1)}{_REDACTED}", redacted)
    return redacted
