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
from uuid import uuid4
from collections.abc import Iterable
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from aiive.db.models import AgentTask, DesktopNode

from aiive.source_snapshot import excluded_source_path
from aiive.project_paths import worker_subprocess_env

from aiive.storage.data_paths import data_path, data_root
from aiive.task_runtime.worktree import WorktreeIsolation, run_git
from aiive.control.scope import TaskScope, path_within
from aiive.task_runtime.schemas import TaskBrief, WorkspaceRequest

TERMINAL = {"succeeded", "failed", "partial", "cancelled", "expired"}
_last_scan = 0.0


def backend_workspaces(task: AgentTask) -> dict[str, dict[str, Any]]:
    return (task.task_state or {}).get("workspaces") or {}


def local_workspace(task: AgentTask, workspace_id: str | None = None) -> dict[str, Any]:
    workspaces = backend_workspaces(task)
    if workspace_id is not None:
        return workspaces.get(workspace_id, {})
    return next(iter(workspaces.values())) if len(workspaces) == 1 else {}


def protected_workspace(task: AgentTask) -> dict[str, Any]:
    return next((item for item in backend_workspaces(task).values()
                 if item.get("protected_source") and item.get("isolation") == "git_worktree"), {})


def workspace_requests(task: AgentTask) -> list[dict[str, Any]]:
    return (task.task_brief or {}).get("workspace_requests") or []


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


def configured_local_roots() -> tuple[str, ...]:
    from aiive.config import settings

    return tuple(dict.fromkeys(str(path.resolve()) for value in settings.aiive_task_local_roots
                               if (path := Path(value).expanduser()).is_absolute() and path.is_dir()))


def default_worker_directory() -> str:
    roots = configured_local_roots()
    return roots[0] if len(roots) == 1 else str(Path.home().resolve())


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


def selected_workspace_brief(path: str, *, read_only: bool = False) -> dict[str, Any]:
    from aiive.project_paths import source_root
    from aiive.task_runtime.router import protected_workspace_request

    root = validate_workspace_selection(path)
    if root == str(source_root()):
        request = protected_workspace_request()
    else:
        request = {"resource": "directory", "root": root, "isolation": "shared", "access": "read_write"}
    if read_only:
        request["access"] = "read_only"
    return request


def discover_project_resources(task: AgentTask) -> list[dict[str, str]]:
    from aiive.project_paths import source_root

    scope = TaskScope.from_brief(task.task_brief or {})
    roots = configured_local_roots() if scope.resolve_roots else scope.allowed_roots
    result = [{"kind": "directory", "root": root} for root in roots]
    source = source_root()
    if (scope.resolve_roots or str(source) in scope.allowed_roots) and (source / ".git").exists():
        result.append({"kind": "aiive_project", "root": str(source), "access": "isolated_candidate"})
    return result


