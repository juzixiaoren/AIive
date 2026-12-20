"""Opt-in local diagnostics of the final Worker HTTP body, never the HTTP headers."""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx

from aiive.config import settings
from aiive.core.redaction import redact_credentials

logger = logging.getLogger(__name__)
_PRIVATE = re.compile(
    r"(?i)(?:authorization|proxy-authorization|cookies?|set-cookie|password|passphrase|"
    + r"(?:access[_-]?|refresh[_-]?|auth[_-]?|api[_-]?)?token|(?:api|private)[_-]?key|secret|client_secret)"
)
_ASSIGNMENT = re.compile(
    r"""(?i)(\b(?:authorization|cookie|password|[\w-]*(?:token|secret|api[_-]?key))['"]?\s*[:=]\s*['"]?)([^'"\n,;]+)"""
)
_PEM = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", re.DOTALL)
_MASK = "[redacted]"
_FILE = re.compile(r"worker-\d{16,20}-([a-f0-9]{24})-[a-zA-Z0-9_-]+\.json\.gz")


def _clean(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            if key in {"reasoning_content", "reasoning_details", "encrypted_content"}:
                clean[key] = item if item is None or item == "" else _MASK
            elif _PRIVATE.fullmatch(key) and not (isinstance(item, dict) and "type" in item):
                clean[key] = _MASK
            else:
                clean[key] = _clean(item, secrets)
        return clean
    if isinstance(value, list):
        return [_clean(v, secrets) for v in value]
    if not isinstance(value, str):
        return value
    # Tool arguments, results and nested summaries can all be JSON strings.
    if value.lstrip().startswith(("{", "[")):
        try:
            obj = json.loads(value)
        except ValueError:
            pass
        else:
            cleaned = _clean(obj, secrets)
            return value if cleaned == obj else json.dumps(cleaned, ensure_ascii=False)
    for secret in secrets:
        if secret in value:
            value = value.replace(secret, _MASK)
    value = _PEM.sub(_MASK, value)
    value = re.sub(r"(https?://)[^/\s@]+@", r"\1[redacted]@", value)
    value = re.sub(r"(https?://[^\s?#]+)\?[^\s\"']+", r"\1?[redacted]", value)
    return _ASSIGNMENT.sub(lambda m: m[1] + _MASK, redact_credentials(value) or "")


def _tag(task_id: str) -> str:
    return hashlib.sha256(task_id.encode()).hexdigest()[:24]


def _private_root() -> Path:
    root = Path(settings.aiive_worker_context_trace_dir)
    if not root.is_absolute() or root.is_symlink():
        raise ValueError("private absolute trace directory required")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix" and (root.stat().st_mode & 0o077 or root.stat().st_uid != os.geteuid()):
        raise PermissionError("trace directory must be private")
    return root


def discard_task_traces(task_ids: set[str]) -> None:
    if not task_ids or not settings.aiive_worker_context_trace_dir:
        return
    tags = {_tag(task_id) for task_id in task_ids}
    for path in _private_root().glob("worker-*.json.gz"):
        match = _FILE.fullmatch(path.name)
        if match and match[1] in tags:
            path.unlink(missing_ok=True)


def cleanup_expired_traces() -> None:
    if settings.aiive_worker_context_trace_dir:
        _prune(_private_root(), 0)


def _prune(root: Path, incoming: int) -> None:
    total = incoming
    cutoff = time.time() - 86400
    for path in sorted(root.glob("worker-*.json.gz"), reverse=True):
        if not _FILE.fullmatch(path.name) or path.is_symlink() or not path.is_file():
            continue
        stat = path.stat()
        if stat.st_mtime < cutoff or total + stat.st_size > 256 * 1024 * 1024:
            path.unlink(missing_ok=True)
        else:
            total += stat.st_size


class WorkerContextTrace:
    """A private HTTP client per decision avoids crossing concurrent tasks."""

    def __init__(self, task_id: str, run_id: str | None, api_key: str) -> None:
        self.metadata: dict[str, Any] = {"task_id": task_id, "run_id": run_id}
        self.client: httpx.Client | None = None
        self._key: str = api_key

    @contextmanager
    def capture(self) -> Generator[None, None, None]:
        target = settings.aiive_worker_context_trace_task_id
        if not settings.aiive_worker_context_trace_dir or (target and target != self.metadata["task_id"]):
            yield
            return
        # OpenAI SDK defaults differ across versions. Keep the hook and the
        # transport on the same httpx types used by build_chat_model.
        with httpx.Client(follow_redirects=True, event_hooks={"request": [self._write]}) as client:
            self.client = client
            try:
                yield
            finally:
                self.client = None

    def _write(self, request: httpx.Request) -> None:
        try:
            if request.method != "POST":
                return
            body = json.loads(request.content)
            if not isinstance(body, dict) or not ("messages" in body or "input" in body):
                return
            root = _private_root()
            secrets = {v for k, v in os.environ.items() if len(v) >= 8 and
                       k.endswith(("KEY", "SECRET", "TOKEN", "PASSWORD", "DATABASE_URL"))}
            if self._key:
                secrets.add(self._key)
            now = time.time_ns()
            record = {**self.metadata, "timestamp_ns": now, "request": _clean(body, tuple(secrets))}
            data = gzip.compress(json.dumps(record, ensure_ascii=False).encode(), compresslevel=1)
            _prune(root, len(data))
            # Only complete snapshots are visible under the final suffix.
            tag = _tag(self.metadata["task_id"])
            tmp = tempfile.NamedTemporaryFile(dir=root, prefix=f"worker-{now}-{tag}-", delete=False)
            try:
                with tmp:
                    tmp.write(data)
                os.replace(tmp.name, tmp.name + ".json.gz")
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        except Exception as exc:
            # Debugging must not alter model behavior or leak malformed data.
            logger.warning("Worker context trace unavailable (%s)", type(exc).__name__)
