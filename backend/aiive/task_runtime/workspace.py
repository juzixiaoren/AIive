from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from aiive.db.models import AgentTask

from aiive.source_snapshot import excluded_source_path
from aiive.project_paths import worker_subprocess_env

from aiive.storage.data_paths import data_path, data_root
from aiive.task_runtime.worktree import WorktreeIsolation, run_git

TERMINAL = {"succeeded", "failed", "partial", "cancelled", "expired"}
_last_scan = 0.0


def backend_workspaces(task: AgentTask) -> dict[str, dict[str, Any]]:
    return (task.task_state or {}).get("workspaces") or {}


def local_workspace(task: AgentTask, workspace_id: str | None = None) -> dict[str, Any]:
    workspaces = backend_workspaces(task)
    if workspace_id is not None:
        return workspaces.get(workspace_id, {})
    return next(iter(workspaces.values())) if len(workspaces) == 1 else {}

def validate_workspace_selection(value: str) -> str:
    from aiive.control.scope import blocked_local_path
    from aiive.project_paths import slots_root, source_root

    path = Path(value.strip()).expanduser()
    if not path.is_absolute() or not path.is_dir():
        raise ValueError("workspace_must_be_an_existing_backend_directory")
    root = path.resolve()
    source = source_root()
    if blocked_local_path(root) or root.is_relative_to(slots_root()):
        raise ValueError("workspace_path_protected")
    if root != source and (root.is_relative_to(source) or source.is_relative_to(root)):
        raise ValueError("select_the_aiive_repository_root_for_a_candidate")
    return str(root)

def source_files(root: Path, *, git: bool = False) -> list[str]:
    from aiive.project_paths import runtime_root, slots_root

    root = root.resolve()
    excluded_roots = {folder for folder in (data_root(), slots_root(), runtime_root())
                      if folder != root and folder.is_relative_to(root)}

    def allowed(name: str) -> bool:
        path = root / name
        if excluded_source_path(PurePosixPath(name)):
            return False
        if not path.is_file() and not path.is_symlink():
            return False
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            return False
        return (resolved.is_relative_to(root)
                and not excluded_source_path(PurePosixPath(resolved.relative_to(root).as_posix()),
                                             directory=resolved.is_dir())
                and not any(resolved.is_relative_to(folder) for folder in excluded_roots)
                and not (path.is_symlink() and Path(os.readlink(path)).is_absolute()))

    if git:
        entries = run_git(["ls-files", "-z", "--cached", "--others", "--exclude-standard"], root, check=True)
        return sorted({name for name in entries.stdout.split("\0") if name and allowed(name)})
    files = []
    for directory, dirs, names in os.walk(root):
        base = Path(directory)
        dirs[:] = [name for name in dirs if (base / name) not in excluded_roots
                   and not excluded_source_path(PurePosixPath((base / name).relative_to(root).as_posix()),
                                                directory=True)]
        files.extend(relative for name in names if allowed(relative := (base / name).relative_to(root).as_posix()))
    return sorted(files)


def copy_files(source: Path, target: Path, paths: list[str]) -> None:
    for name in paths:
        src = source / name
        dst = target / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink():
            dst.unlink()
        shutil.copy2(src, dst, follow_symlinks=False)


def inventory(root: Path, *, git: bool = False, paths: Iterable[str] | None = None) -> dict[str, str]:
    result = {}
    for name in source_files(root, git=git) if paths is None else paths:
        path = root / name
        if path.is_symlink():
            result[name] = "link:" + os.readlink(path)
        else:
            with path.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            result[name] = f"{path.stat().st_mode & 0o111}:{digest}"
    return result


def workspace_stamp(workspace: Path) -> list[tuple[str, int, int, int, int]]:
    """Detect normal Shell edits without hashing the full worktree after every command."""
    files = source_files(workspace, git=(workspace / ".git").exists())
    entries = []
    for name in files:
        try:
            info = (workspace / name).lstat()
        except FileNotFoundError:
            continue
        entries.append((name, info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_mode))
    return entries