def effective_scope(
    task: AgentTask, *, desktop: bool = False, workspace_id: str | None = None, node_id: str = "",
) -> TaskScope:
    scope = TaskScope.from_brief(task.task_brief or {})
    requests = workspace_requests(task)
    remote_roots = [item["root"] for item in requests if item["resource"] == "desktop_directory"]
    if not desktop and scope.resolve_roots:
        scope = replace(scope, allowed_roots=tuple(dict.fromkeys((*scope.allowed_roots, *configured_local_roots()))))
    if desktop:
        grants = scope.allowed_roots
        if scope.resolve_roots:
            from aiive.config import settings

            grants = (*grants, *(root for root in settings.aiive_task_desktop_roots.get(node_id, [])
                                 if PurePosixPath(root).is_absolute() or PureWindowsPath(root).is_absolute()))
        roots = tuple(remote for remote in remote_roots if any(path_within(remote, root) for root in grants))
        return replace(scope, allowed_roots=roots if remote_roots else grants if scope.resolve_roots else (), env={},
                       unrestricted_local=False, approve_outside_workspace=False)
    workspace = local_workspace(task, workspace_id) if workspace_id is not None else {}
    if workspace_id is not None:
        root = workspace.get("request_root") or workspace.get("source_repository") or workspace.get("path")
        authorized = root and any(Path(root).resolve().is_relative_to(Path(grant).expanduser().resolve())
                                  for grant in scope.allowed_roots if Path(grant).expanduser().is_absolute())
        if scope.resolve_roots and workspace.get("protected_source"):
            from aiive.project_paths import source_root

            authorized = root == str(source_root()) and path_is_managed_candidate(task, workspace_id, workspace)
        path = Path(workspace["path"]) if workspace.get("path") else None
        ready = workspace.get("status", "ready") == "ready" and path and path.is_dir() and path.resolve() == path
        return replace(scope, allowed_roots=(str(path),) if authorized and ready else (), unrestricted_local=False)
    isolated = [Path(item["root"]).expanduser().resolve() for item in requests
                if item["isolation"] in {"git_worktree", "snapshot"} and item["resource"] != "desktop_directory"]
    for item in backend_workspaces(task).values():
        if item.get("isolation") in {"git_worktree", "snapshot"} and item.get("source_repository"):
            isolated.append(Path(item["source_repository"]).resolve())
    roots = [root for root in scope.allowed_roots
             if not any(path_within(root, remote) or path_within(remote, root) for remote in remote_roots)
             and not any(Path(root).expanduser().resolve().is_relative_to(source)
                         or source.is_relative_to(Path(root).expanduser().resolve()) for source in isolated)]
    for identity, item in backend_workspaces(task).items():
        if item.get("status", "ready") == "ready":
            roots.extend(effective_scope(task, workspace_id=identity).allowed_roots)
    return replace(scope, allowed_roots=tuple(dict.fromkeys(roots)))


def path_is_managed_candidate(task: AgentTask, workspace_id: str, record: dict[str, Any]) -> bool:
    return bool(record.get("path") == str(WorktreeIsolation.path_for(task.id, workspace_id))
                and record.get("isolation") == "git_worktree")


