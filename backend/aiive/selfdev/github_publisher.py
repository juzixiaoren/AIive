"""Run from a trusted installation under a separate OS identity with read-only access to slots."""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Annotated, Any

import httpx
import jwt
from fastapi import Depends, FastAPI, Header, HTTPException, Path as PathParam
from pydantic import BaseModel, Field

from aiive.selfdev.git_candidate import MAX_PATCH_BYTES, read_frozen_patch
from aiive.source_snapshot import excluded_source_path

SHA = r"^[0-9a-f]{40}$"
DIGEST = r"^[0-9a-f]{64}$"
TaskId = Annotated[str, PathParam(pattern=r"^[A-Za-z0-9-]{1,64}$")]


def authorize(authorization: str = Header(default="")) -> None:
    secret = os.environ.get("AIIVE_GITHUB_PUBLISHER_SECRET", "")
    if not secret or not hmac.compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
        raise HTTPException(403, "publisher_authentication_required")


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, dependencies=[Depends(authorize)])


class PublishRequest(BaseModel):
    # workspace_hash is kept only for the legacy slot path; source changes are published
    # from an immutable patch carried in the request, never from a candidate workspace.
    workspace_hash: str | None = Field(default=None, pattern=DIGEST)
    source_commit: str | None = Field(default=None, pattern=SHA)
    tree: str | None = Field(default=None, pattern=SHA)
    patch_sha256: str | None = Field(default=None, pattern=DIGEST)
    patch_base64: str | None = Field(default=None)
    expected_head: str | None = Field(default=None, pattern=SHA)


def candidate(task: str, digest: str) -> tuple[str, str, bytes]:
    slots = Path(os.environ["AIIVE_SLOTS_ROOT"]).resolve()
    for name in ("A", "B"):
        slot = slots / name
        manifest_file = slot / "version_manifest.json"
        state_file = slot / "candidate_state.json"
        if slot.resolve() != slot or any(p.resolve() != p for p in (manifest_file, state_file)):
            continue
        if not manifest_file.is_file() or not state_file.is_file():
            continue
        manifest = json.loads(manifest_file.read_bytes())
        state = json.loads(state_file.read_bytes())
        if (manifest.get("workspace_task_id") != task or state.get("workspace_task_id") != task
                or manifest.get("workspace_hash") != digest or state.get("workspace_hash") != digest
                or not state.get("run_id") or state["run_id"] != manifest.get("workspace_action_id")
                or state.get("gate_ok") is not True or state.get("promotable") is not True):
            continue
        info = manifest.get("github_candidate") or {}
        if info.get("error") in {"github_slot_baseline_diverged", "github_source_commit_unknown",
                                "github_no_git_changes", "github_patch_too_large", "github_patch_creation_failed"}:
            raise HTTPException(409, info["error"])
        if not all(re.fullmatch(SHA, str(info.get(k, ""))) for k in ("source_commit", "tree")):
            break
        patch = read_frozen_patch(slot, info.get("patch_sha256", ""))
        if patch is not None:
            return info["source_commit"], info["tree"], patch
    raise HTTPException(409, "validated_github_candidate_required")


def candidate_from_request(request: PublishRequest) -> tuple[str, str, bytes]:
    source, tree, digest, encoded = (
        request.source_commit, request.tree, request.patch_sha256, request.patch_base64,
    )
    if not (source and tree and digest and encoded):
        raise HTTPException(422, "publish_patch_incomplete")
    try:
        patch = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise HTTPException(422, "publish_patch_invalid_base64") from None
    if not patch or len(patch) > MAX_PATCH_BYTES:
        raise HTTPException(422, "publish_patch_invalid_size")
    if hashlib.sha256(patch).hexdigest() != digest:
        raise HTTPException(422, "publish_patch_digest_mismatch")
    return source, tree, patch


