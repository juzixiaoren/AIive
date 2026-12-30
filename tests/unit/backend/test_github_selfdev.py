from __future__ import annotations

import base64
import hashlib
import json
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
import httpx
from fastapi import HTTPException
from fastapi.testclient import TestClient

from aiive.selfdev.git_candidate import PATCH_FILE, build_patch, freeze_git_candidate
from aiive.selfdev.github_publisher import SELFDEV_BRANCH, app, commit_candidate
from aiive.selfdev.git_release import export_baseline, stage_release
from aiive.task_runtime.workspace import create_workspace


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com",
                                    *args], cwd=repo, encoding="utf-8").strip()


def add_origin(repo: Path, tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "-u", "origin", "main")
    return remote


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
    branch = SELFDEV_BRANCH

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
    assert git(remote, "rev-parse", fixed + "^") == base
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


def test_publisher_has_no_legacy_workspace_hash_path(monkeypatch):
    from aiive.selfdev import github_publisher as publisher

    assert "workspace_hash" not in publisher.PublishRequest.model_fields
    assert not hasattr(publisher, "candidate")
    monkeypatch.setenv("AIIVE_GITHUB_PUBLISHER_SECRET", "test")
    assert TestClient(app).post("/tasks/abc/pr", json={"source_commit": "b" * 40}).status_code == 403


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
            assert req.url.params["head"] == f"owner:{SELFDEV_BRANCH}"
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
    monkeypatch.setattr(publisher, "commit_candidate", lambda *args, **kwargs: head)
    monkeypatch.setenv("AIIVE_GITHUB_REPOSITORY", "owner/project")
    patch = b"patch"
    request = publisher.PublishRequest(
        source_commit="b" * 40, tree="c" * 40, patch_sha256=hashlib.sha256(patch).hexdigest(),
        patch_base64=base64.b64encode(patch).decode("ascii"),
    )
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


def test_publish_request_uses_patch_payload_and_shared_branch(monkeypatch):
    from aiive.selfdev import github_publisher as publisher

    patch = b"diff --git a/x.txt b/x.txt\n--- a/x.txt\n+++ b/x.txt\n@@ -1 +1 @@\n-a\n+b\n"
    head = "a" * 40
    pr = {"number": 9, "head": {"sha": head}, "state": "open", "merged_at": None}
    seen = {}

    def fake_commit(remote, base, branch, source, tree, frozen_patch, token, expected, new_round=False):
        seen.update(source=source, tree=tree, patch=frozen_patch, expected=expected,
                    branch=branch, new_round=new_round)
        return head

    monkeypatch.setattr(publisher, "commit_candidate", fake_commit)
    monkeypatch.setattr(publisher, "installation_token", lambda repo: "fixture")

    def github(req):
        if req.url.path.endswith("/pulls") and req.method == "GET":
            return httpx.Response(200, json=[])
        if req.url.path.endswith("/pulls") and req.method == "POST":
            return httpx.Response(201, json=pr)
        raise AssertionError(req.url.path)

    client = httpx.Client
    monkeypatch.setattr(publisher.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(github), **kw))
    monkeypatch.setenv("AIIVE_GITHUB_REPOSITORY", "owner/project")
    request = publisher.PublishRequest(
        source_commit="b" * 40, tree="c" * 40,
        patch_sha256=hashlib.sha256(patch).hexdigest(),
        patch_base64=base64.b64encode(patch).decode("ascii"), expected_head="d" * 40,
    )
    result = publisher.github_request("abc", request)
    assert result["head"] == head and seen["patch"] == patch and seen["expected"] == "d" * 40
    assert seen["source"] == "b" * 40 and seen["tree"] == "c" * 40
    assert seen["branch"] == SELFDEV_BRANCH and seen["new_round"] is False


