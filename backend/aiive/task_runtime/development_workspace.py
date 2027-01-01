"""Lifecycle of the managed checkout. Ordinary paths and old tasks keep their original semantics."""
from __future__ import annotations

import hashlib
import json
import logging
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout
from langchain_core.messages import BaseMessage, ToolMessage
from sqlalchemy.orm import Session

from aiive.config import settings
from aiive.db.models import AgentTask
from aiive.project_paths import runtime_root, scratch_root, source_root, task_checkout
from aiive.selfdev import development
from aiive.task_runtime.project_guidance import remember_project_paths
from aiive.task_runtime.worktree import GIT_TIMEOUT_SECONDS, WorktreeIsolation, run_git
from aiive.tools.shell_sessions import task_has_live_sessions

logger = logging.getLogger(__name__)
WORKSPACE = "development"


class CheckoutUnavailable(Exception):
    def __init__(self, reason: str, *, retry: bool = False) -> None:
        super().__init__(reason)
        self.retry: bool = retry


def managed(task: AgentTask) -> bool:
    return (task.task_state or {}).get("development_mode") == "worktree"


def needs_checkout(tool: Any, arguments: dict[str, Any], *, scratch: Path | None = None) -> bool:
    """Also handle a generic task whose first interaction is a write or a shell."""
    if tool is None or tool.executor_kind == "desktop_node":
        return False
    if tool.safety.capability_id in {"publish_task_pr", "apply_patch_to_inactive_slot"}:
        return True
    if not tool.safety.writes_external_world and tool.safety.capability_id not in {"run_shell", "run_selfdev_tests"}:
        return False
    for key in tool.definition.path_parameters:
        value = arguments.get(key) or "."
        base = source_root() if key == "workspace" else scratch or source_root()
        if isinstance(value, str):
            target = (base / Path(value).expanduser()).resolve()
            if target.is_relative_to(source_root()) and not target.is_relative_to(scratch_root()):
                return True
    return False


def matching_checkout_reads(messages: list[BaseMessage], checkout: Path) -> list[str]:
    """At checkout creation only, compare the latest visible file receipts against the new tree."""
    root = source_root()
    reads: dict[Path, str] = {}
    for message in messages:
        if not isinstance(message, ToolMessage) or message.name != "read_file" or not isinstance(message.content, str):
            continue
        try:
            receipt = json.loads(message.content)
        except ValueError:
            continue
        result = receipt.get("result") if isinstance(receipt, dict) and receipt.get("ok") else None
        if not isinstance(result, dict) or not isinstance(result.get("path"), str):
            continue
        path = Path(result["path"])
        if path.is_relative_to(root) and ".." not in path.parts:
            reads[path.relative_to(root)] = result.get("sha256", "")

    matches = []
    for relative, digest in reads.items():
        candidate = checkout / relative
        try:
            if not digest or candidate.resolve() != candidate or not candidate.is_file():
                continue
            with candidate.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() == digest:
                    matches.append(str(relative))
        except (OSError, ValueError, RuntimeError):
            continue
    return matches


def prune_task_directories(db: Session) -> None:
    """Expire only terminal tasks' scratch data. Git worktrees and user paths are separate."""
    from aiive.task_runtime.repository import TERMINAL_TASK_STATES

    root = scratch_root()
    if not root.is_dir() or root.is_symlink():
        return
    directories = {p.name: p for p in root.iterdir() if not p.is_symlink() and p.is_dir()}
    if not directories:
        return
    cutoff = datetime.now(UTC) - timedelta(days=settings.aiive_coding_workspace_retention_days)
    expired = db.query(AgentTask.id).filter(
        AgentTask.id.in_(list(directories)), AgentTask.status.in_(TERMINAL_TASK_STATES),
        AgentTask.completed_at < cutoff,
    ).all()
    for (task_id,) in expired:
        try:
            if not task_has_live_sessions(task_id):
                shutil.rmtree(directories[task_id])
        except (OSError, ValueError):
            logger.warning("Cannot retire task directory %s", task_id, exc_info=True)


