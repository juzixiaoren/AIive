from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest
import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient

from aiive.selfdev.git_candidate import PATCH_FILE, build_patch, freeze_git_candidate
from aiive.selfdev.github_publisher import app, candidate, commit_candidate
from aiive.selfdev.git_release import export_baseline, stage_release
from aiive.task_runtime.workspace import create_workspace


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                                    *args], cwd=repo, encoding="utf-8").strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    from aiive.config import settings

    monkeypatch.setattr(settings, "aiive_data_dir", str(tmp_path / "data"))
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-b", "main")
    git(source, "config", "core.autocrlf", "false")
    for name in ("backend/aiive/main.py", "delete.txt", "existing.txt", ".env"):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"original\n")
    git(source, "add", "-f", ".")
    git(source, "commit", "-m", "original")
    monkeypatch.setenv("AIIVE_SLOTS_ROOT", str(tmp_path / "slots"))
    monkeypatch.setenv("AIIVE_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("AIIVE_DATA_DIR", str(tmp_path / "data"))
    return source


def test_publish_retry_update_and_concurrent_developer(repo, tmp_path):
    remote = tmp_path / "remote.git"
    git(repo, "clone", "--bare", str(repo), str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    base = git(repo, "rev-parse", "HEAD")
    frozen = tmp_path / "frozen"
    shutil.copytree(repo, frozen, ignore=shutil.ignore_patterns(".git", ".env"))
    changed = ["delete.txt", "existing.txt", "新文件.bin"]
    (frozen / changed[0]).unlink()
    (frozen / changed[1]).write_bytes(b"worker\n")
    (frozen / changed[2]).write_bytes(b"\x00\xff")
    patch, tree = build_patch(repo, frozen, base, changed)
    (repo / "human.txt").write_text("human\n", encoding="utf-8")
    git(repo, "add", "human.txt")
    git(repo, "commit", "-m", "developer change")
    git(repo, "push", "origin", "main")
    branch = "aiive/task-abc"

    def publish(patch, tree, expected=None):
        return commit_candidate(str(remote), "main", branch, base, tree, patch, "", expected)

    first = publish(patch, tree)
    assert publish(patch, tree) == first
    assert git(remote, "rev-parse", first + "^") == base
    assert git(remote, "rev-parse", first + ":.env") == git(repo, "rev-parse", base + ":.env")
    (frozen / changed[1]).write_bytes(b"fixed\n")
    patch, tree = build_patch(repo, frozen, base, changed)
    with pytest.raises(HTTPException, match="task_branch_head_changed"):
        publish(patch, tree)
    fixed = publish(patch, tree, first)
    assert git(remote, "rev-parse", fixed + "^") == first
    git(repo, "fetch", "origin", branch)
    git(repo, "merge", "--no-edit", "FETCH_HEAD")
    assert (repo / "human.txt").exists() and (repo / changed[2]).read_bytes() == b"\x00\xff"
    assert (repo / changed[1]).read_bytes().strip() == b"fixed" and not (repo / changed[0]).exists()
    git(repo, "push", "origin", f"HEAD:refs/heads/{branch}")
    with pytest.raises(HTTPException, match="task_branch_modified_externally"):
        publish(patch, tree, fixed)


def test_legacy_slot_drift_is_separate_from_task(repo, tmp_path):
    workspace, clean = create_workspace("clean", repo, selfdev=True)
    assert clean["baseline_matches_source"] and clean["source_commit"] == git(repo, "rev-parse", "HEAD")
    active = tmp_path / "slots/A/app"
    (active / "legacy.txt").write_text("existing deployed change", encoding="utf-8")
    workspace, divergent = create_workspace("drift", repo, selfdev=True)
    assert not divergent["baseline_matches_source"]
    assert freeze_git_candidate(workspace, active, active.parent, divergent, ["x"])["error"] == "github_slot_baseline_diverged"
    output = tmp_path / "legacy.patch"
    exported = export_baseline(repo, clean["source_commit"], output)
    assert exported["changed_files"] == ["legacy.txt"]
    assert b"existing deployed change" in output.read_bytes()
    with pytest.raises(FileExistsError):
        export_baseline(repo, clean["source_commit"], output)


def test_candidate_identity_and_digest(repo, tmp_path, monkeypatch):
    digest = "a" * 64
    slot = tmp_path / "slots/B"
    slot.mkdir(parents=True)
    patch = b"verified"
    info = {"source_commit": "b" * 40, "tree": "c" * 40, "patch_sha256": hashlib.sha256(patch).hexdigest()}
    common = {"workspace_task_id": "abc", "workspace_hash": digest}
    (slot / "version_manifest.json").write_text(json.dumps({**common, "workspace_action_id": "r", "github_candidate": info}))
    (slot / "candidate_state.json").write_text(json.dumps({**common, "run_id": "r", "gate_ok": True, "promotable": True}))
    (slot / PATCH_FILE).write_bytes(patch)
    assert candidate("abc", digest) == (info["source_commit"], info["tree"], patch)
    for task, value in [("other", digest), ("abc", "d" * 64)]:
        with pytest.raises(HTTPException, match="validated_github_candidate_required"):
            candidate(task, value)
    (slot / PATCH_FILE).write_bytes(b"replaced")
    with pytest.raises(HTTPException, match="validated_github_candidate_required"):
        candidate("abc", digest)
    monkeypatch.setenv("AIIVE_GITHUB_PUBLISHER_SECRET", "test")
    assert TestClient(app).post("/tasks/abc/pr", json={"workspace_hash": digest}).status_code == 403


def test_git_normalized_line_endings_do_not_require_migration(repo, monkeypatch):
    git(repo, "config", "core.autocrlf", "true")
    (repo / "existing.txt").write_bytes(b"original\n")
    monkeypatch.setenv("AIIVE_GITHUB_PUBLISHER_URL", "http://publisher")
    _, metadata = create_workspace("normalized", repo, selfdev=True)
    assert metadata["baseline_matches_source"] is True


def test_release_requires_current_target_sha(repo, tmp_path):
    remote = tmp_path / "remote.git"
    git(repo, "clone", "--bare", str(repo), str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    assert stage_release(repo, "e" * 40) == {"ok": False, "error": "target_branch_tip_changed",
                                             "current_commit": git(repo, "rev-parse", "HEAD")}
    assert not (tmp_path / "slots").exists()


def test_release_uses_exact_fetched_commit_and_preserves_running_slot(repo, tmp_path, monkeypatch):
    from aiive.eval import gate
    from aiive.selfdev.targeted_test_runner import TargetedTestRunner
    from aiive.supervisor.slot_manager import SlotManager, candidate_promotion_block

    prompts = Path("backend/aiive/prompts")
    shutil.copytree(prompts, repo / prompts, ignore=shutil.ignore_patterns("__pycache__"))
    git(repo, "add", ".")
    git(repo, "commit", "-m", "prompt registry")
    manager = SlotManager()
    manager.ensure_initialized(repo)
    (repo / "existing.txt").write_text("merged from PR\n")
    git(repo, "commit", "-am", "merge result")
    remote = tmp_path / "remote.git"
    git(repo, "clone", "--bare", str(repo), str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    sha = git(repo, "rev-parse", "HEAD")
    (repo / "existing.txt").write_text("local unrelated work\n")
    verified = []

    def verify(self, paths):
        verified.extend(paths)
        return {"ok": True}

    class Gate:
        ok = True

        def to_summary(self):
            return {"ok": True}

    monkeypatch.setattr(TargetedTestRunner, "run_for_changed_files", verify)
    monkeypatch.setattr(gate, "evaluate_promotion_gate", lambda root: Gate())
    monkeypatch.setenv("AIIVE_GITHUB_PUBLISHER_URL", "http://publisher")
    result = stage_release(repo, sha)
    assert result["ok"] and verified == ["existing.txt"]
    assert manager.get_active_slot() == "A" and (manager.active_app_root() / "existing.txt").read_text() == "original\n"
    slot = manager.base_dir / "B"
    assert (slot / "app/existing.txt").read_text() == "merged from PR\n" and not (slot / "app/.env").exists()
    assert manager.read_manifest(slot)["source_commit"] == sha
    assert candidate_promotion_block(slot) is None


def test_publisher_http_pr_and_ci_receipts(monkeypatch):
    from aiive.selfdev import github_publisher as publisher

    head = "a" * 40
    pr = {"number": 7, "head": {"sha": head}, "state": "open", "merged_at": None}
    opened = []
    def github(req):
        path = req.url.path
        if path.endswith("/pulls") and req.method == "GET":
            assert req.url.params["head"] == "owner:aiive/task-abc"
            return httpx.Response(200, json=opened)
        if path.endswith("/pulls") and req.method == "POST":
            assert json.loads(req.content)["draft"] is True
            opened.append(pr)
            return httpx.Response(201, json=pr)
        if path.endswith(f"/{head}/check-runs"):
            return httpx.Response(200, json={"total_count": 1, "check_runs": [{
                "id": 5, "name": "pytest", "status": "completed", "conclusion": "failure",
                "output": {"annotations_count": 1}}]})
        if path.endswith("/5/annotations"):
            return httpx.Response(200, json=[{"path": "tests/demo.py", "start_line": 2, "message": "assert 1 == 2"}])
        raise AssertionError(path)

    client = httpx.Client
    monkeypatch.setattr(publisher.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(github), **kwargs))
    monkeypatch.setattr(publisher, "installation_token", lambda repo: "fixture")
    monkeypatch.setattr(publisher, "candidate", lambda *args: ("b" * 40, "c" * 40, b"patch"))
    monkeypatch.setattr(publisher, "commit_candidate", lambda *args: head)
    monkeypatch.setenv("AIIVE_GITHUB_REPOSITORY", "owner/project")
    request = publisher.PublishRequest(workspace_hash="1" * 64)
    first = publisher.github_request("abc", request)
    assert publisher.github_request("abc", request) == first and len(opened) == 1
    result = publisher.github_request("abc")
    assert result["ci"] == "failed" and result["failure_annotations"][0]["line"] == 2
    assert first["url"] == "https://github.com/owner/project/pull/7"
    pr["state"] = "closed"
    with pytest.raises(HTTPException, match="task_pull_request_closed"):
        publisher.github_request("abc", request)


def test_finish_waits_for_ci_of_the_published_workspace(repo):
    from datetime import timedelta
    from aiive.db.models import AgentTask
    from aiive.task_runtime.repository import utcnow
    from aiive.task_runtime.runtime import PersistentTaskRuntime
    from aiive.task_runtime.schemas import ActionProposal
    from aiive.task_runtime.workspace import inventory, snapshot_hash

    workspace, _ = create_workspace("finish", repo, selfdev=True)
    (workspace / "existing.txt").write_text("changed")
    digest = snapshot_hash(inventory(workspace, git=True))
    task = AgentTask(task_type="selfdev", task_brief={"initial_input": {"publish_pr_requested": True}},
                     task_state={"worktree_path": str(workspace), "workspace_delivery": {"verified": True, "hash": digest}})
    finish = ActionProposal(decision="finish", report_status="succeeded", summary="done")

    def verify():
        return PersistentTaskRuntime._verify_selfdev_delivery(task, finish)

    assert verify().capability_id == "publish_task_pr" and verify().arguments == {"workspace_hash": digest}
    publication = {"hash": digest, "head": "f" * 40}
    task.task_state["github_publication"] = publication
    assert verify().capability_id == "get_task_pr_status"
    publication.update(ci="pending", next_check=(utcnow() + timedelta(minutes=1)).isoformat())
    assert verify().decision == "watch"
    publication["ci"] = "failed"
    assert verify().report_status == "partial"
    publication["ci"] = "passed"
    assert verify() == finish
    (workspace / "existing.txt").write_text("newer")
    assert verify().capability_id == "run_selfdev_repair"