def test_publish_request_validates_patch_identity():
    from aiive.selfdev import github_publisher as publisher

    request = publisher.PublishRequest(
        source_commit="b" * 40, tree="c" * 40, patch_sha256="0" * 64,
        patch_base64=base64.b64encode(b"patch").decode("ascii"),
    )
    with pytest.raises(HTTPException, match="publish_patch_digest_mismatch"):
        publisher.candidate_from_request(request)
    request.patch_base64 = "not-base64!!"
    with pytest.raises(HTTPException, match="publish_patch_invalid_base64"):
        publisher.candidate_from_request(request)
    with pytest.raises(HTTPException, match="publish_patch_incomplete"):
        publisher.candidate_from_request(publisher.PublishRequest(source_commit="b" * 40))


def test_publish_tool_freezes_patch_from_real_source(repo, tmp_path, monkeypatch):
    from aiive.context.run_context import RunContext
    from aiive.tools import builtin_selfdev

    add_origin(repo, tmp_path)
    (repo / "backend/aiive/main.py").write_bytes(b"updated\n")
    monkeypatch.setattr("aiive.project_paths.source_root", lambda: repo)
    captured = {}

    def fake_request(ctx, payload):
        captured.update(payload or {})
        return {"ok": True, "head": "f" * 40}

    monkeypatch.setattr(builtin_selfdev, "_github_task_request", fake_request)
    result = builtin_selfdev.PublishTaskPrTool._run(
        None, ctx=RunContext(task_id="abc", thread_id="thread", trace_id="trace"),
    )
    assert result["ok"] is True and "workspace_hash" not in captured
    patch = base64.b64decode(captured["patch_base64"])
    assert b"updated" in patch
    assert hashlib.sha256(patch).hexdigest() == captured["patch_sha256"]
    assert len(captured["source_commit"]) == 40 and len(captured["tree"]) == 40
    artifacts = result.get("artifacts") or []
    assert len(artifacts) == 1 and artifacts[0]["name"].startswith("changes-")
    assert base64.b64decode(artifacts[0]["content_base64"]) == patch


def test_selected_publication_preserves_prior_pr_and_excludes_shared_drafts(repo, tmp_path, monkeypatch):
    from aiive.tools.builtin_selfdev import build_publish_payload

    add_origin(repo, tmp_path)
    monkeypatch.setattr("aiive.project_paths.source_root", lambda: repo)
    (repo / "existing.txt").write_bytes(b"first ready\n")
    (repo / "scratch.txt").write_bytes(b"private draft\n")
    first = build_publish_payload(paths=["existing.txt"])
    head = git(repo, "commit-tree", first["tree"], "-p", first["source_commit"], "-m", "AIive SelfDev")
    git(repo, "push", "origin", f"{head}:refs/heads/{SELFDEV_BRANCH}")
    (repo / "existing.txt").write_bytes(b"later unfinished edit\n")
    (repo / "delete.txt").unlink()
    second = build_publish_payload(head, paths=["delete.txt"])
    patch = base64.b64decode(second["patch_base64"])
    assert b"first ready" in patch and b"delete.txt" in patch
    assert b"later unfinished edit" not in patch and b"scratch.txt" not in patch
    assert (repo / "existing.txt").read_bytes() == b"later unfinished edit\n"
    assert not git(repo, "diff", "--cached", "--name-only")
    assert build_publish_payload("f" * 40, paths=["delete.txt"])["error"] == "task_branch_head_changed"


def test_publication_accepts_frozen_tree_until_this_task_changes_source(monkeypatch):
    from aiive.db.models import AgentTask
    from aiive.selfdev.development import publication_edits
    from aiive.task_runtime.verification import _resource_issues

    publication = {"tree": "abc", "head": "def", "number": 1, "repository": "org/repo", "ci": "passed",
                   "action_id": "publish", "source_commit": "base", "patch_sha256": "hash"}
    task = AgentTask(task_brief={"initial_input": {"publish_pr_requested": True}},
                     task_state={"github_publication": publication})
    monkeypatch.setattr("aiive.tools.builtin_selfdev.build_publish_payload",
                        lambda **kw: pytest.fail("must not republish the live checkout"))
    before = {"deployed": "base", "prior": {"a": "1", "unrelated": "draft"}}
    after = {"deployed": "base", "prior": {"a": "2", "unrelated": "draft"}}
    assert not _resource_issues(task)
    edits = publication_edits({}, before, after)
    publication["post_publish_edits"] = edits
    assert edits == {"a": "1"} and "github_changes_after_publication" in _resource_issues(task)[0]
    publication["post_publish_edits"] = publication_edits(edits, after, before)
    assert not _resource_issues(task)


