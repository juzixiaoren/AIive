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
    # A legacy repair may copy a version manifest but cannot reuse the mainline validation receipt.
    from aiive.selfdev.repair_guard import CandidateSlotGuard
    CandidateSlotGuard(manager).mark_promotable("B", run_id="legacy", fingerprint=result["fingerprint"], gate_ok=True)
    assert candidate_promotion_block(slot) == "github_release_requires_merged_commit"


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


@pytest.mark.parametrize(("last_id", "conclusion", "ci"), [
    (101, "success", "passed"), (101, "failure", "failed"),
    (101, None, "pending"), (100, "success", "pending"),
])
def test_publisher_includes_checks_beyond_first_page(monkeypatch, last_id, conclusion, ci):
    from aiive.selfdev import github_publisher as publisher

    def check(identifier, outcome):
        return {"id": identifier, "name": str(identifier), "conclusion": outcome,
                "status": "completed" if outcome else "in_progress", "output": {"annotations_count": 0}}

    def github(req):
        if req.url.path.endswith("/pulls"):
            return httpx.Response(200, json=[{"number": 7, "state": "open", "head": {"sha": "a" * 40}}])
        page = int(req.url.params["page"])
        rows = [check(i, "success") for i in range(1, 101)] if page == 1 else [check(last_id, conclusion)]
        return httpx.Response(200, json={"total_count": 101, "check_runs": rows})

    client = httpx.Client
    monkeypatch.setattr(publisher.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(github), **kw))
    monkeypatch.setattr(publisher, "installation_token", lambda repo: "fixture")
    monkeypatch.setenv("AIIVE_GITHUB_REPOSITORY", "owner/project")
    result = publisher.github_request("abc")
    assert result["ci"] == ci
    assert result["checks_total"] == 101 and len(result["checks"]) == 100 and result["checks_truncated"]
    if conclusion != "success":
        assert result["checks"][0]["name"] == "101"


def test_finish_requires_ci_of_the_published_workspace(repo):
    from aiive.db.models import AgentTask
    from aiive.task_runtime.verification import _resource_issues
    from aiive.task_runtime.workspace import inventory, snapshot_hash

    workspace, _ = create_workspace("finish", repo, selfdev=True)
    (workspace / "existing.txt").write_text("changed")
    digest = snapshot_hash(inventory(workspace, git=True))
    task = AgentTask(task_brief={"initial_input": {"publish_pr_requested": True}}, task_state={
        "workspaces": {"backend": {"path": str(workspace), "protected_source": True, "isolation": "git_worktree"}},
        "workspace_delivery": {"verified": True, "hash": digest},
    })
    assert _resource_issues(task) == ["workspace_publication_missing:publish_task_pr"]
    publication = {"hash": digest, "head": "f" * 40}
    task.task_state["github_publication"] = publication
    assert _resource_issues(task) == ["github_ci_unchecked:get_task_pr_status"]
    for state in ("pending", "failed"):
        publication["ci"] = state
        assert _resource_issues(task) == [f"github_ci_{state}:get_task_pr_status"]
    publication["ci"] = "passed"
    assert not _resource_issues(task)
    (workspace / "existing.txt").write_text("newer")
    assert _resource_issues(task) == ["workspace_candidate_unverified:run_selfdev_repair"]


def test_publish_gate_uses_candidate_validation_not_user_flag(repo, db_session):
    import uuid

    from aiive.control.capability_broker import CapabilityBroker
    from aiive.db.models import AgentTask
    from aiive.tools.registry import get_tool_registry

    workspace, _ = create_workspace("publish-gate", repo, selfdev=True)
    selected = {"path": str(workspace), "protected_source": True, "isolation": "git_worktree"}
    task = AgentTask(
        id=str(uuid.uuid4()),
        task_brief={"initial_input": {}},
        task_state={"workspaces": {"backend": selected}},
    )
    registration = get_tool_registry().get("publish_task_pr")
    reason = CapabilityBroker(db_session)._lifecycle_block(
        task, registration, "publish_task_pr", {}, selected, None,
    )
    assert reason == "candidate_requires_passing_isolated_evaluation"
    assert reason != "publication_not_requested"


