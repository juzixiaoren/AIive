"""Domain tool handlers (implementation) split from builtin_tools."""

from aiive.context.run_context import RunContext
from aiive.tools.base import BaseTool, DatabaseTool

from pathlib import Path
from typing import override, Any


def _workspace(ctx: RunContext | None) -> dict[str, Any]:
    return getattr(ctx, "development_workspace", {}) or {}


def _reader(workspace: str):
    from aiive.selfdev.project_reader import ProjectReader

    return ProjectReader(Path(workspace) if workspace else None)


class CreateSelfdevPlanTool(BaseTool):
    @override
    def _run(self, goal: str = "", files: list[str] | None = None, workspace: str = "", ctx: Any = None):
        reader = _reader(workspace or _workspace(ctx).get("path", ""))
        context = reader.collect_context(goal, explicit_files=files)
        if ctx and ctx.task_id:
            return {"goal": goal, "workspace": str(reader.repo_root), "context": context.to_dict()}
        from aiive.core.llm_client import default_llm_client
        from aiive.selfdev.planner import SelfDevPlanner

        return SelfDevPlanner(default_llm_client()).plan(goal, context=context)


class ApplyPatchToInactiveSlotTool(BaseTool):
    @override
    def _run(self, operations: list[dict[str, Any]] | None = None, ctx: Any = None):
        """将补丁应用到非活跃槽位（不影响当前运行版本）。

        参数:
            operations: 操作列表，每项包含 operation、target_file、content 等字段。
                        来自 create_selfdev_plan 的 plan.operations。
        """
        from aiive.selfdev.patch_executor import PatchExecutor
        from aiive.selfdev.repair_guard import (
            CandidateSlotGuard,
            apply_candidate_patch,
            finalize_candidate_patch,
        )
        from aiive.selfdev.targeted_test_runner import TargetedTestRunner

        frozen = operations or []
        if ctx and ctx.task_id:
            from aiive.project_paths import source_root
            from aiive.tools.workspace_files import write_file

            applied = []
            for operation in frozen:
                relative = operation["target_file"]
                root = Path(_workspace(ctx).get("path") or source_root())
                target = (root / relative).resolve()
                if not target.is_relative_to(root):
                    raise ValueError("operation_outside_task_checkout")
                action = operation.get("operation", "add_file")
                if operation.get("not_allowed_yet"):
                    continue
                if action == "delete_file":
                    target.unlink()
                elif action in {"add_file", "modify_file"}:
                    write_file(str(target), operation["content"])
                else:
                    return {"ok": False, "error": "unsupported_file_operation", "operations_applied": applied}
                applied.append(relative)
            return {"operations_applied": applied, "changed": bool(applied)}
        executor = PatchExecutor()
        # 与自主修复闭环共用同一把候选代码互斥锁与候选状态标记。
        result = apply_candidate_patch(executor, frozen)
        if result.get("error") == "concurrent_repair_in_progress":
            return result
        test_report = None
        if result.get("operations_applied"):
            changed = [str(item.get("target_file", "")) for item in frozen if item.get("target_file")]
            candidate_root = Path(str(result.get("candidate_root") or ""))
            test_report = TargetedTestRunner(
                repo_root=candidate_root,
            ).run_for_changed_files(changed)
            result = {**result, "targeted_test_report": test_report}
        result["candidate_state"] = finalize_candidate_patch(
            result,
            tests_ok=isinstance(test_report, dict) and test_report.get("ok") is True,
            guard=CandidateSlotGuard(manager=getattr(executor, "_manager", None)),
            reason="targeted_tests_failed" if result.get("operations_applied") else "apply_failed",
        )
        return result


def _promote_slot(task_id: str | None) -> dict[str, Any]:
    from aiive.supervisor.client import supervisor_client_from_settings
    from aiive.supervisor.release_manager import ReleaseManager

    return ReleaseManager(client=supervisor_client_from_settings()).promote(task_id=task_id)


class PromoteSlotTool(BaseTool):
    @override
    def _run(self, ctx: Any = None):
        """健康检查通过后将非活跃槽位提升为活跃版本。

        启用 Supervisor 时切换由守护进程执行，返回 status=switch_requested；
        此时"已晋升"必须由后续读取（/api/selfdev/supervisor 或新进程状态）确认。
        """
        return _promote_slot(ctx.task_id if ctx else None)


class RunSelfdevTestsTool(BaseTool):
    @override
    def _run(self, files: list[str], workspace: str = "", ctx: Any = None):
        """Run mapped checks against the selected source tree without changing deployment state."""
        from aiive.project_paths import source_root
        from aiive.selfdev.targeted_test_runner import TargetedTestRunner
        from aiive.tools.workspace_files import resolve_path
        root = resolve_path(workspace) if workspace else Path(_workspace(ctx).get("path") or source_root())
        runner = TargetedTestRunner(repo_root=root, defer_builds=bool(_workspace(ctx)))
        report = runner.run_for_changed_files(list(files or []))
        tests_ok = bool(report.get("ok") is True)
        result = {
            "ok": tests_ok,
            "changed_files": list(files or []),
            "targeted_test_report": report,
            "status": "tests_passed" if tests_ok else (
                "tests_deferred" if report.get("status") == "deferred" else
                "tests_skipped" if report.get("status") == "tests_skipped" else "tests_failed"
            ),
        }
        # 测试、PR 发布与部署彼此独立：真实源码测试不假设非活跃槽位已有候选。
        return result