def test_publish_tool_reports_patch_preparation_failure(tmp_path, monkeypatch):
    from aiive.context.run_context import RunContext
    from aiive.tools import builtin_selfdev

    monkeypatch.setattr("aiive.project_paths.source_root", lambda: tmp_path)
    result = builtin_selfdev.PublishTaskPrTool._run(
        None, ctx=RunContext(task_id="abc", thread_id="thread", trace_id="trace"),
    )
    assert result["ok"] is False and result["error"] == "github_target_tip_unavailable"
    assert "origin" in result["instruction"]


def test_publish_tool_filters_restricted_paths(repo, tmp_path, monkeypatch):
    from aiive.context.run_context import RunContext
    from aiive.tools import builtin_selfdev

    add_origin(repo, tmp_path)
    (repo / ".github/workflows").mkdir(parents=True, exist_ok=True)
    (repo / ".github/workflows/ci.yml").write_text("name: blocked\n", encoding="utf-8")
    (repo / ".env").write_bytes(b"changed\n")
    (repo / "backend/aiive/main.py").write_bytes(b"safe\n")
    captured = {}
    monkeypatch.setattr("aiive.project_paths.source_root", lambda: repo)
    monkeypatch.setattr(
        builtin_selfdev, "_github_task_request",
        lambda ctx, payload: captured.update(payload) or {"ok": True, "head": "f" * 40},
    )
    builtin_selfdev.PublishTaskPrTool._run(
        None, ctx=RunContext(task_id="abc", thread_id="thread", trace_id="trace"),
    )
    patch = base64.b64decode(captured["patch_base64"])
    assert b"backend/aiive/main.py" in patch
    assert b"workflows" not in patch and b".env" not in patch


def test_publish_result_writes_patch_artifact(db_session, repo, tmp_path, monkeypatch):
    from aiive.context.run_context import RunContext
    from aiive.db.models import TaskArtifact, Thread
    from aiive.task_runtime.evidence import ArtifactStore, EvidenceStore
    from aiive.task_runtime.repository import TaskRepository
    from aiive.tools import builtin_selfdev

    thread = Thread(id=str(uuid.uuid4()), title="artifact")
    db_session.add(thread)
    db_session.flush()
    repository = TaskRepository(db_session)
    task = repository.create_task(thread_id=thread.id, goal="publish", enqueue=False)
    _, run = repository.start_run(task.id, trigger="test")
    action = repository.create_action(
        task=task, run=run, capability_id="publish_task_pr", arguments={},
        descriptor_hash="v1", risk_level="high", requires_approval=False,
    )
    add_origin(repo, tmp_path)
    (repo / "backend/aiive/main.py").write_bytes(b"changed\n")
    monkeypatch.setattr("aiive.project_paths.source_root", lambda: repo)
    monkeypatch.setattr(
        builtin_selfdev, "_github_task_request",
        lambda ctx, payload: {
            "ok": True, "number": 7, "repository": "owner/project",
            "head": "a" * 40, "state": "open",
        },
    )
    result = builtin_selfdev.PublishTaskPrTool._run(
        None, ctx=RunContext(task_id=task.id, thread_id=thread.id, trace_id="trace"),
    )
    evidence = EvidenceStore().capture_result(
        db_session, task_id=task.id, run_id=run.id, action=action,
        result={"ok": True, "result": result},
    )
    artifact = db_session.query(TaskArtifact).filter_by(task_id=task.id).one()
    assert artifact.name.startswith("changes-") and artifact.mime_type == "text/x-diff"
    data, _ = ArtifactStore.read(db_session, artifact, 0, 4096)
    assert b"backend/aiive/main.py" in data
    assert "content_base64" not in json.dumps(evidence.inline_payload or {})


