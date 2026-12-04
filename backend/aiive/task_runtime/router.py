"""Persistent task creation and authorized workspace requests."""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from aiive.task_runtime.schemas import TaskBrief


def normalize_task_brief(goal: str, raw: dict[str, Any] | None) -> TaskBrief:
    brief = dict(raw or {})
    scope = dict(brief.get("scope") or {})
    if "allowed_capabilities" in scope and "capability_policy" not in scope:
        scope["capability_policy"] = "restricted"
    scope.setdefault("resolve_roots", "allowed_roots" not in scope)
    scope.setdefault("resolve_network", "allow_network" not in scope)
    brief["scope"] = scope
    normalized = TaskBrief.model_validate({**brief, "goal": goal.strip()})
    normalized.verification_contract = normalized.verification_contract.cover(normalized.acceptance_criteria)
    return normalized


def protected_workspace_request() -> dict[str, str]:
    from aiive.project_paths import source_root

    return {"resource": "git_repository", "root": str(source_root()),
            "isolation": "git_worktree", "access": "read_write"}


def enqueue_selfdev_task(
    db: Session, goal: str, *, files: list[str] | None = None, promote: bool = False, publish_pr: bool = False,
    acceptance_criteria: list[str] | None = None, initial_input: dict[str, Any] | None = None,
):
    from aiive.runtime.conversation_state import get_current_thread_id
    from aiive.task_runtime.repository import TaskRepository

    workspace = protected_workspace_request()
    return TaskRepository(db).create_task(
        thread_id=get_current_thread_id(db), goal=goal,
        task_brief={
            "acceptance_criteria": acceptance_criteria or [],
            "workspace_requests": [workspace],
            "scope": {"allowed_roots": [workspace["root"]]},
            "initial_input": {**(initial_input or {}), "files": files or [], "promote_requested": promote,
                              **({"publish_pr_requested": True} if publish_pr else {})},
        },
    )