class WorkspaceManager:
    def __init__(self, db: Session):
        self.db: Session = db

    def request_device(self, thread_id: str, node_id: str | None, *, remote: bool) -> DesktopNode | None:
        from aiive.db.models import DesktopNode, ThreadDesktopBinding
        from aiive.desktop.node_service import desktop_node_service

        if remote and not node_id:
            binding = self.db.get(ThreadDesktopBinding, thread_id)
            node = None if binding else desktop_node_service.resolve_online_node(self.db, thread_id)
            node_id = binding.node_id if binding else node.id if node else None
        return self.db.get(DesktopNode, node_id, populate_existing=True) if node_id else None

    def validate_requests(self, brief: TaskBrief, thread_id: str, node_id: str | None) -> str | None:
        local = [item for item in brief.workspace_requests if item.resource != "desktop_directory"]
        remote = [item for item in brief.workspace_requests if item.resource == "desktop_directory"]
        device = self.request_device(thread_id, node_id, remote=bool(remote))
        if (node_id or remote) and device is None:
            raise ValueError("desktop_workspace_requires_selected_device")
        node_id = device.id if device is not None else None
        if device and not remote and not local and brief.scope.allowed_roots:
            path_type = PureWindowsPath if device.platform == "win32" else PurePosixPath
            if not all(path_type(root).is_absolute() for root in brief.scope.allowed_roots):
                raise ValueError("desktop_workspace_requires_absolute_directory")
            remote = [WorkspaceRequest(resource="desktop_directory", root=root, access="read_write")
                      for root in brief.scope.allowed_roots]
            brief.workspace_requests = remote
        ids = {item.workspace_id for item in brief.workspace_requests if item.workspace_id}
        if len(ids) != sum(item.workspace_id is not None for item in brief.workspace_requests):
            raise ValueError("duplicate_workspace_id")
        local_roots: dict[Path, str] = {}
        protected_count = 0
        for item in brief.workspace_requests:
            if item.resource == "desktop_directory" and item.workspace_id == "backend":
                raise ValueError("backend_workspace_id_reserved")
            if item.workspace_id is None:
                item.workspace_id = "backend" if item.resource != "desktop_directory" and "backend" not in ids else str(uuid4())
                ids.add(item.workspace_id)
            permitted = brief.scope.allowed_roots
            if brief.scope.resolve_roots:
                if item.resource == "desktop_directory" and device:
                    from aiive.config import settings

                    permitted = [*permitted, *settings.aiive_task_desktop_roots.get(device.id, [])]
                else:
                    from aiive.project_paths import source_root

                    permitted = [*permitted, *configured_local_roots()]
                    if item.resource == "git_repository" and item.isolation == "git_worktree":
                        permitted.append(str(source_root()))
            if item.resource == "desktop_directory" and device:
                path_type = PureWindowsPath if device.platform == "win32" else PurePosixPath
                authorized = (path_type(item.root).is_absolute()
                              and any(path_type(root).is_absolute() and path_within(item.root, root) for root in permitted))
            else:
                path = Path(item.root).expanduser()
                resolved = path.resolve()
                if resolved in local_roots:
                    raise ValueError("duplicate_backend_workspace_root")
                if any(
                    (item.isolation == "shared" or isolation == "shared")
                    and (resolved.is_relative_to(other) or other.is_relative_to(resolved))
                    for other, isolation in local_roots.items()
                ):
                    raise ValueError("overlapping_backend_workspace_roots")
                managed = data_path("task-worktrees").resolve()
                if resolved.is_relative_to(managed):
                    raise ValueError("managed_workspace_cannot_be_requested_as_source")
                local_roots[resolved] = item.isolation
                if item.isolation == "git_worktree" and protected_repository(resolved):
                    protected_count += 1
                    if protected_count > 1:
                        raise ValueError("one_protected_candidate_workspace_per_task")
                authorized = path.is_absolute() and any(
                    Path(root).expanduser().is_absolute() and path.resolve().is_relative_to(Path(root).expanduser().resolve())
                    for root in permitted
                )
                if authorized and item.access == "read_write":
                    protected = protected_path(path.resolve()) or protected_repository(path.resolve())
                    from aiive.project_paths import slots_root, source_root
                    if not protected and any(root.is_relative_to(path.resolve()) for root in (source_root(), slots_root())):
                        raise ValueError("workspace_contains_protected_source")
                    if protected and (item.isolation != "git_worktree" or path.resolve().is_relative_to(slots_root())
                                      or (path.resolve() != source_root() and not protected_repository(path.resolve()))):
                        raise ValueError("protected_source_requires_isolated_repository")
            if not authorized:
                raise ValueError("workspace_root_outside_task_scope")
            if item.resource != "desktop_directory":
                item.root = str(Path(item.root).expanduser().resolve())
            if item.isolation == "snapshot" and item.resource != "directory":
                raise ValueError("snapshot_requires_backend_directory")
            if item.isolation == "git_worktree" and item.resource != "git_repository":
                raise ValueError("git_worktree_requires_git_repository")
        return node_id

    def resolve_for_action(
        self, task: AgentTask, run_id: str, *, workspace_id: str | None,
        project_operation: bool, path_arguments: list[str],
    ) -> None:
        """Bind a local resource under the caller's task row lock before freezing an Action."""
        from aiive.project_paths import slots_root, source_root
        from aiive.task_runtime.router import protected_workspace_request

        if workspace_id or workspace_requests(task) or task.target_node_id:
            return
        raw = task.task_brief or {}
        brief = TaskBrief.model_validate(raw)
        scope = effective_scope(task)
        project = source_root()
        operands = [Path(value).expanduser().resolve() for value in path_arguments
                    if Path(value).expanduser().is_absolute()]
        available = (scope.resolve_roots or str(project) in scope.allowed_roots) and (project / ".git").exists()
        project_selected = available and (
            project_operation or any(path.is_relative_to(project) for path in operands)
            or (not operands and scope.allowed_roots == (str(project),))
        )
        if project_selected:
            request = WorkspaceRequest.model_validate(protected_workspace_request())
        elif not project_operation and not scope.unrestricted_local:
            roots = [Path(root).expanduser().resolve() for root in scope.allowed_roots
                     if Path(root).is_absolute()]
            matches = sorted({root for root in roots if operands and all(path.is_relative_to(root) for path in operands)},
                             key=lambda root: len(root.parts), reverse=True)
            selected = matches[0] if matches else roots[0] if not operands and len(roots) == 1 else None
            if selected is None:
                return
            if any(selected.is_relative_to(root) or root.is_relative_to(selected) for root in (project, slots_root())):
                return
            request = WorkspaceRequest(resource="directory", root=str(selected), access="read_write")
        else:
            return
        request.workspace_id = "backend"
        brief.workspace_requests = [request]
        task.task_brief = brief.model_dump(mode="json")
        self.ensure(task, run_id, "backend")

    def ensure(self, task: AgentTask, run_id: str, workspace_id: str | None = None) -> None:
        from aiive.task_runtime.repository import TaskRepository

        repo = TaskRepository(self.db)
        for raw in workspace_requests(task):
            if raw["resource"] == "desktop_directory":
                continue
            request = WorkspaceRequest.model_validate(raw)
            identity = request.workspace_id or "backend"
            if workspace_id is not None and identity != workspace_id:
                continue
            current = local_workspace(task, identity)
            try:
                current_record = self._ensure_one(task.id, identity, request, current)
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
                current_record = {
                    **current, "status": "failed", "error": str(error)[:600],
                    "initialization_retryable": isinstance(error, (OSError, subprocess.TimeoutExpired))
                    or str(error) in {"workspace_directory_unavailable", "stored_workspace_unavailable"},
                }
            record = {
                **current_record, "workspace_id": identity, "resource": request.resource,
                "request_root": request.root, "isolation": request.isolation, "access": request.access,
                "purpose": request.purpose,
            }
            if record != current:
                state = dict(task.task_state or {})
                task.task_state = {**state, "workspaces": {**backend_workspaces(task), identity: record}}
                repo.append_event(task.id, "workspace_state", record, visibility="task", run_id=run_id)

    @staticmethod
    def _ensure_one(
        task_id: str, identity: str, request: WorkspaceRequest, current: dict[str, Any],
    ) -> dict[str, Any]:
        root = Path(request.root).expanduser().resolve(strict=True)
        isolation = request.isolation
        protected = protected_repository(root) if request.resource == "git_repository" else False
        isolated = isolation in {"git_worktree", "snapshot"}
        if current.get("path"):
            path = Path(current["path"])
            if not path.is_dir() or path.resolve() != path:
                raise ValueError("stored_workspace_unavailable")
            if isolated:
                if path != WorktreeIsolation.path_for(task_id, identity) or not metadata_path(path).is_file():
                    raise ValueError("stored_workspace_unavailable")
                metadata = read_metadata(path)
            else:
                metadata = {}
        elif isolated:
            if isolation == "git_worktree" and not protected:
                git_root = run_git(["rev-parse", "--show-toplevel"], root, check=True).stdout.strip()
                if root != Path(git_root).resolve():
                    raise ValueError("git_worktree_requires_repository_root")
            path, metadata = create_workspace(
                task_id, root, selfdev=protected, snapshot=isolation == "snapshot", workspace_id=identity,
            )
        else:
            if not root.is_dir():
                raise ValueError("workspace_directory_unavailable")
            path, metadata = root, {}
        if isolated:
            if Path(metadata["source"]).resolve() != root or metadata.get("task_id") != task_id or metadata.get("workspace_id", "backend") != identity:
                raise ValueError("workspace_source_mismatch")
            if protected and (not metadata.get("git") or not metadata.get("source_commit")
                              or not WorktreeIsolation(root).is_registered_worktree(path)):
                raise ValueError("protected_candidate_worktree_invalid")
        return {
            "status": "ready", "path": str(path), "revision": metadata.get("base_commit"),
            **({"source_repository": str(root), "protected_source": protected or bool(current.get("protected_source"))}
               if request.resource == "git_repository" or isolated else {}),
        }

    def register_request(
        self, task: AgentTask, request: WorkspaceRequest, *, replace_id: str | None = None,
    ) -> WorkspaceRequest:
        from sqlalchemy import or_
        from aiive.db.models import AgentAction

        brief = TaskBrief.model_validate(task.task_brief)
        old = next((item for item in brief.workspace_requests if item.workspace_id == replace_id), None) if replace_id else None
        if replace_id:
            existing = local_workspace(task, replace_id)
            if old is None or old.resource == "desktop_directory" or request.resource == "desktop_directory":
                raise ValueError("replacement_requires_backend_workspace")
            if existing.get("status") != "failed" or self.db.query(AgentAction.id).filter(
                AgentAction.task_id == task.id, AgentAction.workspace_id == replace_id,
                or_(AgentAction.started_at.is_not(None), AgentAction.status.in_(["ready", "awaiting_approval", "dispatched", "running", "unknown"])),
            ).first():
                raise ValueError("workspace_replacement_requires_failed_unused_workspace")
            request = request.model_copy(update={"workspace_id": replace_id})
            brief.workspace_requests = [request if item == old else item for item in brief.workspace_requests]
        else:
            same = next((item for item in brief.workspace_requests if item == request or (
                request.workspace_id is None and item.model_dump(exclude={"workspace_id"})
                == request.model_dump(exclude={"workspace_id"})
            )), None)
            if same is None:
                brief.workspace_requests.append(request)
            else:
                request = same
        brief = TaskBrief.model_validate(brief.model_dump())
        node_id = self.validate_requests(brief, task.thread_id, task.target_node_id)
        requested_root = (request.root if request.resource == "desktop_directory"
                          else str(Path(request.root).expanduser().resolve()))
        saved = next(item for item in brief.workspace_requests if
                     (item.workspace_id == request.workspace_id if request.workspace_id
                      else item.root == requested_root and item.resource == request.resource))
        assert saved.workspace_id is not None
        if old is not None:
            self._discard_unused(task.id, saved.workspace_id, old)
            task.task_state = {**(task.task_state or {}), "workspaces": {
                key: item for key, item in backend_workspaces(task).items() if key != saved.workspace_id
            }}
        task.task_brief = brief.model_dump(mode="json")
        task.target_node_id = node_id
        return saved

    @staticmethod
    def _discard_unused(task_id: str, identity: str, old: WorkspaceRequest) -> None:
        if old.isolation == "shared":
            return
        path = WorktreeIsolation.path_for(task_id, identity)
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError("worktree_destination_conflict")
        receipt = metadata_path(path)
        if receipt.is_file() and Path(read_metadata(path)["source"]).resolve() != Path(old.root).resolve():
            raise ValueError("workspace_source_mismatch")
        if old.isolation == "git_worktree" and (path / ".git").exists():
            WorktreeIsolation(Path(old.root)).remove(task_id, workspace_id=identity, force=True)
        elif path.is_dir():
            shutil.rmtree(path)
        receipt.unlink(missing_ok=True)
        receipt.with_suffix(".tmp").unlink(missing_ok=True)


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
        if not workspace.is_dir() or task_has_live_sessions(task_id, workspace_id=metadata.get("workspace_id") or "backend"):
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
        owner, _, suffix = workspace.name.partition("--")
        task = db.get(AgentTask, workspace.name) or db.get(AgentTask, owner)
        identity = suffix if suffix and (task is None or task.id == owner) else "backend"
        task_id = task.id if task is not None else owner
        try:
            if task is not None and task.status not in TERMINAL:
                continue
            if task is not None and db.query(AgentAction.id).filter(
                AgentAction.task_id == task.id, AgentAction.status.in_(["dispatched", "running", "unknown"]),
                ((AgentAction.workspace_id == identity) |
                 (AgentAction.workspace_id.is_(None) & AgentAction.target_node_id.is_(None) & (identity == "backend"))),
            ).first():
                continue
            if cancel_task_sessions(task_id, workspace_id=identity):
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