def test_publish_request_rejects_oversized_patch():
    from aiive.selfdev import github_publisher as publisher
    from aiive.selfdev.git_candidate import MAX_PATCH_BYTES

    request = publisher.PublishRequest(
        source_commit="b" * 40, tree="c" * 40,
        patch_sha256=hashlib.sha256(b"x").hexdigest(),
        patch_base64=base64.b64encode(b"x" * (MAX_PATCH_BYTES + 1)).decode("ascii"),
    )
    with pytest.raises(HTTPException, match="publish_patch_invalid_size"):
        publisher.candidate_from_request(request)


def test_finish_requires_ci_of_the_published_pr(monkeypatch):
    from aiive.db.models import AgentTask
    from aiive.task_runtime.verification import _resource_issues

    task = AgentTask(
        task_brief={"initial_input": {"publish_pr_requested": True}},
        task_state={},
    )
    assert _resource_issues(task) == ["github_publication_missing:publish_task_pr"]
    patch = {"patch_sha256": "1" * 64}
    monkeypatch.setattr("aiive.tools.builtin_selfdev.build_publish_payload", lambda **kwargs: patch)
    publication = {"head": "f" * 40, "action_id": "action", "source_commit": "a" * 40,
                   "number": 12, "repository": "org/repo", **patch}
    task.task_state["github_publication"] = publication
    assert _resource_issues(task) == ["github_ci_unchecked:get_task_pr_status"]
    for state in ("pending", "failed"):
        publication["ci"] = state
        assert _resource_issues(task) == [f"github_ci_{state}:get_task_pr_status"]
    publication["ci"] = "passed"
    assert not _resource_issues(task)
    patch["patch_sha256"] = "2" * 64
    assert "github_changes_after_publication" in _resource_issues(task)[0]




def test_unified_pr_aggregates_multiple_tasks(monkeypatch):
    from aiive.selfdev import github_publisher as publisher

    patch = b"diff --git a/x.txt b/x.txt\n--- a/x.txt\n+++ b/x.txt\n@@ -1 +1 @@\n-a\n+b\n"
    first_head, second_head = "a" * 40, "b" * 40
    pr = {"number": 12, "head": {"sha": first_head}, "state": "open", "merged_at": None}
    opened = []
    commits = []

    def github(req):
        path = req.url.path
        if path.endswith("/pulls") and req.method == "GET":
            return httpx.Response(200, json=opened)
        if path.endswith("/pulls") and req.method == "POST":
            assert json.loads(req.content)["head"] == SELFDEV_BRANCH
            opened.append(pr)
            return httpx.Response(201, json=pr)
        raise AssertionError(path)

    def fake_commit(remote, base, branch, source, tree, frozen_patch, token, expected, new_round=False):
        commits.append((branch, expected, new_round))
        return first_head if len(commits) == 1 else second_head

    client = httpx.Client
    monkeypatch.setattr(publisher.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(github), **kw))
    monkeypatch.setattr(publisher, "installation_token", lambda repo: "fixture")
    monkeypatch.setattr(publisher, "commit_candidate", fake_commit)
    monkeypatch.setenv("AIIVE_GITHUB_REPOSITORY", "owner/project")
    request = publisher.PublishRequest(
        source_commit="c" * 40, tree="d" * 40, patch_sha256=hashlib.sha256(patch).hexdigest(),
        patch_base64=base64.b64encode(patch).decode("ascii"),
    )
    first = publisher.github_request("task-a", request)
    second = publisher.github_request("task-b", request.model_copy(update={"expected_head": first_head}))
    assert first["number"] == second["number"] == 12 and len(opened) == 1
    assert commits == [(SELFDEV_BRANCH, None, False), (SELFDEV_BRANCH, first_head, False)]


