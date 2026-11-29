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
