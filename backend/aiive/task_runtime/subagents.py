"""Create scoped child tasks and retrieve their durable results."""
from __future__ import annotations

from typing import Any

from aiive.db.models import AgentTask
from aiive.task_runtime.handoff import declared_reference, file_owner, visible_message
from aiive.task_runtime.read_repository import TaskReadRepository, inherit_sources
from aiive.task_runtime.repository import TERMINAL_TASK_STATES, TaskRepository
from aiive.task_runtime.schemas import HandoffContext, HandoffReference, TaskBrief


def list_subagents(reader: TaskReadRepository, parent: AgentTask) -> list[dict[str, Any]]:
    rows = reader.db.query(AgentTask).filter_by(parent_task_id=parent.id).order_by(
        AgentTask.created_at.asc(), AgentTask.id.asc(),
    ).all()
    visible = reader.task_visible_many(rows)
    return [_state(child) for child in rows if child.id in visible]


def spawn_subagent(
    repo: TaskRepository, parent: AgentTask, *, delegation_id: str, goal: str,
    expected_result: str, context_refs: list[HandoffReference], read_only: bool,
) -> dict[str, Any]:
    if not goal.strip() or not expected_result.strip():
        raise ValueError("subagent_goal_and_expected_result_required")
    reader = TaskReadRepository(repo.db)
    previous = repo.db.query(AgentTask).filter_by(parent_task_id=parent.id, delegation_id=delegation_id).one_or_none()
    if previous is not None:
        if not reader.task_visible(previous):
            raise ValueError("subagent_unavailable")
        return {"ok": True, **_state(previous)}
    for reference in context_refs:
        if reference.kind == "message":
            allowed = declared_reference(parent, "message", reference.id) or (
                (parent.task_state or {}).get("source_message_id") == reference.id
            )
            if not allowed or visible_message(repo.db, parent, reference) is None:
                raise ValueError("subagent_context_message_unavailable")
        else:
            owner = file_owner(reader, parent, reference.kind, reference.id)
            if owner is None or (owner != parent.id and not declared_reference(parent, reference.kind, reference.id)):
                raise ValueError("subagent_context_file_unavailable")

    brief = TaskBrief.model_validate(parent.task_brief)
    brief.scope.read_only |= read_only
    brief.scope.allow_secrets = False
    brief.scope.approve_outside_workspace = False
    # Child tools may use server-managed resources granted to the parent, but
    # the parent's injected environment may contain user-scoped credentials.
    brief.scope.env = {}
    if brief.scope.read_only:
        for workspace in brief.workspace_requests:
            workspace.access = "read_only"
    child = repo.create_task(
        thread_id=parent.thread_id, goal=goal, parent_task=parent, delegation_id=delegation_id,
        target_node_id=parent.target_node_id, priority=parent.priority,
        task_brief={
            "scope": brief.scope.model_dump(mode="json"),
            "workspace_requests": [item.model_dump(mode="json") for item in brief.workspace_requests],
            "constraints": brief.constraints,
            "handoff_context": HandoffContext(references=context_refs).model_dump(mode="json"),
            "initial_input": {"expected_result": expected_result,
                              "user_timezone": brief.initial_input.get("user_timezone")},
        },
    )
    return {"ok": True, **_state(child)}


def subagent_result(repo: TaskRepository, parent: AgentTask, identity: str) -> dict[str, Any]:
    reader = TaskReadRepository(repo.db)
    child = reader.get_task(identity)
    if child is None or child.parent_task_id != parent.id:
        raise ValueError("subagent_unavailable")
    payload = {"ok": True, **_state(child)}
    if child.status not in TERMINAL_TASK_STATES:
        return payload
    evidence = reader.recent_evidence(child.id, 12)
    artifacts = reader.artifacts(child.id, 12)
    actions = [item for item in reader.actions(child.id, 12)
               if item.status == "succeeded" and isinstance(item.arguments.get("path"), str)]
    report = child.report or {}
    inherit_sources(repo.db, "agent_task", parent.id, [
        ("agent_task", child.id),
        *(("task_evidence", item.id) for item in evidence),
        *(("task_artifact", item.id) for item in artifacts),
        *(("agent_action", item.id) for item in actions),
    ])
    payload["result"] = {
        "expected_result": child.task_brief.get("initial_input", {}).get("expected_result"),
        "conclusions": str(report.get("summary") or "")[:12_000],
        "risks": report.get("risks", []),
        "unresolved": report.get("unresolved", []),
        "verification": report.get("verification", []),
        "locations": [{"path": item.arguments["path"], "line": item.arguments.get("start_line"),
                       "action_id": item.id} for item in actions],
        "evidence": [{"id": item.id, "summary": item.summary[:800]} for item in evidence],
        "artifacts": [{"id": item.id, "name": item.name, "summary": item.summary[:500]} for item in artifacts],
    }
    return payload


def _state(task: AgentTask) -> dict[str, Any]:
    return {"task_id": task.id, "goal": task.goal, "title": task.title, "status": task.status,
            "delegation_id": task.delegation_id}
