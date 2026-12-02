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
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from aiive.db.models import AgentTask

from aiive.source_snapshot import excluded_source_path
from aiive.project_paths import worker_subprocess_env

from aiive.storage.data_paths import data_path, data_root
from aiive.task_runtime.worktree import WorktreeIsolation, run_git
from aiive.control.scope import TaskScope, path_within
from aiive.task_runtime.schemas import TaskBrief, WorkspaceRequest

TERMINAL = {"succeeded", "failed", "partial", "cancelled", "expired"}
_last_scan = 0.0


def local_workspace(task: AgentTask) -> dict[str, Any]:
    return ((task.task_state or {}).get("workspaces") or {}).get("backend") or {}


def protected_path(path: Path) -> bool:
    from aiive.project_paths import slots_root, source_root

    root = source_root()
    slots = slots_root()
    return any(path.is_relative_to(protected) for protected in (root, slots))


def protected_repository(root: Path) -> bool:
    from aiive.project_paths import source_root

    canonical = source_root()
    if root == canonical:
        return True
    try:
        for path in (root, canonical):
            if not (path / ".git").exists():
                return False
        common = [run_git(["rev-parse", "--path-format=absolute", "--git-common-dir"], path, check=True)
                  for path in (root, canonical)]
        return Path(common[0].stdout.strip()).resolve() == Path(common[1].stdout.strip()).resolve()
    except (OSError, subprocess.SubprocessError):
        return False


def effective_scope(task: AgentTask, *, desktop: bool = False) -> TaskScope:
    brief = task.task_brief or {}
    scope = TaskScope.from_brief(brief)
    requests = brief.get("workspace_requests") or []
    remote_roots = [item["root"] for item in requests if item["resource"] == "desktop_directory"]
    if desktop:
        roots = tuple(remote for remote in remote_roots if any(path_within(remote, root) for root in scope.allowed_roots))
        return replace(scope, allowed_roots=roots, env={})
    workspace = local_workspace(task)
    roots = tuple(root for root in scope.allowed_roots
                  if not any(path_within(root, remote) or path_within(remote, root) for remote in remote_roots))
    if workspace.get("isolation") in {"git_worktree", "snapshot"}:
        source = Path(workspace["source_repository"]).resolve()
        roots = tuple(root for root in roots if not (
            source.is_relative_to(Path(root).expanduser().resolve())
            or Path(root).expanduser().resolve().is_relative_to(source)
        ))
        if any(source.is_relative_to(Path(root).expanduser().resolve()) for root in scope.allowed_roots):
            roots = (workspace["path"], *roots)
    elif workspace and any(path_within(workspace["path"], root) for root in scope.allowed_roots):
        roots = tuple(dict.fromkeys([workspace["path"], *roots]))
    return replace(scope, allowed_roots=roots)


