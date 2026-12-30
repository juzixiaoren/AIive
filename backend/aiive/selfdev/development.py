"""Reconcile a dedicated development checkout with the version actually launched.

Startup and successful task integration advance the managed branch under the
same lock. Tasks edit their own Git worktrees.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from filelock import FileLock, Timeout

from aiive.project_paths import checkout_identity, runtime_root, source_root, worker_subprocess_env
from aiive.selfdev.git_candidate import MergeConflict, build_patch, merge_tree
from aiive.source_snapshot import excluded_source_path
from aiive.supervisor.control import write_json_atomic
from aiive.task_runtime.worktree import GIT_TIMEOUT_SECONDS, run_git

logger = logging.getLogger(__name__)
_SHA = re.compile(r"[0-9a-f]{40}")


def managed_branch() -> str:
    return os.environ.get("AIIVE_MANAGED_SOURCE_BRANCH", "")


def _read(name: str) -> dict[str, Any]:
    try:
        data = json.loads((runtime_root() / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _git(root: Path, *args: str) -> str:
    return run_git(["-c", "core.hooksPath=/dev/null", *args], root, check=True).stdout.rstrip("\n")


def _resolve(root: Path, ref: str) -> str | None:
    result = run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], root, check=False)
    sha = result.stdout.strip()
    return sha if not result.returncode and _SHA.fullmatch(sha) else None


def _fetch_main(root: Path) -> dict[str, Any]:
    branch = os.getenv("AIIVE_GITHUB_BASE_BRANCH", "main")
    _git(root, "check-ref-format", f"refs/heads/{branch}")
    ref = f"refs/remotes/origin/{branch}"
    try:
        result = run_git(["-c", "credential.interactive=false", "-c", "core.hooksPath=/dev/null",
                          "fetch", "--no-tags", "--no-recurse-submodules", "origin",
                          f"+refs/heads/{branch}:{ref}"], root, check=False)
        fresh = result.returncode == 0
    except subprocess.TimeoutExpired:
        fresh = False
    return {"branch": branch, "head": _resolve(root, ref), "fetch_ok": fresh,
            "checked_at": datetime.now(timezone.utc).isoformat()}


def refresh_main() -> None:
    """Observe a new main tip without changing any tracked file."""
    if not managed_branch():
        return
    try:
        with FileLock(str(runtime_root() / "development.lock"), timeout=0):
            write_json_atomic(runtime_root() / "main-tip.json", _fetch_main(source_root()))
    except (OSError, subprocess.SubprocessError, Timeout) as error:
        logger.warning("Main reference refresh unavailable: %s", type(error).__name__)


def _deployed_files(app: Path) -> dict[str, str]:
    from aiive.task_runtime.workspace import source_files

    files: dict[str, str] = {}
    for name in source_files(app):
        path = app / name
        data = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
        files[name] = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
    return files


def _matches(root: Path, commit: str, deployed: dict[str, str]) -> bool:
    files = {}
    for entry in _git(root, "ls-tree", "-rz", commit).split("\0"):
        if entry:
            meta, name = entry.split("\t", 1)
            if not excluded_source_path(PurePosixPath(name)):
                files[name] = meta.split()[-1]
    # Older Dockerfiles omitted this non-executable project guidance.
    if "AGENTS.md" not in deployed:
        files.pop("AGENTS.md", None)
    return bool(deployed) and files == deployed


def _snapshot(root: Path, head: str, message: str = "Development before deployment update") -> str:
    tracked = _git(root, "diff", "--no-renames", "--name-only", "-z", head)
    others = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    paths = [p for p in (tracked + others).split("\0") if p]
    if not paths:
        return head
    if any(excluded_source_path(PurePosixPath(p)) for p in paths):
        raise ValueError("excluded_local_changes")
    _, tree = build_patch(root, root, head, paths)
    snapshot = _git(root, "-c", "user.name=AIive", "-c", "user.email=aiive@localhost",
                    "commit-tree", tree, "-p", head, "-m", message)
    return snapshot


def _install(root: Path, branch: str, head: str, target: str, snapshot: str, merged: str) -> None:
    # Two-tree checkout with a disposable index refuses overwrites of unrelated
    # or concurrently modified files. Never stash, clean, or hard-reset /source.
    with tempfile.TemporaryDirectory() as directory:
        env = {**worker_subprocess_env(), "GIT_INDEX_FILE": str(Path(directory) / "index")}

        def index(*args: str) -> None:
            subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=root, env=env,
                           capture_output=True, check=True, timeout=GIT_TIMEOUT_SECONDS)

        index("read-tree", snapshot)
        index("update-index", "--refresh")
        if _git(root, "symbolic-ref", "HEAD") != f"refs/heads/{branch}" or _resolve(root, "HEAD") != head:
            raise ValueError("checkout_changed")
        _git(root, "diff", "--cached", "--quiet", head)
        index("read-tree", "-m", "-u", snapshot, merged)
        try:
            _git(root, "read-tree", target)
            _git(root, "update-ref", f"refs/heads/{branch}", target, head)
        except (OSError, subprocess.SubprocessError):
            _git(root, "read-tree", head)
            index("read-tree", "-m", "-u", merged, snapshot)
            raise


def _ancestor(root: Path, older: str, newer: str) -> bool:
    return run_git(["merge-base", "--is-ancestor", older, newer], root, check=False).returncode == 0


def _advance(root: Path, branch: str, target: str, state: dict[str, Any], previous: str | None) -> None:
    checkout = checkout_identity(root)
    if checkout.get("branch") != branch or Path(_git(root, "rev-parse", "--show-toplevel")).resolve() != root:
        state["status"] = "unmanaged_branch"
        return
    head = checkout["head"]
    if head == target or (previous == target and _ancestor(root, target, head)):
        state["status"] = "aligned"
        return
    # Local commits are part of development too. Only carry them forward
    # from a previously verified baseline, never from an unrelated branch.
    fast_forward = _ancestor(root, head, target)
    if not fast_forward and not (previous and _ancestor(root, previous, head)
                                 and _ancestor(root, previous, target)):
        state["status"] = "non_fast_forward"
        return
    if run_git(["diff", "--cached", "--quiet", head], root, check=False).returncode:
        state["status"] = "index_in_use"
        return
    git_dir = Path(_git(root, "rev-parse", "--absolute-git-dir"))
    if any((git_dir / p).exists() for p in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "rebase-apply", "rebase-merge", "index.lock")):
        state["status"] = "git_operation_in_progress"
        return
    snapshot = _snapshot(root, head)
    merged = target
    if snapshot != head or not fast_forward:
        state["backup"] = f"refs/aiive/backups/{snapshot}"
        _git(root, "update-ref", state["backup"], snapshot)
        merged = merge_tree(root, target, snapshot)
    if not fast_forward and head != previous:
        # Carry accepted commits forward, keeping old uncommitted drafts out of
        # the new baseline. A squash merge upstream may already contain them.
        committed = merged if snapshot == head else merge_tree(root, target, head)
        if committed != _git(root, "rev-parse", f"{target}^{{tree}}"):
            target = _git(root, "-c", "user.name=AIive", "-c", "user.email=aiive@localhost",
                          "commit-tree", committed, "-p", target, "-p", head, "-m", "Carry accepted local development")
    _install(root, branch, head, target, snapshot, merged)
    state["status"] = "aligned"


def reconcile_launch(app: Path, declared: str) -> str:
    """Use slot bytes, not the newest origin commit, to identify the live build."""
    if not managed_branch():
        return declared
    state: dict[str, Any] = {"status": "unverified_release", "deployed": None}
    root = source_root()
    try:
        with FileLock(str(runtime_root() / "development.lock"), timeout=GIT_TIMEOUT_SECONDS):
            try:
                old = _read("development.json")
                previous = old.get("deployed") if old.get("status") == "aligned" else old.get("baseline")
                state["baseline"] = previous
                cached = _read("main-tip.json").get("head")
                tip = _fetch_main(root)
                write_json_atomic(runtime_root() / "main-tip.json", tip)
                pin = declared or os.environ.get("AIIVE_DEPLOY_COMMIT", "")
                candidates = [pin] if pin else [tip["head"], cached, old.get("deployed"), _resolve(root, "HEAD")]
                files = _deployed_files(app)
                for sha in dict.fromkeys(candidates):
                    if not sha or not _SHA.fullmatch(sha):
                        continue
                    if not _resolve(root, sha) and pin:
                        _git(root, "-c", "credential.interactive=false", "fetch", "--no-tags", "origin", sha)
                    if _resolve(root, sha) and _matches(root, sha, files):
                        state["deployed"] = sha
                        _advance(root, managed_branch(), sha, state, previous)
                        if state["status"] == "aligned":
                            state["baseline"] = sha
                        break
            except MergeConflict as conflict:
                state.update(status="conflict", conflicts=conflict.paths)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                state.update(status="sync_failed", failure=type(error).__name__)
            write_json_atomic(runtime_root() / "development.json", state)
    except (OSError, Timeout):
        logger.warning("Development state unavailable")
    if state["status"] != "aligned":
        logger.warning("Development checkout preserved: %s", state["status"])
    return state.get("deployed") or ""


def remember_pr(result: dict[str, Any]) -> None:
    if not managed_branch() or not result.get("ok"):
        return
    try:
        write_json_atomic(runtime_root() / "development-pr.json", {
            k: result[k] for k in ("head", "number", "state", "ci", "merge_commit") if k in result
        })
    except OSError:
        logger.warning("Unable to record development PR metadata")


def development_status(workspace: dict[str, Any] | None = None) -> dict[str, Any]:
    if not managed_branch():
        return {}
    root = source_root()
    state = _read("development.json")
    checkout = checkout_identity(root)
    tip = _read("main-tip.json")
    deployed = os.getenv("AIIVE_LOADED_SOURCE_COMMIT")
    if not deployed or state.get("deployed") != deployed:
        state["status"] = "unverified_release"
    else:
        head = checkout.get("head")
        try:
            if state.get("status") == "aligned":
                if not head or checkout.get("branch") != managed_branch() or not _ancestor(root, deployed, head):
                    state["status"] = "checkout_changed"
                elif head != deployed:
                    state["local_commits"] = int(_git(root, "rev-list", "--count", f"{deployed}..{head}"))
            if tip.get("head") and tip["head"] != deployed:
                counts = _git(root, "rev-list", "--left-right", "--count", f"{deployed}...{tip['head']}")
                state["deployment_only"], state["main_only"] = map(int, counts.split())
        except (OSError, ValueError, subprocess.SubprocessError):
            state["status"] = "comparison_unavailable"
    state.update(checkout=checkout, main=tip, last_pr=_read("development-pr.json"),
                 main_matches_deployed=(tip["head"] == deployed if deployed and tip.get("head") else None))
    if workspace:
        task_root = Path(workspace["path"])
        task_head = checkout_identity(task_root)
        state.update(integration=checkout, checkout=task_head, workspace=workspace)
        if task_head.get("branch") != workspace["branch"]:
            state["status"] = "workspace_branch_changed"
        elif workspace["deployed"] != deployed:
            state["deployment_changed_since_start"] = True
    return state


def source_changes(root: Path, base: str) -> list[str]:
    """Working tree vs commit, including local commits, staged edits and untracked files."""
    tracked = _git(root, "diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", base, "--")
    others = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    return list(dict.fromkeys(
        name for name in (tracked + others).split("\0")
        if name and not excluded_source_path(PurePosixPath(name))
    ))


def _fingerprint(path: Path) -> str:
    # A directory may replace a deleted tracked file. Never follow a new symlink.
    if path.parent.resolve() != path.parent:
        return "absent"
    try:
        mode = path.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    if stat.S_ISLNK(mode):
        return "link:" + hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
    if not stat.S_ISREG(mode):
        return "absent"
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return f"{mode & stat.S_IXUSR}:{digest}"


def _paths(root: Path, state: dict[str, Any]) -> list[str]:
    checkout = state["checkout"]
    if checkout["state"] == "clean" and checkout["head"] == state["deployed"]:
        return []
    return source_changes(root, state["deployed"])


def development_baseline(workspace: dict[str, Any] | None = None) -> dict[str, Any]:
    """Persist only fingerprints of existing differences, never source text or a second Git index."""
    state = development_status(workspace) if workspace else development_status()
    if state.get("status") != "aligned":
        return {}
    root = Path(workspace["path"]) if workspace else source_root()
    try:
        prior = {name: _fingerprint(root / name) for name in _paths(root, state)}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        logger.warning("Development baseline unavailable: %s", type(exc).__name__)
        return {}
    return {"deployed": state["deployed"], "prior": prior}


def publication_edits(
    pending: dict[str, str | None], before: dict[str, Any], after: dict[str, Any],
) -> dict[str, str | None]:
    """Record changes during this task's local write, ignoring changes between its actions."""
    if not before or not after or before["deployed"] != after["deployed"]:
        return pending
    old, new = before["prior"], after["prior"]
    edits = dict(pending)
    for name in old.keys() | new.keys():
        if old.get(name) == new.get(name):
            continue
        edits.setdefault(name, old.get(name))
        if edits[name] == new.get(name):
            del edits[name]
    return edits