def test_unified_pr_opens_new_round_after_merge(monkeypatch):
    from aiive.selfdev import github_publisher as publisher

    patch = b"patch"
    old_head, new_head = "a" * 40, "b" * 40
    merged = {"number": 12, "head": {"sha": old_head}, "state": "closed",
              "merged_at": "2026-12-10T00:00:00Z", "merge_commit_sha": old_head}
    next_pr = {"number": 13, "head": {"sha": new_head}, "state": "open", "merged_at": None}
    posted = []
    seen = {}

    def github(req):
        path = req.url.path
        if path.endswith("/pulls") and req.method == "GET":
            return httpx.Response(200, json=[merged])
        if path.endswith("/pulls") and req.method == "POST":
            assert json.loads(req.content)["head"] == SELFDEV_BRANCH
            posted.append(next_pr)
            return httpx.Response(201, json=next_pr)
        raise AssertionError(path)

    def fake_commit(remote, base, branch, source, tree, frozen_patch, token, expected, new_round=False):
        seen.update(new_round=new_round, expected=expected)
        return new_head

    client = httpx.Client
    monkeypatch.setattr(publisher.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(github), **kw))
    monkeypatch.setattr(publisher, "installation_token", lambda repo: "fixture")
    monkeypatch.setattr(publisher, "commit_candidate", fake_commit)
    monkeypatch.setenv("AIIVE_GITHUB_REPOSITORY", "owner/project")
    request = publisher.PublishRequest(
        source_commit="c" * 40, tree="d" * 40, patch_sha256=hashlib.sha256(patch).hexdigest(),
        patch_base64=base64.b64encode(patch).decode("ascii"), expected_head=old_head,
    )
    result = publisher.github_request("task-b", request)
    assert result["number"] == 13 and len(posted) == 1
    assert seen["new_round"] is True


def test_unified_pr_closed_is_reported(monkeypatch):
    from aiive.selfdev import github_publisher as publisher

    patch = b"patch"
    closed = {"number": 12, "head": {"sha": "a" * 40}, "state": "closed", "merged_at": None}

    def github(req):
        if req.url.path.endswith("/pulls") and req.method == "GET":
            return httpx.Response(200, json=[closed])
        raise AssertionError(req.url.path)

    client = httpx.Client
    monkeypatch.setattr(publisher.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(github), **kw))
    monkeypatch.setattr(publisher, "installation_token", lambda repo: "fixture")
    monkeypatch.setenv("AIIVE_GITHUB_REPOSITORY", "owner/project")
    request = publisher.PublishRequest(
        source_commit="b" * 40, tree="c" * 40, patch_sha256=hashlib.sha256(patch).hexdigest(),
        patch_base64=base64.b64encode(patch).decode("ascii"),
    )
    with pytest.raises(HTTPException, match="task_pull_request_closed"):
        publisher.github_request("task-b", request)


def test_remote_baseline_excludes_already_merged_changes(repo, tmp_path, monkeypatch):
    from aiive.context.run_context import RunContext
    from aiive.tools import builtin_selfdev

    add_origin(repo, tmp_path)
    (repo / "backend/aiive/runtime.py").write_bytes(b"merged change\n")
    git(repo, "add", "backend/aiive/runtime.py")
    git(repo, "commit", "-m", "merged A")
    git(repo, "push", "origin", "main")
    merged_head = git(repo, "rev-parse", "HEAD")
    (repo / "backend/aiive/builtin_tools.py").write_bytes(b"new change\n")
    captured = {}
    monkeypatch.setattr("aiive.project_paths.source_root", lambda: repo)
    monkeypatch.setattr(builtin_selfdev, "_github_task_request", lambda ctx, payload: captured.update(payload) or {"ok": True, "head": "f" * 40})
    builtin_selfdev.PublishTaskPrTool._run(
        None, ctx=RunContext(task_id="abc", thread_id="thread", trace_id="trace"),
    )
    patch = base64.b64decode(captured["patch_base64"])
    assert captured["source_commit"] == merged_head
    assert b"builtin_tools.py" in patch and b"runtime.py" not in patch
    assert git(repo, "rev-parse", "HEAD") == merged_head
    assert (repo / "backend/aiive/builtin_tools.py").read_bytes() == b"new change\n"