class WorkspaceManager:
    def __init__(self, db: Session):
        self.db: Session = db

    def validate_requests(self, brief: TaskBrief, thread_id: str, node_id: str | None) -> str | None:
        from aiive.db.models import DesktopNode, ThreadDesktopBinding
        from aiive.desktop.node_service import desktop_node_service

        local = [item for item in brief.workspace_requests if item.resource != "desktop_directory"]
        remote = [item for item in brief.workspace_requests if item.resource == "desktop_directory"]
        if len(local) > 1:
            raise ValueError("one_backend_workspace_supported")
        if remote and not node_id:
            binding = self.db.get(ThreadDesktopBinding, thread_id)
            node = None if binding else desktop_node_service.resolve_online_node(self.db, thread_id)
            node_id = binding.node_id if binding else node.id if node else None
        device = self.db.get(DesktopNode, node_id) if node_id else None
        if (node_id or remote) and device is None:
            raise ValueError("desktop_workspace_requires_selected_device")
        if device and not remote and not local and brief.scope.allowed_roots:
            path_type = PureWindowsPath if device.platform == "win32" else PurePosixPath
            if not all(path_type(root).is_absolute() for root in brief.scope.allowed_roots):
                raise ValueError("desktop_workspace_requires_absolute_directory")
            remote = [WorkspaceRequest(resource="desktop_directory", root=root, access="read_write")
                      for root in brief.scope.allowed_roots]
            brief.workspace_requests = remote
        for item in brief.workspace_requests:
            permitted = brief.scope.allowed_roots
            if item.resource == "desktop_directory" and device:
                path_type = PureWindowsPath if device.platform == "win32" else PurePosixPath
                authorized = (path_type(item.root).is_absolute()
                              and any(path_type(root).is_absolute() and path_within(item.root, root) for root in permitted))
            else:
                path = Path(item.root).expanduser()
                authorized = path.is_absolute() and any(
                    Path(root).expanduser().is_absolute() and path.resolve().is_relative_to(Path(root).expanduser().resolve())
                    for root in permitted
                )
                if authorized and item.access == "read_write":
                    protected = protected_path(path.resolve()) or protected_repository(path.resolve())
                    from aiive.project_paths import slots_root, source_root
                    if protected and (item.isolation != "git_worktree" or path.resolve().is_relative_to(slots_root())
                                      or (path.resolve() != source_root() and not protected_repository(path.resolve()))):
                        raise ValueError("protected_source_requires_isolated_repository")
            if not authorized:
                raise ValueError("workspace_root_outside_task_scope")
            if item.isolation == "snapshot" and item.resource != "directory":
                raise ValueError("snapshot_requires_backend_directory")
            if item.isolation == "git_worktree" and item.resource != "git_repository":
                raise ValueError("git_worktree_requires_git_repository")
        return node_id

    def ensure(self, task: AgentTask, run_id: str) -> None:
        from aiive.task_runtime.repository import TaskRepository

        request = next((item for item in (task.task_brief or {}).get("workspace_requests", [])
                        if item["resource"] != "desktop_directory"), None)
        if request is None:
            return
        current = local_workspace(task)
        if current:
            path = Path(current["path"])
            if not path.is_dir() or path.resolve() != path:
                raise ValueError("stored_workspace_unavailable")
            if current["isolation"] in {"git_worktree", "snapshot"}:
                if path != WorktreeIsolation.path_for(task.id) or not metadata_path(path).is_file():
                    raise ValueError("stored_workspace_unavailable")
                metadata = read_metadata(path)
                if Path(metadata["source"]).resolve() != Path(current["source_repository"]).resolve():
                    raise ValueError("workspace_source_mismatch")
                if "revision" not in current:
                    task.task_state = {**(task.task_state or {}), "workspaces": {
                        "backend": {**current, "revision": metadata.get("base_commit")},
                    }}
            return
        root = Path(request["root"]).expanduser().resolve(strict=True)
        isolation = request["isolation"]
        protected = protected_repository(root)
        revision = None
        path = root
        if isolation == "git_worktree":
            if not protected:
                # WorktreeIsolation also supports a directory snapshot for protected deployments without Git.
                git_root = run_git(["rev-parse", "--show-toplevel"], root, check=True).stdout.strip()
                if root != Path(git_root).resolve():
                    raise ValueError("git_worktree_requires_repository_root")
            path, metadata = create_workspace(task.id, root, selfdev=protected)
            if Path(metadata["source"]).resolve() != root:
                raise ValueError("workspace_source_mismatch")
            revision = metadata.get("base_commit")
        elif isolation == "snapshot":
            path, metadata = create_workspace(task.id, root, snapshot=True)
            if Path(metadata["source"]).resolve() != root:
                raise ValueError("workspace_source_mismatch")
        elif not root.is_dir():
            raise ValueError("workspace_directory_unavailable")
        workspace = {
            "status": "ready", "path": str(path), "isolation": isolation, "revision": revision,
            **({"source_repository": str(root), "protected_source": protected} if request["resource"] == "git_repository" or isolation == "snapshot" else {}),
        }
        task.task_state = {**(task.task_state or {}), "workspaces": {"backend": workspace}}
        TaskRepository(self.db).append_event(
            task.id, "workspace_ready", workspace, visibility="task", run_id=run_id,
        )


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


def workspace_stamp(workspace: Path) -> list[tuple[str, int, int]]:
    """Detect normal Shell edits without hashing the full worktree after every command."""
    files = source_files(workspace, git=(workspace / ".git").exists())
    entries = []
    for name in files:
        try:
            info = (workspace / name).lstat()
        except FileNotFoundError:
            continue
        entries.append((name, info.st_mtime_ns, info.st_size))
    return entries