def task_changes(
    baseline: dict[str, Any], state: dict[str, Any], *, path_budget: int | None = None,
) -> dict[str, Any]:
    """Compare net changes over time. Other writers can participate in a shared checkout."""
    from aiive.tools.page_limits import WORKER_CONTEXT_PAGE_CHARS

    if not baseline or state.get("status") != "aligned":
        return {"status": "unavailable"}
    if baseline["deployed"] != state["deployed"]:
        return {"status": "deployment_changed"}
    workspace = state.get("workspace")
    root = Path(workspace["path"]) if workspace else source_root()
    prior = baseline["prior"]
    groups: dict[str, list[str]] = {"introduced": [], "continued": [], "restored": [], "inherited": []}
    try:
        current = set(_paths(root, state))
        for name in sorted(current | prior.keys()):
            if name not in current:
                kind = "restored"
            elif name not in prior:
                kind = "introduced"
            elif _fingerprint(root / name) != prior[name]:
                kind = "continued"
            else:
                kind = "inherited"
            groups[kind].append(name)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"status": "unavailable"}
    # Show changed paths first, preserving complete names and counts for large trees.
    budget = WORKER_CONTEXT_PAGE_CHARS if path_budget is None else path_budget
    files: dict[str, list[str]] = {}
    counts = {kind: len(paths) for kind, paths in groups.items()}
    for kind, paths in groups.items():
        files[kind] = []
        for name in paths:
            cost = len(json.dumps(name, ensure_ascii=False)) + 1
            if cost > budget:
                break
            files[kind].append(name)
            budget -= cost
    return {"status": "available", "deployed": state["deployed"], "counts": counts, "files": files}


