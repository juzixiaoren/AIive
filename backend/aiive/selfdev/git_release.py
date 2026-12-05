"""Stage the exact fetched mainline commit, or export legacy slot drift for review."""
from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from aiive.project_paths import source_root
from aiive.selfdev.git_candidate import build_patch
from aiive.selfdev.workspace_delivery import stage_snapshot
from aiive.supervisor.slot_manager import SlotManager, tree_fingerprint
from aiive.task_runtime.workspace import changes, checkout_source_files, inventory
from aiive.task_runtime.worktree import run_git


@contextmanager
def source_checkout(repo: Path, commit: str) -> Generator[Path, None, None]:
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("full_commit_sha_required")
    with tempfile.TemporaryDirectory() as temp:
        checkout = Path(temp) / "source"
        run_git(["worktree", "add", "--detach", "--no-checkout", str(checkout), commit], repo, check=True)
        try:
            checkout_source_files(checkout)
            yield checkout
        finally:
            run_git(["worktree", "remove", "--force", str(checkout)], repo, check=True)


def export_baseline(repo: Path, commit: str, output: Path) -> dict[str, Any]:
    active = SlotManager().active_app_root()
    if not (active / "backend/aiive/main.py").is_file():
        raise ValueError("active_slot_source_missing")
    with source_checkout(repo, commit) as checkout:
        deployed = inventory(active)
        paths = changes(active, {"files": inventory(checkout, git=True)}, deployed)
        if paths:
            patch, _ = build_patch(checkout, active, commit, paths)
            if inventory(active) != deployed:
                raise ValueError("active_slot_changed_during_export")
            if patch:
                with output.open("xb") as stream:
                    stream.write(patch)
            else:
                paths = []
    return {"ok": True, "source_commit": commit, "changed_files": paths, "patch": str(output) if paths else None}


def stage_release(repo: Path, commit: str, *, promote: bool = False) -> dict[str, Any]:
    branch = os.environ.get("AIIVE_GITHUB_BASE_BRANCH", "main")
    listing = run_git(["ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{branch}"], repo, check=True)
    tip = listing.stdout.split()[0]
    if tip != commit:
        return {"ok": False, "error": "target_branch_tip_changed", "current_commit": tip}
    if run_git(["cat-file", "-e", f"{commit}^{{commit}}"], repo, check=False).returncode:
        run_git(["fetch", "--no-tags", "origin", commit], repo, check=True)
    manager = SlotManager()
    manager.ensure_initialized(repo)
    slot = manager.get_active_slot()
    active = manager.base_dir / slot / "app"
    run_id = str(uuid4())
    with source_checkout(repo, commit) as checkout:
        metadata = {"git": True, "deployment": {"active_slot": slot, "active_fingerprint": tree_fingerprint(active)},
                    "files": inventory(active)}
        result = stage_snapshot(checkout, task_id="", run_id=run_id, metadata=metadata, source_commit=commit)
    if promote and result.get("ok"):
        from aiive.supervisor.client import supervisor_client_from_settings
        from aiive.supervisor.release_manager import ReleaseManager

        released = ReleaseManager(client=supervisor_client_from_settings()).promote(expected_run_id=run_id)
        result.update(promotion=released, ok=released["ok"])
    return {**result, "source_commit": commit}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    stage = commands.add_parser("stage")
    stage.add_argument("commit")
    stage.add_argument("--promote", action="store_true")
    export = commands.add_parser("export-baseline")
    export.add_argument("commit")
    export.add_argument("output", type=Path)
    args = parser.parse_args()
    result = (export_baseline(source_root(), args.commit, args.output) if args.command == "export-baseline"
              else stage_release(source_root(), args.commit, promote=args.promote))
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