def installation_token(repo: str) -> str:
    now = int(time.time())
    assertion = jwt.encode({"iat": now - 60, "exp": now + 540, "iss": os.environ["AIIVE_GITHUB_APP_ID"]},
                           Path(os.environ["AIIVE_GITHUB_APP_PRIVATE_KEY_FILE"]).read_bytes(), algorithm="RS256")
    installation = int(os.environ["AIIVE_GITHUB_INSTALLATION_ID"])
    response = httpx.post(f"https://api.github.com/app/installations/{installation}/access_tokens",
                          headers={"Authorization": f"Bearer {assertion}"},
                          json={"repositories": [repo.split("/")[1]],
                                "permissions": {"contents": "write", "pull_requests": "write", "checks": "read"}},
                          timeout=20)
    response.raise_for_status()
    return response.json()["token"]


def github_config() -> tuple[str, str]:
    repo = os.environ["AIIVE_GITHUB_REPOSITORY"]
    base = os.environ.get("AIIVE_GITHUB_BASE_BRANCH", "main")
    if not re.fullmatch(r"[\w-][\w.-]*/[\w-][\w.-]*", repo) or not re.fullmatch(r"[\w-][\w./-]*", base):
        raise ValueError("invalid_publisher_configuration")
    return repo, base


def commit_candidate(remote: str, base: str, branch: str, source: str, tree: str, patch: bytes,
                     token: str, expected_head: str | None) -> str:
    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_COUNT": "1",
           "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader",
           "GIT_CONFIG_VALUE_0": f"Authorization: Basic {auth}"}
    with tempfile.TemporaryDirectory(prefix="aiive-publisher-") as temp:
        def git(*args: str, data: bytes | None = None, check: bool = True) -> str:
            result = subprocess.run(["git", *args], cwd=temp, env=env, input=data, capture_output=True, timeout=120)
            if check and result.returncode:
                raise HTTPException(409, f"publisher_git_{args[0]}_failed")
            return result.stdout.decode("utf-8").strip()

        git("clone", "--bare", "--single-branch", "--branch", base, "--filter=blob:none", "--no-tags", remote, ".")
        if git("merge-base", source, f"refs/heads/{base}", check=False) != source:
            raise HTTPException(409, "source_commit_not_on_target_branch")
        git("read-tree", source)
        git("apply", "--cached", "--whitespace=nowarn", "-", data=patch)
        if git("write-tree") != tree:
            raise HTTPException(409, "published_tree_does_not_match_candidate")
        paths = git("diff", "--cached", "--no-renames", "--name-only", "-z", source).rstrip("\0").split("\0")
        for path in paths:
            if excluded_source_path(PurePosixPath(path)) or path.lower().startswith(".github/workflows/"):
                raise HTTPException(409, "restricted_publish_path")
        ref = f"refs/heads/{branch}"
        listing = git("ls-remote", "--heads", "origin", ref)
        parent = source
        marker = f"AIive task {branch.removeprefix('aiive/task-')}\n\nSource-Commit: {source}"
        if listing:
            head = listing.split()[0]
            git("fetch", "--no-tags", "origin", ref)
            if git("show", "-s", "--format=%B", head) != marker:
                raise HTTPException(409, "task_branch_modified_externally")
            if git("rev-parse", f"{head}^{{tree}}") == tree:
                return head
            if head != expected_head:
                raise HTTPException(409, "task_branch_head_changed")
            parent = head
        elif expected_head:
            raise HTTPException(409, "task_branch_removed")
        head = git("-c", "user.name=AIive Worker", "-c", "user.email=worker@aiive.local",
                   "commit-tree", tree, "-p", parent, "-m", marker)
        # An explicit lease also protects a concurrently created or deleted task branch.
        git("push", "--no-verify", f"--force-with-lease={ref}:{parent if listing else ''}", "origin", f"{head}:{ref}")
        return head


def find_pr(api: httpx.Client, repo: str, base: str, branch: str) -> dict[str, Any]:
    response = api.get("pulls", params={"head": f"{repo.split('/')[0]}:{branch}", "base": base,
                                        "state": "all", "sort": "created", "direction": "desc", "per_page": 1})
    response.raise_for_status()
    return next(iter(response.json()), {})