def build_publish_payload(
    expected_head: str | None = None, *, paths: list[str] | None = None, frozen_base: str = "",
    checkout: str = "",
) -> dict[str, Any]:
    """从真实源码目录冻结本次发布的 Git 补丁，不依赖候选工作区。"""
    import base64
    import hashlib
    import os
    import re
    import subprocess

    from aiive.project_paths import source_root
    from aiive.selfdev.git_candidate import (
        MAX_PATCH_BYTES, SELFDEV_BRANCH, MergeConflict, build_merged_patch, cumulative_patch,
    )
    from aiive.selfdev.development import source_changes
    from aiive.task_runtime.worktree import run_git

    root = Path(checkout) if checkout else source_root()
    try:
        # 验收时只用本次发布的基线重算补丁，不依赖远端此刻的 main。
        base = frozen_base
        if not base:
            target = os.environ.get("AIIVE_GITHUB_BASE_BRANCH", "main")
            if not re.fullmatch(r"[\w-][\w./-]*", target):
                return {"ok": False, "error": "github_target_branch_invalid"}
            # 源码目录可能只是运行槽位的文件副本。先确认 Git 根和命名远端，
            # 避免使用上级仓库，或把不存在的 origin 当成 URL 发起网络请求。
            top = run_git(["rev-parse", "--show-toplevel"], root, check=False)
            if (top.returncode or Path(top.stdout.strip()).resolve() != root.resolve()
                    or run_git(["remote", "get-url", "origin"], root, check=False).returncode):
                return {"ok": False, "error": "github_target_tip_unavailable",
                        "instruction": "检查 runtime.canonical_source_root 是否为 Git 仓库根目录，使用 git remote -v 核对 origin。"}
            listing = run_git(
                ["-c", "credential.interactive=false", "ls-remote", "--exit-code", "--heads", "origin", f"refs/heads/{target}"],
                root, check=False,
            )
            remote = listing.stdout.split()
            if listing.returncode or not remote or not re.fullmatch(r"[0-9a-f]{40}", remote[0]):
                return {"ok": False, "error": "github_target_tip_unavailable",
                        "instruction": f"确认 origin 可访问、已登录并且远端分支 {target} 存在。"}
            base = remote[0]
            if run_git(["cat-file", "-e", f"{base}^{{commit}}"], root, check=False).returncode:
                fetched = run_git(["-c", "credential.interactive=false", "fetch", "--no-tags", "origin", base], root, check=False)
                if fetched.returncode:
                    return {"ok": False, "error": "github_target_commit_unavailable"}
        local_head = run_git(["rev-parse", "HEAD"], root, check=True).stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{40}", local_head):
            return {"ok": False, "error": "github_source_commit_unknown"}
        ancestor = run_git(["merge-base", local_head, base], root, check=False)
        if ancestor.returncode:
            return {"ok": False, "error": "github_common_ancestor_unavailable"}
        merge_base = ancestor.stdout.strip()
        changed = [name for name in source_changes(root, merge_base)
                   if not name.lower().startswith(".github/workflows/")]
        previous = expected_head if paths is not None else None
        if previous:
            fetched = run_git(["-c", "credential.interactive=false", "fetch", "--no-tags", "origin",
                               f"refs/heads/{SELFDEV_BRANCH}"], root, check=False)
            if fetched.returncode or run_git(["rev-parse", "FETCH_HEAD"], root, check=True).stdout.strip() != previous:
                return {"ok": False, "error": "task_branch_head_changed",
                        "instruction": "先查询累计 PR 最新版本并核对差异。"}
        if paths is not None:
            eligible = set(changed)
            if previous:
                # Include deliberate reversions of files introduced in an earlier PR revision.
                prior = run_git(["diff", "--name-only", "-z", "--no-renames", f"{previous}^", previous, "--"],
                                root, check=True)
                eligible.update(name for name in prior.stdout.split("\0") if name)
            if not paths or not set(paths).issubset(eligible):
                return {"ok": False, "error": "github_invalid_publication_paths",
                        "paths": sorted(set(paths) - eligible),
                        "instruction": "仅列出本次要发布的、相对仓库根目录的变更文件路径。"}
            selected = set(paths)
            changed = [name for name in changed if name in selected]
        if not changed and not previous:
            return {"ok": False, "error": "github_no_git_changes"}
        try:
            patch, tree = build_merged_patch(root, merge_base, base, changed)
            if previous and paths:
                patch, tree = cumulative_patch(root, base, previous, tree, paths)
        except MergeConflict as conflict:
            return {"ok": False, "error": "github_publish_merge_conflict", "paths": conflict.paths[:20]}
        if not patch:
            return {"ok": False, "error": "github_no_git_changes"}
        if len(patch) > MAX_PATCH_BYTES:
            return {"ok": False, "error": "github_patch_too_large"}
    except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return {"ok": False, "error": "github_patch_creation_failed"}
    payload = {
        "source_commit": base,
        "tree": tree,
        "patch_sha256": hashlib.sha256(patch).hexdigest(),
        "patch_base64": base64.b64encode(patch).decode("ascii"),
    }
    if expected_head:
        payload["expected_head"] = expected_head
    return payload


