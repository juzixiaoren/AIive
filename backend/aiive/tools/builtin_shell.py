"""Local Bash execution and task process sessions."""
from __future__ import annotations

from pathlib import Path
from typing import Any, override

from aiive.context.run_context import RunContext
from aiive.project_paths import worker_shell_defaults
from aiive.tools.base import BaseTool, ToolExecutionContext
from aiive.tools.local_shell import run_bash, shell_timeout
from aiive.tools.page_limits import SHELL_PAGE_CHARS
from aiive.tools.shell_sessions import DEFAULT_WAIT_SECONDS, read_session


class RunShellTool(BaseTool):
    @override
    def _run(
        self, command: str, cwd: str = "", timeout_seconds: int = 0,
        env: dict[str, str | None] | None = None, background: bool = False, strict: bool = True,
        ctx: RunContext | None = None, _execution: ToolExecutionContext | None = None,
    ) -> dict[str, Any]:
        checkout = ctx.development_workspace.get("path", "") if ctx else ""
        default_cwd, pythonpath = worker_shell_defaults(checkout)
        workdir = str((default_cwd / Path(cwd).expanduser()).resolve()) if cwd else str(default_cwd)
        if strict:
            # Apply equally to foreground and persisted background scripts.
            command = "set -eo pipefail\n" + command
        # shell_env applies this overlay once, in the foreground or session process.
        # Preserve None so explicit removal also works after the session bootstrap.
        environment = {"PYTHONPATH": pythonpath, **(ctx.task_env if ctx else {}), **(env or {})}
        if checkout:
            environment["AIIVE_SOURCE_ROOT"] = checkout
            environment.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        if background:
            if not ctx or not ctx.task_id:
                raise ValueError("task_id_required")
            from aiive.tools.shell_sessions import start_session

            return start_session(
                ctx.task_id, command, workdir,
                shell_timeout(timeout_seconds, background=True), environment,
            )
        return run_bash(
            command, cwd=workdir, timeout_seconds=timeout_seconds, env=environment,
            cancel_check=_cancel_check(_execution) if _execution else None,
        )


class ShellSessionTool(BaseTool):
    @override
    def _run(
        self, session_id: str, stdout_offset: int = 0, stderr_offset: int = 0,
        limit: int = SHELL_PAGE_CHARS, cancel: bool = False, wait_seconds: int = DEFAULT_WAIT_SECONDS,
        stdout_byte_offset: int | None = None, stderr_byte_offset: int | None = None,
        ctx: RunContext | None = None, _execution: ToolExecutionContext | None = None,
    ) -> dict[str, Any]:
        if not ctx or not ctx.task_id:
            raise ValueError("task_id_required")
        return read_session(
            ctx.task_id, session_id, stdout_offset, stderr_offset, limit, cancel,
            wait_seconds=wait_seconds, stdout_byte_offset=stdout_byte_offset, stderr_byte_offset=stderr_byte_offset,
            cancel_check=_cancel_check(_execution) if _execution else None,
        )


def _cancel_check(execution: ToolExecutionContext):
    import time

    from aiive.tools.executor import cancellation_requested

    next_check = 0.0

    def check() -> bool:
        nonlocal next_check
        if execution.cancellation.requested:
            return True
        now = time.monotonic()
        if now < next_check:
            return False
        next_check = now + 1
        return cancellation_requested(execution)

    return check