def test_publish_replays_local_changes_onto_advanced_remote(repo, tmp_path, monkeypatch):
    from aiive.context.run_context import RunContext
    from aiive.tools import builtin_selfdev

    (repo / "backend/aiive/runtime.py").write_bytes(b"base version\n")
    git(repo, "add", "backend/aiive/runtime.py")
    git(repo, "commit", "-m", "add runtime")
    add_origin(repo, tmp_path)
    old_head = git(repo, "rev-parse", "HEAD")
    developer = tmp_path / "developer"
    subprocess.run(["git", "clone", "-b", "main", str(tmp_path / "remote.git"), str(developer)],
                   check=True, capture_output=True)
    (developer / "backend/aiive/runtime.py").write_bytes(b"remote merged\n")
    git(developer, "add", "backend/aiive/runtime.py")
    git(developer, "commit", "-m", "merge A")
    git(developer, "push", "origin", "main")
    remote_tip = git(developer, "rev-parse", "HEAD")
    (repo / "committed.txt").write_bytes(b"worker commit\n")
    git(repo, "add", "committed.txt")
    git(repo, "commit", "-m", "local worker commit")
    local_tip = git(repo, "rev-parse", "HEAD")
    assert local_tip != old_head
    (repo / "backend/aiive/main.py").write_bytes(b"local change\n")
    captured = {}
    monkeypatch.setattr("aiive.project_paths.source_root", lambda: repo)
    monkeypatch.setattr(
        builtin_selfdev, "_github_task_request",
        lambda ctx, payload: captured.update(payload) or {"ok": True, "head": "f" * 40},
    )
    result = builtin_selfdev.PublishTaskPrTool._run(
        None, ctx=RunContext(task_id="abc", thread_id="thread", trace_id="trace"),
    )
    assert result["ok"] is True and captured["source_commit"] == remote_tip
    patch = base64.b64decode(captured["patch_base64"])
    assert b"local change" in patch and b"remote merged" not in patch
    assert b"worker commit" in patch
    assert git(repo, "rev-parse", "HEAD") == local_tip
    assert (repo / "backend/aiive/runtime.py").read_bytes() == b"base version\n"
    status = git(repo, "status", "--porcelain")
    assert "runtime.py" not in status and "main.py" in status


def test_publish_reports_merge_conflict_without_touching_worktree(repo, tmp_path, monkeypatch):
    from aiive.context.run_context import RunContext
    from aiive.tools import builtin_selfdev

    add_origin(repo, tmp_path)
    old_head = git(repo, "rev-parse", "HEAD")
    developer = tmp_path / "developer"
    subprocess.run(["git", "clone", "-b", "main", str(tmp_path / "remote.git"), str(developer)],
                   check=True, capture_output=True)
    (developer / "existing.txt").write_bytes(b"remote version\n")
    git(developer, "add", "existing.txt")
    git(developer, "commit", "-m", "remote edit")
    git(developer, "push", "origin", "main")
    (repo / "existing.txt").write_bytes(b"local version\n")
    monkeypatch.setattr("aiive.project_paths.source_root", lambda: repo)

    def unexpected(ctx, payload):
        raise AssertionError("conflicting patch must not be sent")

    monkeypatch.setattr(builtin_selfdev, "_github_task_request", unexpected)
    result = builtin_selfdev.PublishTaskPrTool._run(
        None, ctx=RunContext(task_id="abc", thread_id="thread", trace_id="trace"),
    )
    assert result["ok"] is False and result["error"] == "github_publish_merge_conflict"
    assert "existing.txt" in result["paths"]
    assert (repo / "existing.txt").read_bytes() == b"local version\n"
    assert git(repo, "rev-parse", "HEAD") == old_head