def _github_task_request(ctx: RunContext | None, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    import os
    import re

    import httpx

    task_id = ctx.task_id if ctx else None
    url = os.environ.get("AIIVE_GITHUB_PUBLISHER_URL", "")
    secret = os.environ.get("AIIVE_GITHUB_PUBLISHER_SECRET", "")
    if not task_id or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", task_id):
        return {"ok": False, "error": "selfdev_task_required"}
    if not url or not secret:
        return {"ok": False, "error": "github_publisher_not_configured", "error_type": "execution_resource_missing"}
    try:
        response = httpx.request("POST" if payload else "GET", f"{url.rstrip('/')}/tasks/{task_id}/pr",
                                 headers={"Authorization": f"Bearer {secret}"}, json=payload, timeout=180)
        result = response.json()
        if not response.is_success:
            return {"ok": False, "error": result.get("detail", "publisher_request_failed")}
        return result
    except (httpx.HTTPError, ValueError):
        if payload is not None:
            return {"ok": False, "error": "github_publication_unknown", "error_type": "execution_unknown",
                    "side_effect_started": True, "outcome_known": False}
        return {"ok": False, "error": "github_publisher_unavailable", "error_type": "execution_resource_missing"}


class PublishTaskPrTool(BaseTool):
    @override
    def _run(self, expected_head: str | None = None, paths: list[str] | None = None, ctx: Any = None):
        from aiive.selfdev.development import development_status, remember_pr, workspace_tree

        workspace = _workspace(ctx)
        state = development_status(workspace) if workspace else development_status()
        if state and state.get("status") != "aligned":
            return {"ok": False, "error": "development_baseline_unverified", "development": state}
        if state and not paths:
            return {"ok": False, "error": "github_publication_paths_required",
                    "instruction": "通过 paths 明确本任务准备发布的文件。上一版 PR 的其他文件会自动保留。"}
        local_tree = workspace_tree(workspace) if workspace else None
        payload = (build_publish_payload(expected_head, paths=paths, checkout=workspace["path"])
                   if workspace else build_publish_payload(expected_head, paths=paths))
        if not payload.get("source_commit"):
            return payload
        if workspace and workspace_tree(workspace) != local_tree:
            return {"ok": False, "error": "workspace_changed_during_publication"}
        result = _github_task_request(ctx, payload)
        remember_pr(result)
        if result.get("ok"):
            digest = payload["patch_sha256"]
            result = {**result, "tree": payload["tree"], "paths": paths, "local_tree": local_tree,
                      "patch_sha256": digest, "source_commit": payload["source_commit"], "artifacts": [{
                "name": f"changes-{digest[:10]}.patch",
                "content_base64": payload["patch_base64"],
                "mime_type": "text/x-diff",
                "artifact_type": "workspace_patch",
                "summary": f"本次发布的 Git 差异，补丁 {digest[:10]}",
            }]}
        return result


class TaskPrStatusTool(BaseTool):
    @override
    def _run(self, ctx: Any = None):
        from aiive.selfdev.development import remember_pr

        result = _github_task_request(ctx)
        remember_pr(result)
        return result


class RollbackSlotTool(BaseTool):
    @override
    def _run(self):
        """回滚到上一个活跃槽位版本。

        自动检测当前活跃槽位（A/B），回退到另一个槽位。
        """
        from aiive.supervisor.client import supervisor_client_from_settings
        from aiive.supervisor.release_manager import ReleaseManager
        return ReleaseManager(client=supervisor_client_from_settings()).rollback()


class PromotionStatusTool(DatabaseTool):
    @override
    def _run(self, db: Any, ctx: Any, action_id: str):
        from aiive.db.models import AgentAction
        from aiive.supervisor.promotion_status import promotion_status
        from aiive.task_runtime.read_repository import TaskReadRepository

        action = db.get(AgentAction, action_id)
        if not ctx or not ctx.task_id or not action or action.task_id != ctx.task_id:
            raise ValueError("promotion_action_unavailable")
        if not TaskReadRepository(db).visible_child("agent_action", action):
            raise ValueError("promotion_action_unavailable")
        request_id = (action.result_summary or {}).get("promotion_request_id")
        if not isinstance(request_id, str):
            raise ValueError("promotion_has_no_supervisor_request")
        return {"request_id": request_id, "status": promotion_status(request_id)}


class RuntimeIdentityTool(BaseTool):
    @override
    def _run(self, ctx: RunContext | None = None):
        from aiive.project_paths import runtime_identity

        return runtime_identity(_workspace(ctx))