def check_capacity(root: Path, base: str, destination: Path) -> None:
    """Estimate allocated blocks of tracked blobs, directories and the per-worktree index."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    block = getattr(destination.parent.stat(), "st_blksize", 4096)
    listing = run_git(["ls-tree", "-rlz", base], root, check=True).stdout
    directories = {Path(".")}
    size = 0
    for entry in listing.split("\0"):
        if entry:
            meta, name = entry.split("\t", 1)
            length = meta.split()[-1]
            if length.isdecimal():
                size += ((int(length) + block - 1) // block) * block
            directories.update(Path(name).parents)
    size += len(directories) * block + (root / ".git" / "index").stat().st_size
    free = shutil.disk_usage(destination.parent).free
    required = size + settings.aiive_development_reserve_gib * 1024**3
    if free < required:
        raise CheckoutUnavailable(f"development_disk_space_low: 缺少 {(required - free + 1024**2 - 1) // 1024**2} MiB",
                                  retry=True)


def _verified(task: AgentTask, workspace: dict[str, Any]) -> WorktreeIsolation:
    repo = WorktreeIsolation(source_root())
    path = repo.path_for(task.id, WORKSPACE)
    if (str(path) != workspace["path"] or path.is_symlink()
            or workspace["branch"] != f"aiive/task-{repo.storage_key(task.id, WORKSPACE)}"
            or not repo.is_registered_worktree(path)):
        raise ValueError("workspace_registration_mismatch")
    development.validate_checkout(path, workspace)
    return repo


class DevelopmentRun:
    """Serialize active development runs, without holding the lock over CI or user waits."""

    def __init__(self) -> None:
        self.lock: FileLock | None = None

    def close(self) -> None:
        if self.lock is not None:
            self.lock.release()
            self.lock = None

    def open(self, task: AgentTask) -> None:
        if self.lock is not None:
            return
        try:
            lock = FileLock(str(runtime_root() / "development-writer.lock"), timeout=0, thread_local=False)
            lock.acquire()
            self.lock = lock
            if existing := task_checkout(task):
                _verified(task, existing)
                return
            with FileLock(str(runtime_root() / "development.lock"), timeout=GIT_TIMEOUT_SECONDS):
                self._create(task)
        except Timeout as error:
            raise CheckoutUnavailable("development_writer_busy", retry=True) from error
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
            logger.exception("Unable to open task checkout %s", task.id)
            reason = str(error) if isinstance(error, (ValueError, RuntimeError)) else type(error).__name__
            raise CheckoutUnavailable(f"development_workspace_unavailable: {reason}") from error

    @staticmethod
    def _create(task: AgentTask) -> None:
        root = source_root()
        state = development.development_status()
        if state.get("status") != "aligned":
            raise ValueError("development_baseline_unverified")
        base = state["checkout"]["head"]
        repo = WorktreeIsolation(root)
        path = repo.path_for(task.id, WORKSPACE)
        if path.is_symlink():
            raise ValueError("workspace_registration_mismatch")
        if not path.exists():
            check_capacity(root, base, path)
        workspace = {"path": str(path), "branch": f"aiive/task-{repo.storage_key(task.id, WORKSPACE)}",
                     "base": base, "deployed": state["deployed"]}
        repo.create(task.id, base, workspace_id=WORKSPACE)
        _verified(task, workspace)
        prior = task.task_state or {}
        guidance = [p for p in prior.get("project_guidance_paths", []) if not Path(p).is_relative_to(root)]
        task.task_state = {**prior, "development_workspace": workspace, "project_guidance_paths": guidance,
                           "development_baseline": development.development_baseline(workspace)}
        remember_project_paths(task, [str(path)])


def release(task: AgentTask) -> None:
    """Only called after the success report and integration commit are durable."""
    workspace = task_checkout(task)
    if task.status != "succeeded" or not workspace.get("integrated"):
        return
    try:
        repo = _verified(task, workspace)
        path = Path(workspace["path"])
        if task_has_live_sessions(task.id):
            return
        if run_git(["rev-parse", "HEAD"], path, check=True).stdout.strip() != workspace["commit"]:
            return
        if run_git(["--no-optional-locks", "status", "--porcelain", "--ignored"], path, check=True).stdout:
            return
        repo.remove(task.id, workspace_id=WORKSPACE)
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
        logger.warning("Preserving task checkout %s", task.id, exc_info=True)