def snapshot_hash(files: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def changes(workspace: Path, metadata: dict[str, Any], current: dict[str, str] | None = None) -> list[str]:
    if current is None:
        current = inventory(workspace, git=metadata["git"])
    original = {name: value for name, value in metadata["files"].items()
                if not excluded_source_path(PurePosixPath(name))}
    return sorted(name for name in current.keys() | original.keys() if current.get(name) != original.get(name))


def verified_workspace_hash(task_id: str) -> str | None:
    from aiive.tools.shell_sessions import task_has_live_sessions

    try:
        if task_has_live_sessions(task_id):
            return None
        workspace = WorktreeIsolation.path_for(task_id)
        metadata = read_metadata(workspace)
        if not workspace.is_dir():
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
    task_id: str, canonical: Path, *, selfdev: bool = False, snapshot: bool = False,
) -> tuple[Path, dict[str, Any]]:
    workspace = WorktreeIsolation.path_for(task_id)
    workspace.parent.mkdir(parents=True, exist_ok=True)
    if metadata_path(workspace).is_file() and workspace.is_dir():
        return workspace, read_metadata(workspace)
    try:
        isolation = None if snapshot else WorktreeIsolation(canonical)
    except (ValueError, FileNotFoundError):
        isolation = None
    if isolation is not None:
        base_ref = "HEAD"
        if selfdev:
            from aiive.supervisor.slot_manager import SlotManager

            manager = SlotManager()
            revision = manager.read_manifest(manager.active_app_root().parent).get("source_commit")
            if revision and run_git(["cat-file", "-e", f"{revision}^{{commit}}"], canonical, check=False).returncode == 0:
                base_ref = revision
        isolation.create(task_id, base_ref=base_ref, checkout=False)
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
                "source": str(canonical), "deployment": deployment,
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


def _archive_changes(db: Session, task: AgentTask, workspace: Path, metadata: dict[str, Any]) -> None:
    import io

    from aiive.db.models import TaskArtifact
    from aiive.storage.object_store import import_content_addressed
    from aiive.task_runtime.read_repository import TaskReadRepository, inherit_sources

    if not TaskReadRepository(db).task_visible(task):
        return
    if db.query(TaskArtifact.id).filter_by(task_id=task.id, artifact_type="workspace_delta").first():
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
                task_id=task.id, name="workspace-changes.tar.gz", artifact_type="workspace_delta",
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
    from aiive.task_runtime.repository import TaskRepository
    from aiive.task_runtime.schemas import TaskBudget
    from aiive.tools.shell_sessions import cancel_task_sessions, prune_sessions

    prune_sessions()
    cutoff = now - settings.aiive_coding_workspace_retention_days * 86400
    root = data_path("task-worktrees")
    for workspace in root.iterdir() if root.is_dir() else ():
        if not workspace.is_dir() or workspace.is_symlink():
            continue
        task = db.get(AgentTask, workspace.name)
        try:
            if task is not None and task.status not in TERMINAL:
                budget = TaskBudget.from_stored(task.budgets)
                lifetime = budget.max_wall_time_seconds
                blocked = task.status in {"blocked_user", "blocked_approval", "blocked_node"}
                if blocked and lifetime and _timestamp(task.created_at) + lifetime < now:
                    TaskRepository(db).cancel_task(task.id, reason="workspace_budget_expired")
                    db.commit()
                continue
            if task is not None and db.query(AgentAction.id).filter(
                AgentAction.task_id == task.id, AgentAction.status.in_(["dispatched", "running", "unknown"]),
            ).first():
                continue
            if cancel_task_sessions(workspace.name):
                continue
            age = task.updated_at if task is not None else None
            if (_timestamp(age) if age else workspace.stat().st_mtime) >= cutoff:
                continue
            metadata = read_metadata(workspace) if metadata_path(workspace).is_file() else None
            if task is not None and (metadata or (workspace / ".git").is_file()):
                _archive_changes(db, task, workspace, metadata or {
                    "git": True, "files": {}, "source": local_workspace(task).get("source_repository"),
                })
            repository = (metadata or {}).get("source") or (local_workspace(task).get("source_repository") if task else None)
            if repository and (workspace / ".git").is_file():
                WorktreeIsolation(Path(repository)).remove(workspace.name, force=True)
            else:
                shutil.rmtree(workspace)
            metadata_path(workspace).unlink(missing_ok=True)
            if task is not None:
                current = local_workspace(task)
                if current.get("path") == str(workspace):
                    task.task_state = {**(task.task_state or {}), "workspaces": {
                        "backend": {**current, "status": "released"},
                    }}
                    db.commit()
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            logging.getLogger(__name__).exception("Workspace cleanup failed: %s", workspace)