def snapshot_hash(files: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def changes(workspace: Path, metadata: dict[str, Any], current: dict[str, str] | None = None) -> list[str]:
    if current is None:
        current = inventory(workspace, git=metadata["git"])
    original = {name: value for name, value in metadata["files"].items()
                if not excluded_source_path(PurePosixPath(name))}
    return sorted(name for name in current.keys() | original.keys() if current.get(name) != original.get(name))


def verified_workspace_hash(task_id: str, workspace_id: str | None = None) -> str | None:
    from aiive.tools.shell_sessions import task_has_live_sessions

    try:
        if workspace_id is None:
            legacy = WorktreeIsolation.path_for(task_id)
            candidates = [legacy, *legacy.parent.glob(f"{legacy.name}--*")]
            protected = []
            for path in candidates:
                if path.is_dir() and metadata_path(path).is_file():
                    metadata = read_metadata(path)
                    if metadata.get("deployment"):
                        protected.append(path)
            if len(protected) != 1:
                return None
            workspace = protected[0]
        else:
            workspace = WorktreeIsolation.path_for(task_id, workspace_id)
        metadata = read_metadata(workspace)
        if not workspace.is_dir() or task_has_live_sessions(task_id):
            return None
        return snapshot_hash(inventory(workspace, git=metadata["git"]))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return None


def metadata_path(workspace: Path) -> Path:
    return workspace.with_suffix(".json")


def read_metadata(workspace: Path) -> dict[str, Any]:
    return json.loads(metadata_path(workspace).read_text(encoding="utf-8"))


def checkout_source_files(workspace: Path) -> None:
    """Populate a Git worktree without materializing excluded tracked files."""
    run_git(["read-tree", "HEAD"], workspace, check=True)
    tracked = run_git(["ls-files", "-z"], workspace, check=True).stdout.split("\0")
    paths = [name for name in tracked if name and not excluded_source_path(PurePosixPath(name))]
    if paths:
        subprocess.run(
            ["git", "checkout-index", "--force", "-z", "--stdin"], cwd=workspace, check=True,
            input=("\0".join(paths) + "\0").encode("utf-8"), capture_output=True, timeout=30, env=worker_subprocess_env(),
        )
    copied = set(source_files(workspace, git=True))
    for name in set(paths) - copied:
        path = workspace / name
        if path.is_symlink() or path.is_file():
            path.unlink()


def create_workspace(
    task_id: str, canonical: Path, *, selfdev: bool = False, snapshot: bool = False, workspace_id: str = "backend",
) -> tuple[Path, dict[str, Any]]:
    workspace = WorktreeIsolation.path_for(task_id, workspace_id)
    if workspace.is_symlink():
        raise ValueError("worktree_destination_conflict")
    workspace.parent.mkdir(parents=True, exist_ok=True)
    if metadata_path(workspace).is_file() and workspace.is_dir():
        return workspace, read_metadata(workspace)
    try:
        isolation = None if snapshot else WorktreeIsolation(canonical)
    except (ValueError, FileNotFoundError):
        if selfdev:
            raise
        isolation = None
    if isolation is not None:
        base_ref = "HEAD"
        if selfdev:
            from aiive.supervisor.slot_manager import SlotManager

            manager = SlotManager()
            revision = manager.read_manifest(manager.active_app_root().parent).get("source_commit")
            if revision and run_git(["cat-file", "-e", f"{revision}^{{commit}}"], canonical, check=False).returncode == 0:
                base_ref = revision
        isolation.create(task_id, base_ref=base_ref, checkout=False, workspace_id=workspace_id)
        checkout_source_files(workspace)
    else:
        if workspace.exists():
            # A missing receipt means no task actions were dispatched from this copy.
            shutil.rmtree(workspace)
        workspace.mkdir()
        copy_files(canonical, workspace, source_files(canonical))
    deployment = {}
    source_commit = None
    checkout_inventory = None
    active_files: list[str] = []
    if selfdev:
        from aiive.supervisor.slot_manager import SlotManager, tree_fingerprint

        manager = SlotManager()
        if (canonical / "backend" / "aiive" / "main.py").is_file():
            manager.ensure_initialized(canonical)
        active = manager.active_app_root()
        slot = manager.get_active_slot()
        manifest = manager.read_manifest(active.parent)
        if isolation is not None:
            source_commit = run_git(["rev-parse", "HEAD"], workspace, check=True).stdout.strip()
            checkout_inventory = inventory(workspace, git=True)
        full_snapshot = manifest.get("source_snapshot") is True or manifest.get("bootstrap_snapshot") is True
        if (active / "backend" / "aiive").is_dir():
            active_files = source_files(active)
            if full_snapshot:
                for name in set(source_files(workspace, git=isolation is not None)) - set(active_files):
                    (workspace / name).unlink()
            copy_files(active, workspace, active_files)
        deployment = {"active_slot": slot, "active_fingerprint": tree_fingerprint(active)}
    if isolation is not None and run_git(["status", "--porcelain"], workspace, check=True).stdout:
        run_git(["add", "-A"], workspace, check=True)
        run_git(["-c", "user.name=AIive", "-c", "user.email=worker@aiive.local",
                  "commit", "-m", "Record task workspace baseline"], workspace, check=True)
    base_commit = run_git(["rev-parse", "HEAD"], workspace, check=True).stdout.strip() if isolation else None
    metadata: dict[str, Any] = {"git": isolation is not None, "base_commit": base_commit,
                "source": str(canonical), "deployment": deployment, "task_id": task_id, "workspace_id": workspace_id,
                "files": inventory(workspace, git=isolation is not None)}
    if selfdev:
        metadata["source_commit"] = source_commit
        aligned = False
        if source_commit and checkout_inventory is not None:
            deployed_paths = source_files(workspace)
            current = metadata["files"]
            if set(deployed_paths) != set(current):
                current = inventory(workspace, paths=deployed_paths)
            drift = changes(workspace, {"files": checkout_inventory}, current)
            complete = set(active_files) == set(deployed_paths)
            aligned = complete and not drift
            if complete and drift and os.environ.get("AIIVE_GITHUB_PUBLISHER_URL"):
                from aiive.selfdev.git_candidate import build_patch

                # Check Git's own normalization, including LF/CRLF on Windows.
                try:
                    patch, _ = build_patch(workspace, workspace, source_commit, drift)
                    aligned = not patch
                except (OSError, subprocess.SubprocessError):
                    pass
        metadata["baseline_matches_source"] = aligned
    state_file = metadata_path(workspace)
    temp = state_file.with_suffix(".tmp")
    temp.write_text(json.dumps(metadata), encoding="utf-8")
    os.replace(temp, state_file)
    return workspace, metadata


def _archive_changes(db: Session, task: AgentTask, workspace: Path, metadata: dict[str, Any], workspace_id: str = "backend") -> None:
    import io

    from aiive.db.models import TaskArtifact
    from aiive.storage.object_store import import_content_addressed
    from aiive.task_runtime.read_repository import TaskReadRepository, inherit_sources

    if not TaskReadRepository(db).task_visible(task):
        return
    archive_name = "workspace-changes.tar.gz" if workspace_id == "backend" else f"workspace-{workspace_id}-changes.tar.gz"
    if db.query(TaskArtifact.id).filter_by(task_id=task.id, artifact_type="workspace_delta", name=archive_name).first():
        return
    changed = changes(workspace, metadata)
    if not changed:
        return
    with tempfile.NamedTemporaryFile(dir=workspace.parent, delete=False) as stream:
        archive = Path(stream.name)
        try:
            with tarfile.open(fileobj=stream, mode="w:gz") as tar:
                deleted = []
                for name in changed:
                    path = workspace / name
                    if path.is_file() or path.is_symlink():
                        tar.add(path, arcname=f"files/{name}", recursive=False)
                    else:
                        deleted.append(name)
                manifest = json.dumps({"deleted": deleted, "source": metadata["source"]}, ensure_ascii=False).encode()
                info = tarfile.TarInfo("changes.json")
                info.size = len(manifest)
                tar.addfile(info, io.BytesIO(manifest))
            stream.close()
            ref, digest, size = import_content_addressed("task-artifacts", archive)
            artifact = TaskArtifact(
                task_id=task.id, name=archive_name, artifact_type="workspace_delta",
                summary=f"{len(changed)} changed paths", object_bucket=ref.bucket, object_key=ref.key,
                content_hash=digest, content_size=size, mime_type="application/gzip",
            )
            db.add(artifact)
            db.flush()
            inherit_sources(db, "task_artifact", artifact.id, [("agent_task", task.id)])
            db.commit()
        finally:
            archive.unlink(missing_ok=True)


def _timestamp(value: datetime) -> float:
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()


def reap_workspaces(db: Session) -> None:
    global _last_scan
    now = time.time()
    if now - _last_scan < 60:
        return
    _last_scan = now
    from aiive.config import settings
    from aiive.db.models import AgentAction, AgentTask
    from aiive.tools.shell_sessions import cancel_task_sessions, prune_sessions

    prune_sessions()
    cutoff = now - settings.aiive_coding_workspace_retention_days * 86400
    root = data_path("task-worktrees")
    for workspace in root.iterdir() if root.is_dir() else ():
        if not workspace.is_dir() or workspace.is_symlink():
            continue
        # Development worktrees have their own commit-aware release path.
        if workspace.name.endswith("--development"):
            continue
        owner, _, suffix = workspace.name.partition("--")
        task = db.get(AgentTask, workspace.name) or db.get(AgentTask, owner)
        identity = suffix if suffix and (task is None or task.id == owner) else "backend"
        task_id = task.id if task is not None else owner
        try:
            if task is not None and task.status not in TERMINAL:
                continue
            if task is not None and db.query(AgentAction.id).filter(
                AgentAction.task_id == task.id, AgentAction.status.in_(["dispatched", "running", "unknown"]),
            ).first():
                continue
            if cancel_task_sessions(task_id):
                continue
            age = (task.completed_at or task.updated_at) if task is not None else None
            if (_timestamp(age) if age else workspace.stat().st_mtime) >= cutoff:
                continue
            metadata = read_metadata(workspace) if metadata_path(workspace).is_file() else None
            if task is not None and (metadata or (workspace / ".git").is_file()):
                _archive_changes(db, task, workspace, metadata or {
                    "git": True, "files": {}, "source": local_workspace(task, identity).get("source_repository"),
                }, identity)
            repository = (metadata or {}).get("source") or (local_workspace(task, identity).get("source_repository") if task else None)
            if repository and (workspace / ".git").is_file():
                WorktreeIsolation(Path(repository)).remove(task_id, force=True, workspace_id=identity)
            else:
                shutil.rmtree(workspace)
            metadata_path(workspace).unlink(missing_ok=True)
            if task is not None:
                current = local_workspace(task, identity)
                if current.get("path") == str(workspace):
                    task.task_state = {**(task.task_state or {}), "workspaces": {
                        **backend_workspaces(task), identity: {**current, "status": "released"},
                    }}
                    db.commit()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            logging.getLogger(__name__).exception("Workspace cleanup failed: %s", workspace)
