from __future__ import annotations

from aiive.tools.page_limits import SHELL_PAGE_CHARS

import codecs
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from threading import Thread
from uuid import UUID, uuid4

from aiive.runtime.tool_output_store import tool_output_root
from aiive.storage.data_paths import data_path, data_root
from aiive.tools.local_shell import run_bash, shell_env

# Files let a different Outbox worker poll or cancel the owning process session.
RETENTION_SECONDS = 7 * 86400
DEFAULT_WAIT_SECONDS = 15
MAX_WAIT_SECONDS = 55
_POLL_INTERVAL = 0.15
_LIVE_STATES = {"starting", "running"}


def _directory(task_id: str, session_id: str) -> Path:
    return data_path("shell-sessions", str(UUID(task_id)), str(UUID(session_id)))


def _save(path: Path, data: dict[str, Any]) -> None:
    temp = path.with_name(f".{uuid4().hex}.json")
    try:
        temp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _owner_alive(pid: int) -> bool:
    from aiive.supervisor.control import pid_alive

    return pid_alive(pid)


def start_session(
    task_id: str, command: str, cwd: str, timeout: float, env: dict[str, Any],
) -> dict[str, Any]:
    session_id = str(uuid4())
    directory = _directory(task_id, session_id)
    directory.mkdir(parents=True)
    state_path = directory / "state.json"
    _save(state_path, {"status": "starting", "pid": os.getpid()})
    backend = str(Path(__file__).resolve().parents[2])
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", "aiive.tools.shell_sessions", task_id, session_id],
            cwd=backend, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**shell_env(), "AIIVE_DATA_DIR": str(data_root()), "PYTHONPATH": backend},
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except OSError as exc:
        _save(state_path, {"status": "finished", "result": {"ok": False, "error": str(exc), "exit_code": None}})
        return {"ok": False, "error": "shell_session_start_failed", "session_id": session_id}
    try:
        _save(state_path, {"status": "starting", "pid": process.pid})
        stdin = process.stdin
        assert stdin is not None  # Popen was configured with stdin=PIPE.
        stdin.write(json.dumps({"command": command, "cwd": cwd, "timeout": timeout, "env": env}).encode())
        stdin.close()
    except OSError:
        process.terminate()
        process.wait()
        _save(state_path, {"status": "finished", "result": {
            "ok": False, "error": "shell_session_start_failed", "exit_code": None,
        }})
        return {"ok": False, "error": "shell_session_start_failed", "session_id": session_id}
    Thread(target=process.wait, name=f"shell-session-reaper-{session_id}", daemon=True).start()
    return {"session_id": session_id, "status": "starting", "cwd": cwd}


def _run_session(task_id: str, session_id: str) -> None:
    directory = _directory(task_id, session_id)
    state_path = directory / "state.json"
    try:
        spec = json.load(sys.stdin)
        _save(state_path, {"status": "starting", "pid": os.getpid()})
        result = run_bash(
            spec["command"], cwd=spec["cwd"], timeout_seconds=spec["timeout"],
            env=spec["env"], keep_logs=True, background=True,
            cancel_check=lambda: (directory / "cancel").exists(),
            on_start=lambda paths: _save(
                state_path, {"status": "running", "pid": os.getpid(), "streams": paths},
            ),
        )
    except Exception as exc:
        result = {"ok": False, "error": str(exc), "exit_code": None}
    streams = _read(state_path).get("streams", {})
    _save(state_path, {"status": "finished", "result": result, "streams": streams})


def _read_stream(
    path: str, offset: int, limit: int, *, live: bool, byte_offset: int | None,
) -> tuple[str, int, bool]:
    """Seek new cursors directly. Convert a legacy character offset once, on its next poll."""
    decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")("surrogateescape"), False)
    pages: list[str] = []
    position = byte_offset or 0
    skip = offset if byte_offset is None else 0
    remaining = limit
    try:
        with open(path, "rb") as handle:
            handle.seek(position)
            while True:
                raw = handle.read(io.DEFAULT_BUFFER_SIZE)
                # Hold incomplete UTF-8 and a possible CRLF while a writer is still appending.
                text = decoder.decode(raw, final=not raw and not live)
                normalized = text.replace("\r\n", "\n").replace("\r", "\n")
                start = min(skip, len(normalized))
                skip -= start
                end = start + remaining
                page = normalized[start:end]
                pages.append(page)
                remaining -= len(page)
                more = len(normalized) > end
                if more:
                    # Map the normalized page boundary back to its original byte position.
                    if "\r\n" in text:
                        end = next(m.start() for i, m in enumerate(re.finditer(r"\r\n|.", text, re.S)) if i == end)
                    text = text[:end]
                position += len(text.encode("utf-8", "surrogateescape"))
                if more or not raw:
                    break
    except FileNotFoundError:
        # A running session may have just renamed the stream to its final path.
        return "", byte_offset or 0, False
    content = "".join(pages).encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return content, position, more