def test_publish_update_commit_parent_follows_latest_baseline(repo, tmp_path):
    from aiive.selfdev.github_publisher import commit_candidate

    add_origin(repo, tmp_path)
    remote = str(tmp_path / "remote.git")
    first_base = git(repo, "rev-parse", "HEAD")
    frozen = tmp_path / "frozen-first"
    shutil.copytree(repo, frozen, ignore=shutil.ignore_patterns(".git", ".env"))
    (frozen / "backend/aiive/main.py").write_bytes(b"change A\n")
    patch_a, tree_a = build_patch(repo, frozen, first_base, ["backend/aiive/main.py"])
    first = commit_candidate(remote, "main", SELFDEV_BRANCH, first_base, tree_a, patch_a, "", None)
    assert git(remote, "rev-parse", first + "^") == first_base

    (repo / "backend/aiive/runtime.py").write_bytes(b"merged B\n")
    git(repo, "add", "backend/aiive/runtime.py")
    git(repo, "commit", "-m", "merge B")
    git(repo, "push", "origin", "main")
    second_base = git(repo, "rev-parse", "HEAD")
    frozen_b = tmp_path / "frozen-second"
    shutil.copytree(repo, frozen_b, ignore=shutil.ignore_patterns(".git", ".env"))
    (frozen_b / "existing.txt").write_bytes(b"change B\n")
    patch_b, tree_b = build_patch(repo, frozen_b, second_base, ["existing.txt"])
    updated = commit_candidate(remote, "main", SELFDEV_BRANCH, second_base, tree_b, patch_b, "", first)

    assert git(remote, "rev-parse", updated + "^") == second_base
    assert git(remote, "merge-base", "main", updated) == second_base
    assert git(remote, "rev-parse", updated + "^{tree}") == tree_b
    changed = git(remote, "diff", "--name-only", f"{second_base}...{updated}").splitlines()
    assert "existing.txt" in changed and "backend/aiive/runtime.py" not in changed


def test_publisher_reports_patch_conflict_on_stale_patch(repo, tmp_path):
    from aiive.selfdev.github_publisher import commit_candidate

    add_origin(repo, tmp_path)
    remote = str(tmp_path / "remote.git")
    old_base = git(repo, "rev-parse", "HEAD")
    frozen = tmp_path / "frozen-stale"
    shutil.copytree(repo, frozen, ignore=shutil.ignore_patterns(".git", ".env"))
    (frozen / "existing.txt").write_bytes(b"local edit\n")
    patch, tree = build_patch(repo, frozen, old_base, ["existing.txt"])
    (repo / "existing.txt").write_bytes(b"remote edit\n")
    git(repo, "add", "existing.txt")
    git(repo, "commit", "-m", "remote edit")
    git(repo, "push", "origin", "main")
    new_base = git(repo, "rev-parse", "HEAD")
    with pytest.raises(HTTPException, match="publish_patch_conflict"):
        commit_candidate(remote, "main", SELFDEV_BRANCH, new_base, tree, patch, "", None)


def test_publish_reopens_after_merge_with_real_git_history(repo, tmp_path, monkeypatch):
    from aiive.selfdev import github_publisher as publisher

    add_origin(repo, tmp_path)
    remote = str(tmp_path / "remote.git")
    first_base = git(repo, "rev-parse", "HEAD")
    frozen = tmp_path / "frozen-first"
    shutil.copytree(repo, frozen, ignore=shutil.ignore_patterns(".git", ".env"))
    (frozen / "existing.txt").write_bytes(b"first change\n")
    patch_a, tree_a = build_patch(repo, frozen, first_base, ["existing.txt"])
    first = commit_candidate(remote, "main", SELFDEV_BRANCH, first_base, tree_a, patch_a, "", None)

    git(repo, "fetch", "origin", SELFDEV_BRANCH)
    git(repo, "merge", "--no-ff", "FETCH_HEAD", "-m", "merge PR")
    git(repo, "push", "origin", "main")
    merged_base = git(repo, "rev-parse", "HEAD")
    frozen_b = tmp_path / "frozen-reopen"
    shutil.copytree(repo, frozen_b, ignore=shutil.ignore_patterns(".git", ".env"))
    (frozen_b / "delete.txt").unlink()
    patch_b, tree_b = build_patch(repo, frozen_b, merged_base, ["delete.txt"])

    merged = {"number": 7, "head": {"sha": first}, "state": "closed",
              "merged_at": "2026-12-10T00:00:00Z", "merge_commit_sha": merged_base}
    new_pr = {"number": 8, "head": {"sha": "f" * 40}, "state": "open", "merged_at": None}
    posted = []

    def github(req):
        path = req.url.path
        if path.endswith("/pulls") and req.method == "GET":
            return httpx.Response(200, json=[merged])
        if path.endswith("/pulls") and req.method == "POST":
            posted.append(new_pr)
            return httpx.Response(201, json=new_pr)
        raise AssertionError(path)

    client = httpx.Client
    monkeypatch.setattr(publisher.httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(github), **kw))
    real_commit = publisher.commit_candidate
    monkeypatch.setattr(
        publisher, "commit_candidate",
        lambda remote_url, base, branch, source, tree, patch_data, token, expected, new_round=False:
        real_commit(remote, base, branch, source, tree, patch_data, token, expected, new_round),
    )
    monkeypatch.setattr(publisher, "installation_token", lambda repo_name: "fixture")
    monkeypatch.setenv("AIIVE_GITHUB_REPOSITORY", "owner/project")
    request = publisher.PublishRequest(
        source_commit=merged_base, tree=tree_b,
        patch_sha256=hashlib.sha256(patch_b).hexdigest(),
        patch_base64=base64.b64encode(patch_b).decode("ascii"), expected_head=first,
    )
    result = publisher.github_request("task-b", request)
    assert result["number"] == 8 and len(posted) == 1
    branch_head = git(remote, "rev-parse", f"refs/heads/{SELFDEV_BRANCH}")
    assert branch_head == result["head"]
    assert git(remote, "rev-parse", branch_head + "^") == merged_base


