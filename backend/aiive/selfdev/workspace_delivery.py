from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from aiive.selfdev.repair_guard import CandidateSlotGuard, default_repair_lock
from aiive.supervisor.slot_manager import create_version_manifest, tree_fingerprint
from aiive.task_runtime.workspace import changes, copy_files, inventory, read_metadata, snapshot_hash
from aiive.task_runtime.worktree import run_git
from aiive.tools.shell_sessions import task_has_live_sessions


def deliver_workspace(workspace: Path, *, task_id: str, run_id: str, files: list[str] | None = None,
                      allow_network: bool = False) -> dict[str, Any]:
    """Validate a frozen copy of the task's cumulative changes under the existing release lock."""
    from aiive.tools.shell_isolation import isolation_error

    if error := isolation_error(str(workspace), network=allow_network):
        return {"ok": False, "error_type": "execution_resource_missing", "error": error}
    metadata = read_metadata(workspace)
    if task_has_live_sessions(task_id, workspace_id=metadata.get("workspace_id") or "backend"):
        return {"ok": False, "error": "wait_for_workspace_shell_sessions"}
    return stage_snapshot(workspace, task_id=task_id, run_id=run_id, metadata=metadata, files=files,
                          isolated_network=allow_network)


def stage_snapshot(workspace: Path, *, task_id: str, run_id: str, metadata: dict[str, Any],
                   files: list[str] | None = None, source_commit: str | None = None,
                   isolated_network: bool | None = None) -> dict[str, Any]:
    from aiive.eval.gate import evaluate_promotion_gate
    from aiive.selfdev.targeted_test_runner import TargetedTestRunner

    before = inventory(workspace, git=metadata["git"])
    workspace_hash = snapshot_hash(before)
    changed = changes(workspace, metadata, before)
    if not changed and not source_commit:
        return {"ok": False, "error": "workspace_has_no_changes"}
    guard = CandidateSlotGuard()
    manager = guard.manager
    lock = default_repair_lock(manager)
    handle = lock.acquire(run_id=run_id)
    if handle is None:
        return {"ok": False, "error": "concurrent_repair_in_progress"}
    try:
        active = manager.get_active_slot()
        baseline = metadata["deployment"]
        if not baseline or baseline != {
            "active_slot": active, "active_fingerprint": tree_fingerprint(manager.active_app_root()),
        }:
            return {"ok": False, "error": "workspace_deployment_baseline_changed"}
        candidate = guard.candidate_slot()
        if candidate is None or not manager.has_local_slot_paths(candidate.name):
            return {"ok": False, "error": "invalid_inactive_slot_path"}
        target = candidate.root / "app"
        candidate.root.mkdir(parents=True, exist_ok=True)
        verification_files = sorted(set(changed) | set(files or []))
        # Verify the candidate bytes; no generated dependencies or git metadata are deployed.
        with tempfile.TemporaryDirectory(prefix="candidate-", dir=candidate.root) as staging:
            staged = Path(staging) / "app"
            staged.mkdir()
            copy_files(workspace, staged, list(before))
            if inventory(staged) != before:
                return {"ok": False, "error": "workspace_changed_during_copy"}
            github = None
            if not source_commit and os.environ.get("AIIVE_GITHUB_PUBLISHER_URL"):
                from aiive.selfdev.git_candidate import freeze_git_candidate

                try:
                    github = freeze_git_candidate(workspace, staged, candidate.root, metadata, changed)
                except (OSError, subprocess.SubprocessError):
                    github = {"error": "github_patch_creation_failed"}
            fingerprint = tree_fingerprint(staged)
            if fingerprint is None:
                return {"ok": False, "error": "candidate_fingerprint_unavailable"}
            if guard.manager.get_active_slot() != active:
                return {"ok": False, "error": "workspace_deployment_baseline_changed"}
            guard.mark_not_promotable(candidate.name, reason="workspace_validation_in_progress", run_id=run_id)
            if target.exists():
                shutil.rmtree(target)
            staged.replace(target)
        with tempfile.TemporaryDirectory(prefix="aiive-workspace-validation-") as scratch:
            verification_root = Path(scratch) / "app" if isolated_network is not None else target
            if isolated_network is not None:
                verification_root.mkdir()
                copy_files(target, verification_root, list(before))
            report = TargetedTestRunner(
                repo_root=verification_root, isolated_network=isolated_network,
            ).run_for_changed_files(verification_files)
            gate = None
            if report.get("ok"):
                if isolated_network is None:
                    gate = evaluate_promotion_gate(candidate.root)
                elif tree_fingerprint(verification_root) == fingerprint:
                    gate = evaluate_promotion_gate(verification_root.parent, isolate_candidate=True)
                    if tree_fingerprint(verification_root) != fingerprint:
                        gate = None
        report = {**report, "workspace_hash": workspace_hash}
        output: dict[str, Any] = {"candidate_root": str(target), "candidate_slot": candidate.name, "run_id": run_id,
                  "changed_files": changed, "workspace_hash": workspace_hash, "targeted_test_report": report}
        if not report.get("ok"):
            if metadata.get("base_commit"):
                diff = run_git(["diff", "--no-ext-diff", metadata["base_commit"], "--", *changed], workspace, check=False)
                if diff.returncode == 0:
                    output["git_diff"] = diff.stdout[:8000]
                    output["git_diff_truncated"] = len(diff.stdout) > 8000
            reason = ("targeted_validation_deferred" if report.get("status") == "deferred"
                      else "targeted_tests_failed")
            guard.mark_not_promotable(candidate.name, reason=reason, run_id=run_id)
            return {**output, "ok": False, "error": reason}
        if gate is None:
            return {**output, "ok": False, "error": "candidate_changed_during_validation"}
        output["gate"] = gate.to_summary()
        if not gate.ok:
            guard.mark_not_promotable(candidate.name, reason="safety_gate_failed", run_id=run_id)
            return {**output, "ok": False, "error": "safety_gate_failed"}
        if (tree_fingerprint(target) != fingerprint or manager.get_active_slot() != active
                or tree_fingerprint(manager.active_app_root()) != baseline["active_fingerprint"]):
            return {**output, "ok": False, "error": "candidate_or_baseline_changed_during_validation"}
        from aiive.prompts.registry import PromptRegistry

        prompts = PromptRegistry(target / "backend" / "aiive" / "prompts")
        manifest = create_version_manifest(candidate.name)
        manifest["prompt_catalog_sha256"] = prompts.catalog_sha256
        manifest["stable_contract_audit_ref"] = prompts.render("agent.stable_contract").audit_ref
        manifest.update(source_snapshot=True, workspace_hash=workspace_hash)
        if source_commit:
            manifest["source_commit"] = source_commit
        else:
            manifest.update(workspace_task_id=task_id, workspace_action_id=run_id)
        if github is not None:
            manifest["github_candidate"] = github
            output["github_candidate"] = github
        from aiive.supervisor.control import write_json_atomic

        write_json_atomic(candidate.root / "version_manifest.json", manifest)
        guard.mark_promotable(candidate.name, run_id=run_id, fingerprint=fingerprint, gate_ok=True,
                              workspace_task_id=task_id, workspace_hash=workspace_hash, source_commit=source_commit)
        return {**output, "ok": True, "status": "tests_passed", "fingerprint": fingerprint}
    finally:
        lock.release(handle)