def workspace_tree(workspace: dict[str, Any]) -> str:
    root = Path(workspace["path"])
    base = workspace["base"]
    return build_patch(root, root, base, source_changes(root, base))[1]


def validate_checkout(root: Path, workspace: dict[str, Any]) -> str:
    """A worktree can outlive a process, but must still be on its task branch."""
    if _git(root, "symbolic-ref", "HEAD") != f"refs/heads/{workspace['branch']}":
        raise ValueError("workspace_branch_changed")
    head = _git(root, "rev-parse", "HEAD")
    if not _ancestor(root, workspace["base"], head):
        raise ValueError("workspace_base_changed")
    return head


def integrate(workspace: dict[str, Any], task_id: str, published_tree: str = "") -> dict[str, str]:
    """Commit the task checkout, then atomically advance the verified development branch."""
    root = source_root()
    path = Path(workspace["path"])
    with FileLock(str(runtime_root() / "development.lock"), timeout=GIT_TIMEOUT_SECONDS):
        head = validate_checkout(path, workspace)
        state = development_status()
        if state.get("status") != "aligned":
            raise ValueError("development_baseline_unverified")
        current = state["checkout"]["head"]
        # Do not overwrite a partially staged change or an in-progress merge.
        git_dir = Path(_git(path, "rev-parse", "--absolute-git-dir"))
        if any((git_dir / name).exists() for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "rebase-apply", "rebase-merge")):
            raise ValueError("workspace_git_operation_pending")
        commit = _snapshot(path, head, f"AIive task {task_id}")
        tree = _git(path, "rev-parse", f"{commit}^{{tree}}")
        if published_tree and tree != published_tree:
            raise ValueError("github_changes_after_publication")
        if commit != head:
            if _git(path, "write-tree") not in {tree, _git(path, "rev-parse", f"{head}^{{tree}}")}:
                raise ValueError("workspace_partially_staged")
            _git(path, "update-ref", f"refs/heads/{workspace['branch']}", commit, head)
            _git(path, "read-tree", commit)
        if checkout_identity(path).get("state") != "clean":
            raise ValueError("workspace_changed_during_integration")
        if not _ancestor(root, commit, current):
            if state["checkout"]["state"] != "clean":
                raise ValueError("integration_checkout_has_local_edits")
            target = commit
            if current != workspace["base"]:
                merged = merge_tree(root, current, commit)
                target = _git(root, "-c", "user.name=AIive", "-c", "user.email=aiive@localhost",
                              "commit-tree", merged, "-p", current, "-p", commit, "-m", f"Integrate AIive task {task_id}")
            _install(root, managed_branch(), current, target, current, target)
            current = target
        return {"commit": commit, "integrated": current}