def read_session(
    task_id: str, session_id: str, stdout_offset: int = 0, stderr_offset: int = 0,
    limit: int = SHELL_PAGE_CHARS, cancel: bool = False, *, wait_seconds: int = 0,
    stdout_byte_offset: int | None = None, stderr_byte_offset: int | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    directory = _directory(task_id, session_id)
    deadline = time.monotonic() + min(max(wait_seconds, 0), MAX_WAIT_SECONDS)
    cancel_file = directory / "cancel"
    cancelling = cancel_file.exists()
    observed: dict[str, tuple[tuple[str, int], int]] = {}
    while True:
        if cancel_check is not None and cancel_check():
            if directory.is_dir():
                cancel_file.touch()
            from aiive.tools.base import ToolCancelled

            raise ToolCancelled()
        try:
            state = _read(directory / "state.json")
        except FileNotFoundError:
            return {"ok": False, "error": "shell_session_not_found"}
        status = state["status"]
        if status in _LIVE_STATES and not _owner_alive(state["pid"]):
            status = "interrupted"
        live = status in _LIVE_STATES
        if cancel and live:
            cancel_file.touch()
        result = state.get("result") or {}
        response: dict[str, Any] = {"session_id": session_id, "status": status, "cancel_requested": cancel_file.exists()}
        for stream, offset, byte_offset in (
            ("stdout", stdout_offset, stdout_byte_offset), ("stderr", stderr_offset, stderr_byte_offset),
        ):
            path = result.get(f"{stream}_log") or (state.get("streams") or {}).get(stream)
            page, position, more = "", byte_offset or 0, False
            if path:
                try:
                    stamp = (path, Path(path).stat().st_size)
                except FileNotFoundError:
                    stamp = (path, -1)
                previous = observed.get(stream)
                if live and previous and previous[0] == stamp:
                    position = previous[1]
                else:
                    page, position, more = _read_stream(path, offset, limit, live=live, byte_offset=byte_offset)
                    observed[stream] = stamp, position
            response[stream] = page
            response[f"{stream}_truncated"] = more
            response[f"{stream}_next_byte_offset"] = position
            if byte_offset is None:
                response[f"{stream}_next_offset"] = offset + len(page)
            start = byte_offset if byte_offset is not None else offset
            if result and (more or (start and page) or (result.get("capture_truncated") or {}).get(stream)):
                # Live streams need temporary files. Only persist logs that span pages.
                response[f"{stream}_log"] = result.get(f"{stream}_log")
            if not start and more and (tail := (result.get("diagnostics") or {}).get(stream)):
                response.setdefault("diagnostics", {})[stream] = tail
        if result:
            response.update(command_ok=result.get("ok"), exit_code=result.get("exit_code"),
                            duration_ms=result.get("duration_ms"),
                            timed_out=result.get("timed_out", False), cancelled=result.get("cancelled", False),
                            error=result.get("error"), capture_truncated=result.get("capture_truncated"))
        if not live or response["stdout"] or response["stderr"] or cancel or (
            response["cancel_requested"] and not cancelling
        ):
            return response
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            response["wait_timed_out"] = wait_seconds > 0
            return response
        time.sleep(min(_POLL_INTERVAL, remaining))


def task_has_live_sessions(task_id: str) -> bool:
    return _live_sessions(task_id, cancel=False)


def cancel_task_sessions(task_id: str) -> bool:
    return _live_sessions(task_id, cancel=True)


def _live_sessions(task_id: str, *, cancel: bool) -> bool:
    """Request cancellation and report whether any live process still owns a session."""
    live = False
    for state_file in data_path("shell-sessions", str(UUID(task_id))).glob("*/state.json"):
        try:
            state = _read(state_file)
            if state["status"] != "finished" and _owner_alive(state["pid"]):
                if cancel:
                    (state_file.parent / "cancel").touch()
                live = True
        except FileNotFoundError:
            continue
    return live


def prune_sessions() -> None:
    cutoff = time.time() - RETENTION_SECONDS
    for path in data_path("shell-sessions").glob("*/*/state.json"):
        try:
            if path.stat().st_mtime >= cutoff:
                continue
            state = _read(path)
            if state["status"] != "finished" and _owner_alive(state["pid"]):
                continue
            for filename in (state.get("streams") or {}).values():
                stream = Path(filename)
                if stream.parent == tool_output_root():
                    stream.unlink(missing_ok=True)
            shutil.rmtree(path.parent)
            try:
                path.parent.parent.rmdir()
            except OSError:
                pass
        except FileNotFoundError:
            continue


if __name__ == "__main__":
    _run_session(sys.argv[1], sys.argv[2])
