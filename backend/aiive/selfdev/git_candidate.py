"""Build a publishable Git tree from the frozen files, without touching the task's index."""
from __future__ import annotations

import hashlib
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from aiive.project_paths import worker_subprocess_env
from aiive.task_runtime.worktree import run_git

PATCH_FILE = "github-candidate.patch"
MAX_PATCH_BYTES = 16 * 1024 * 1024


def read_frozen_patch(slot: Path, expected_digest: str) -> bytes | None:
    path = slot / PATCH_FILE
    if slot.resolve() != slot or path.resolve() != path:
        return None
    try:
        with path.open("rb") as stream:
            patch = stream.read(MAX_PATCH_BYTES + 1)
    except FileNotFoundError:
        return None
    if len(patch) <= MAX_PATCH_BYTES and hashlib.sha256(patch).hexdigest() == expected_digest:
        return patch
    return None


def build_patch(workspace: Path, frozen: Path, base: str, changed: list[str]) -> tuple[bytes, str]:
    git_dir = run_git(["rev-parse", "--absolute-git-dir"], workspace, check=True).stdout.strip()
    with tempfile.TemporaryDirectory() as temp:
        env = {**worker_subprocess_env(), "GIT_INDEX_FILE": str(Path(temp) / "index"), "GIT_LITERAL_PATHSPECS": "1"}

        def git(*args: str, data: bytes | None = None) -> bytes:
            return subprocess.run(
                ["git", "--git-dir", git_dir, "--work-tree", str(frozen), *args],
                cwd=frozen, env=env, input=data, capture_output=True, check=True, timeout=60,
            ).stdout

        git("read-tree", base)
        git("add", "-f", "-A", "--pathspec-from-file=-", "--pathspec-file-nul",
            data=("\0".join(changed) + "\0").encode())
        tree = git("write-tree").decode().strip()
        patch = git("-c", "diff.noprefix=false", "diff", "--cached", "--binary", "--full-index", "--no-renames",
                    "--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/", base)
        return patch, tree


def freeze_git_candidate(workspace: Path, frozen: Path, slot: Path, metadata: dict[str, Any],
                         changed: list[str]) -> dict[str, str]:
    base = metadata.get("source_commit")
    if not base:
        return {"error": "github_source_commit_unknown"}
    if not metadata.get("baseline_matches_source"):
        return {"error": "github_slot_baseline_diverged", "source_commit": base}
    patch, tree = build_patch(workspace, frozen, base, changed)
    if not patch:
        return {"error": "github_no_git_changes"}
    if len(patch) > MAX_PATCH_BYTES:
        return {"error": "github_patch_too_large"}
    with tempfile.NamedTemporaryFile(dir=slot, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(patch)
            stream.close()
            temporary.replace(slot / PATCH_FILE)
        finally:
            temporary.unlink(missing_ok=True)
    return {"source_commit": base, "tree": tree, "patch_sha256": hashlib.sha256(patch).hexdigest()}


class MergeConflict(Exception):
    """Raised when local worktree changes cannot be replayed onto the remote base."""

    def __init__(self, paths: list[str]):
        self.paths: list[str] = paths
        super().__init__(", ".join(paths))


def materialize_merged_tree(workspace: Path, head: str, remote_base: str,
                            changed: list[str], temp: Path) -> Path:
    """Materialize remote_base + local uncommitted changes into a temporary tree.

    Only a temporary index and temporary directory are written; the real worktree,
    real index and HEAD are never touched.
    """
    import shutil

    git_dir = run_git(["rev-parse", "--absolute-git-dir"], workspace, check=True).stdout.strip()
    target = temp / "merged"
    target.mkdir()
    env = {**worker_subprocess_env(), "GIT_INDEX_FILE": str(temp / "merge.index"),
           "GIT_LITERAL_PATHSPECS": "1"}

    def git(*args: str, cwd: Path = target, check: bool = True) -> subprocess.CompletedProcess[bytes]:
        result = subprocess.run(
            ["git", "--git-dir", git_dir, "--work-tree", str(target), *args],
            cwd=cwd, env=env, capture_output=True, check=False, timeout=60,
        )
        if check and result.returncode:
            raise RuntimeError(f"git {args[0]} failed")
        return result

    def blob(commit: str, path: str) -> bytes | None:
        result = subprocess.run(
            ["git", "--git-dir", git_dir, "cat-file", "blob", f"{commit}:{path}"],
            cwd=workspace, env=env, capture_output=True, check=False, timeout=60,
        )
        return result.stdout if result.returncode == 0 else None

    git("read-tree", remote_base)
    git("checkout-index", "--all", "--force")

    conflicts: list[str] = []
    for path in changed:
        ours_path = target / path
        local_path = workspace / path
        ours = ours_path.read_bytes() if ours_path.is_file() else None
        theirs = local_path.read_bytes() if local_path.is_file() else None
        base_bytes = blob(head, path)
        destination = target / path

        if theirs is None:
            if ours is not None and ours != base_bytes:
                conflicts.append(path)
            elif destination.exists():
                destination.unlink()
            continue
        if base_bytes is None:
            if ours is not None and ours != theirs:
                conflicts.append(path)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(theirs)
            if local_path.is_file():
                shutil.copymode(local_path, destination)
            continue
        if ours is None:
            if theirs != base_bytes:
                conflicts.append(path)
            continue
        if ours == theirs or theirs == base_bytes:
            continue
        if ours == base_bytes:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(theirs)
            if local_path.is_file():
                shutil.copymode(local_path, destination)
            continue
        if any(b"\0" in data for data in (ours, base_bytes, theirs)):
            conflicts.append(path)
            continue
        ours_file = temp / "ours"
        base_file = temp / "base"
        theirs_file = temp / "theirs"
        ours_file.write_bytes(ours)
        base_file.write_bytes(base_bytes)
        theirs_file.write_bytes(theirs)
        merged = subprocess.run(
            ["git", "merge-file", "-p", "-L", "remote", "-L", "base", "-L", "local",
             str(ours_file), str(base_file), str(theirs_file)],
            cwd=workspace, env=env, capture_output=True, check=False, timeout=60,
        )
        if merged.returncode:
            conflicts.append(path)
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(merged.stdout)
        if ours_path.is_file():
            shutil.copymode(ours_path, destination)
    if conflicts:
        raise MergeConflict(conflicts)
    return target