def test_worker_repairs_failed_pr_and_projects_latest_head(repo, db_session, monkeypatch):
    from aiive.control.tool_trust import ToolTrustPolicy
    from aiive.db.models import TaskArtifact, Thread
    from aiive.eval import gate
    from aiive.project_paths import worker_subprocess_env
    from aiive.selfdev.targeted_test_runner import TargetedTestRunner
    from aiive.task_runtime.agent_executor import TaskAgentExecutor
    from aiive.task_runtime.repository import TaskRepository
    from aiive.task_runtime.runtime import PersistentTaskRuntime
    from aiive.task_runtime.work_read_model import WorkReadModel
    from tests.unit.backend.test_coding_workspace import ScriptedCodingModel, _call

    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(repo))
    monkeypatch.setenv("AIIVE_GITHUB_PUBLISHER_URL", "http://publisher")
    monkeypatch.setenv("AIIVE_GITHUB_PUBLISHER_SECRET", "fixture")
    assert not {"AIIVE_GITHUB_PUBLISHER_URL", "AIIVE_GITHUB_PUBLISHER_SECRET"} & worker_subprocess_env().keys()
    prompts = Path("backend/aiive/prompts")
    shutil.copytree(prompts, repo / prompts, ignore=shutil.ignore_patterns("__pycache__"))
    git(repo, "add", ".")
    git(repo, "commit", "-m", "prompt registry")
    from aiive.tools import shell_isolation

    monkeypatch.setattr(shell_isolation, "isolation_error", lambda *args, **kwargs: None)
    monkeypatch.setattr(TargetedTestRunner, "run_for_changed_files", lambda self, files: {"ok": True})
    from types import SimpleNamespace
    monkeypatch.setattr(gate, "evaluate_promotion_gate", lambda root, **kwargs: SimpleNamespace(ok=True, to_summary=lambda: {"ok": True}))
    ToolTrustPolicy.save(db_session, "full_trust", None)
    thread = Thread(title="CI repair")
    db_session.add(thread)
    db_session.flush()
    task = TaskRepository(db_session).create_task(
        thread_id=thread.id, goal="Submit a tested PR.",
        task_brief={"scope": {"allowed_roots": [str(repo)]},
                    "workspace_requests": [{"resource": "git_repository", "root": str(repo),
                                            "isolation": "git_worktree", "access": "read_write"}],
                    "initial_input": {"publish_pr_requested": True}},
        enqueue=False)
    task_id = task.id
    assert task.task_brief["scope"]["allow_network"] is False
    trees = []
    def request(method, url, **kwargs):
        assert url == f"http://publisher/tasks/{task_id}/pr"
        result = {"ok": True, "state": "open", "number": 7, "repository": "owner/project"}
        if method == "POST":
            payload = kwargs["json"]
            _, tree, _ = candidate(task_id, payload["workspace_hash"])
            assert payload["expected_head"] == (trees[-1] if trees else None)
            trees.append(tree)
        else:
            result["ci"] = "failed" if len(trees) == 1 else "passed"
        return httpx.Response(200, json={**result, "head": trees[-1]})

    monkeypatch.setattr(httpx, "request", request)
    finish = ("task_finish", {"summary": "Review validated changes."})
    def steps():
        yield _call("edit_file", path="existing.txt", old_text="original", new_text="candidate")
        yield finish  # Refused until the Worker obtains actual candidate verification.
        for previous in (None, "candidate"):
            if previous:
                yield _call("edit_file", path="existing.txt", old_text=previous, new_text="fixed")
            yield _call("run_selfdev_repair", goal="Verify current candidate")
            digest = task.task_state["workspace_delivery"]["hash"]
            yield _call("publish_task_pr", workspace_hash=digest, expected_head=trees[-1] if trees else None)
            yield _call("get_task_pr_status")
            yield finish

    runtime = PersistentTaskRuntime(db_session, agent_executor=TaskAgentExecutor(db_session, chat_model=ScriptedCodingModel(steps())))
    result = runtime.run(task_id)
    for _ in range(4):
        if not result.get("continued"):
            break
        result = runtime.run(task_id)
    assert result["status"] == "succeeded", result
    assert len(set(trees)) == 2
    assert db_session.query(TaskArtifact).filter_by(task_id=task_id, artifact_type="workspace_patch").count() == 2
    assert WorkReadModel(db_session).work_view(task_id)["github_pr"] == {
        "repository": "owner/project", "head": trees[-1], "state": "open", "number": 7, "ci": "passed"}