def receipt(repo: str, pr: dict[str, Any]) -> dict[str, Any]:
    number = int(pr["number"])
    return {"ok": True, "repository": repo, "number": number, "url": f"https://github.com/{repo}/pull/{number}",
            "head": pr["head"]["sha"], "state": "merged" if pr.get("merged_at") else pr["state"],
            "merge_commit": pr.get("merge_commit_sha") if pr.get("merged_at") else None}


def github_request(task: str, request: PublishRequest | None = None) -> dict[str, Any]:
    repo, base = github_config()
    branch = f"aiive/task-{task}"
    frozen = None
    if request:
        if request.patch_base64 is not None:
            frozen = candidate_from_request(request)
        elif request.workspace_hash:
            frozen = candidate(task, request.workspace_hash)
        else:
            raise HTTPException(422, "publish_input_required")
    token = installation_token(repo)
    with httpx.Client(base_url=f"https://api.github.com/repos/{repo}/",
                      headers={"Authorization": f"Bearer {token}"}, timeout=25) as api:
        pr = find_pr(api, repo, base, branch)
        if request and frozen:
            if pr and pr["state"] != "open":
                raise HTTPException(409, "task_pull_request_closed")
            head = commit_candidate(f"https://github.com/{repo}.git", base, branch, *frozen, token, request.expected_head)
            if not pr:
                response = api.post("pulls", json={"head": branch, "base": base, "draft": True,
                                                   "title": f"AIive 自开发任务 {task}",
                                                   "body": f"任务 `{task}` · 已通过定向验证。\n\n基线 `{frozen[0]}`。"})
                if response.status_code == 422:
                    pr = find_pr(api, repo, base, branch)
                if not pr:
                    response.raise_for_status()
                    pr = response.json()
            return {**receipt(repo, pr), "head": head}
        if not pr:
            raise HTTPException(404, "task_pull_request_not_found")
        result = receipt(repo, pr)
        runs: dict[int, dict[str, Any]] = {}
        page = 1
        total = 0
        while True:
            response = api.get(f"commits/{result['head']}/check-runs", params={"per_page": 100, "page": page})
            response.raise_for_status()
            checks = response.json()
            total = max(total, checks["total_count"])
            batch = checks["check_runs"]
            runs.update((row["id"], row) for row in batch)
            if len(batch) < 100 or page * 100 >= total:
                break
            page += 1

        def priority(row: dict[str, Any]) -> int:
            if row["status"] != "completed":
                return 1
            return 2 if row["conclusion"] in {"success", "neutral", "skipped"} else 0

        ordered = sorted(runs.values(), key=priority)
        result["checks"] = [{"name": row["name"], "status": row["status"], "conclusion": row["conclusion"],
                             "url": row.get("html_url")}
                            for row in ordered[:100]]
        result["checks_total"] = total
        result["checks_truncated"] = total > len(result["checks"])
        if ordered and priority(ordered[0]) == 0:
            result["ci"] = "failed"
        elif ordered and len(runs) == total and priority(ordered[0]) == 2:
            result["ci"] = "passed"
        else:
            result["ci"] = "pending"
        for row in ordered:
            if row["conclusion"] in {"failure", "timed_out"} and row["output"]["annotations_count"]:
                annotations = api.get(f"check-runs/{int(row['id'])}/annotations", params={"per_page": 10})
                annotations.raise_for_status()
                result["failure_annotations"] = [{"path": item["path"], "line": item["start_line"],
                                                  "message": item["message"][:1500]} for item in annotations.json()]
                break
        return result


def dispatch(task: str, request: PublishRequest | None = None) -> dict[str, Any]:
    try:
        return github_request(task, request)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"github_http_{exc.response.status_code}") from None
    except (httpx.RequestError, subprocess.TimeoutExpired):
        raise HTTPException(503, "publisher_connection_failed") from None
    except (KeyError, ValueError, OSError, jwt.PyJWTError):
        raise HTTPException(503, "publisher_configuration_or_candidate_unavailable") from None


@app.post("/tasks/{task}/pr")
def publish(task: TaskId, request: PublishRequest) -> dict[str, Any]:
    return dispatch(task, request)


@app.get("/tasks/{task}/pr")
def status(task: TaskId) -> dict[str, Any]:
    return dispatch(task)