def test_task_changes_separate_inherited_work_and_preserve_index(repo, monkeypatch):
    from aiive.selfdev import development

    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(repo))
    deployed = git(repo, "rev-parse", "HEAD")
    state = {"status": "aligned", "deployed": deployed, "checkout": {"state": "dirty", "head": deployed}}
    monkeypatch.setattr(development, "development_status", lambda: state)
    (repo / "existing.txt").write_bytes(b"prior work\n")
    (repo / "delete.txt").unlink()
    git(repo, "add", "-u")
    git(repo, "commit", "-m", "prior task")
    (repo / "pending.txt").write_text("prior draft", encoding="utf-8")
    (repo / ".env").write_bytes(b"private\n")
    baseline = development.development_baseline()
    assert set(baseline["prior"]) == {"existing.txt", "delete.txt", "pending.txt"}
    (repo / "pending.txt").write_text("changed", encoding="utf-8")
    (repo / "delete.txt").write_bytes(b"original\n")
    (repo / "new.txt").write_bytes(b"new\n")
    git(repo, "add", "new.txt", "delete.txt")
    staged = git(repo, "write-tree")
    result = development.task_changes(baseline, state)
    assert result["files"] == {
        "inherited": ["existing.txt"], "restored": ["delete.txt"],
        "continued": ["pending.txt"], "introduced": ["new.txt"],
    }
    assert git(repo, "write-tree") == staged
    compact = development.task_changes(baseline, state, path_budget=1)
    assert not any(compact["files"].values()) and compact["counts"] == result["counts"]
    moved = development.task_changes(baseline, {**state, "deployed": "other"})
    assert moved == {"status": "deployment_changed"}


def test_task_first_write_is_included_and_report_stays_frozen(repo, db_session, monkeypatch):
    from aiive.control.tool_trust import ToolTrustPolicy
    from aiive.selfdev import development
    from aiive.task_runtime.runtime import PersistentTaskRuntime
    from aiive.task_runtime.work_read_model import WorkReadModel
    from tests.support import ScriptedWorkerAgent, worker_call
    from tests.unit.backend.test_worker_development_context import create_task

    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(repo))
    base = git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(development, "development_status", lambda: {
        "status": "aligned", "deployed": base, "checkout": {"state": "dirty", "head": base},
    })
    ToolTrustPolicy.save(db_session, "full_trust", None)
    _, task = create_task(db_session)
    target = repo / "existing.txt"
    target.write_bytes(b"prior")
    agent = ScriptedWorkerAgent(
        worker_call("edit_file", {"path": str(target), "old_text": "prior", "new_text": "updated"}),
        worker_call("finish", {"summary": "done"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    snapshot = json.loads(agent.contexts[-1][-1].content)["current_state"]
    assert snapshot["runtime"]["development"]["changes"]["files"]["continued"] == ["existing.txt"]
    target.write_bytes(b"prior")
    report = WorkReadModel(db_session).work_view(task.id)["task"]["report"]
    assert report["code_changes"]["files"]["continued"] == ["existing.txt"]
