"""Create scoped child tasks and retrieve their durable results."""
from __future__ import annotations

from typing import Any

from aiive.db.models import AgentTask, AgentTaskEvent, TaskArtifact, TaskEvidence
from aiive.task_runtime.handoff import conversation_origin, declared_reference, file_owner, visible_message
from aiive.task_runtime.read_repository import TaskReadRepository, inherit_sources
from aiive.task_runtime.repository import TERMINAL_TASK_STATES, TaskRepository
from aiive.tools.page_limits import WORKER_CONTEXT_PAGE_CHARS
from aiive.task_runtime.report_pages import report_page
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
    if (parent.task_brief or {}).get("scope", {}).get("capability_policy") == "explicit":
        raise ValueError("subdelegation_not_allowed")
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
            allowed = conversation_origin(parent) or declared_reference(parent, "message", reference.id)
            if not allowed or visible_message(repo.db, parent, reference) is None:
                raise ValueError("subagent_context_message_unavailable")
        else:
            owner = file_owner(reader, parent, reference.kind, reference.id)
            if owner is None or (owner != parent.id and not declared_reference(parent, reference.kind, reference.id)):
                raise ValueError("subagent_context_file_unavailable")

    brief = TaskBrief.model_validate(parent.task_brief)
    brief.scope.allow_secrets = False
    # Child tools may use server-managed resources granted to the parent, but
    # the parent's injected environment may contain user-scoped credentials.
    brief.scope.env = {}
    brief.scope.read_only = brief.scope.read_only or read_only
    child = repo.create_task(
        thread_id=parent.thread_id, goal=goal, parent_task=parent, delegation_id=delegation_id,
        target_node_id=parent.target_node_id, priority=parent.priority,
        task_brief={
            "scope": brief.scope.model_dump(mode="json"),
            "constraints": brief.constraints,
            "handoff_context": HandoffContext(references=context_refs).model_dump(mode="json"),
            "initial_input": {"expected_result": expected_result,
                              "user_timezone": brief.initial_input.get("user_timezone")},
        },
    )
    parent.task_state = {**(parent.task_state or {}), "has_subagents": True}
    return {"ok": True, **_state(child)}


def subagent_progress(reader: TaskReadRepository, parent: AgentTask, *, lock: bool = False) -> list[dict[str, Any]]:
    """Keep questions and status visible even when an earlier watch receipt was compacted."""
    query = reader.db.query(AgentTask).filter_by(parent_task_id=parent.id).order_by(AgentTask.id)
    children = query.populate_existing().with_for_update().all() if lock else query.all()
    visible = reader.task_visible_many(children)
    updates: list[dict[str, Any]] = []
    for child in children:
        if child.id not in visible:
            continue
        update: dict[str, Any] = {"subagent_id": child.id, "title": child.title, "status": child.status}
        question = pending_question(reader, child)
        if question is not None:
            update.update(question=question.payload["question"], question_sequence=question.sequence)
        updates.append(update)
    return updates


def pending_question(reader: TaskReadRepository, child: AgentTask) -> AgentTaskEvent | None:
    if child.status != "blocked_user" or (child.task_state or {}).get("resume_requirements"):
        return None
    events = reader.signals(child.id, [
        "task_blocked_user", "task_watching", "task_execution_paused", "user_input_received", "parent_input_received",
    ], limit=1)
    return events[0] if events and events[0].event_type == "task_blocked_user" else None


def answer_subagent(
    repo: TaskRepository, parent: AgentTask, identity: str, question_sequence: int, answer: str,
) -> dict[str, Any]:
    child = repo.get_task(identity, for_update=True)
    if child is None or child.parent_task_id != parent.id:
        raise ValueError("subagent_unavailable")
    question = pending_question(TaskReadRepository(repo.db), child)
    if question is None or question.sequence != question_sequence:
        raise ValueError("subagent_question_changed")
    inherit_sources(repo.db, "agent_task", child.id, [("agent_task", parent.id)])
    repo.append_event(child.id, "parent_input_received", {
        "content": answer, "question_sequence": question.sequence,
    }, visibility="internal")
    repo.transition_task(child, "queued")
    repo.enqueue_run(child, trigger="parent_input")
    repo.checkpoint(child.id, reason="parent_input")
    return {"ok": True, "state_changed": True, **_state(child)}


def subagent_result(repo: TaskRepository, parent: AgentTask, identity: str, cursor: str = "") -> dict[str, Any]:
    reader = TaskReadRepository(repo.db)
    child = reader.get_task(identity)
    if child is None or child.parent_task_id != parent.id:
        raise ValueError("subagent_unavailable")
    payload = {"ok": True, **_state(child)}
    if child.status not in TERMINAL_TASK_STATES:
        question = pending_question(reader, child)
        if question:
            inherit_sources(repo.db, "agent_task", parent.id, [("agent_task_event", question.id)])
            payload.update(question=question.payload["question"], question_sequence=question.sequence,
                           instruction="根据已知信息用 task_answer_subagent 回复，需用户决定时先用 task_ask_user。")
        return payload
    report = child.report or {}
    page = report_page(child.id, str(report.get("summary") or ""), limit=WORKER_CONTEXT_PAGE_CHARS, cursor=cursor)
    if cursor:
        inherit_sources(repo.db, "agent_task", parent.id, [("agent_task", child.id)])
        payload["result"] = {"conclusions": page["content"], "next_cursor": page["next_cursor"]}
        return payload
    # A report may explicitly select older receipts. Lead with verification
    # references and use list_task_files for the rest of the history.
    cited = [ref for claim in report.get("verification") or [] for ref in claim.get("refs", [])]
    references = list(dict.fromkeys([*cited, *(report.get("evidence_refs") or [])]))[:12]
    if references:
        rows = repo.db.query(TaskEvidence).filter(TaskEvidence.task_id == child.id,
                                                TaskEvidence.id.in_(references)).all()
        evidence = sorted(reader.filter_children("task_evidence", rows), key=lambda item: references.index(item.id))
    else:
        evidence = reader.recent_evidence(child.id, 12)
    artifacts = reader.delivery_artifacts(child)
    actions = [item for item in reader.actions(child.id, 12)
               if item.status == "succeeded" and isinstance(item.arguments.get("path"), str)]
    inherit_sources(repo.db, "agent_task", parent.id, [
        ("agent_task", child.id),
        *(("task_evidence", item.id) for item in evidence),
        *(("task_artifact", item.id) for item in artifacts[:12]),
        *(("agent_action", item.id) for item in actions),
    ])
    payload["result"] = {
        "expected_result": child.task_brief.get("initial_input", {}).get("expected_result"),
        "conclusions": page["content"], "next_cursor": page["next_cursor"],
        "risks": report.get("risks", []),
        "unresolved": report.get("unresolved", []),
        "verification": report.get("verification", []),
        "locations": [{"path": item.arguments["path"], "line": item.arguments.get("start_line"),
                       "action_id": item.id} for item in actions],
        "evidence": [{"id": item.id, "kind": item.kind, "size": item.content_size} for item in evidence],
        "files": {"tool": "list_task_files", "task_id": child.id},
        "artifact_count": len(artifacts),
        "artifacts": [{"id": item.id, "name": item.name, "size": item.content_size,
                       "deliverable": item.id in (report.get("artifact_refs") or [])} for item in artifacts[:12]],
    }
    return payload


def adopt_deliveries(
    repo: TaskRepository, parent: AgentTask, refs: list[str], verification: list[dict[str, Any]],
) -> list[str]:
    """After acceptance, give selected child outputs parent-local IDs without copying bytes."""
    reader = TaskReadRepository(repo.db)
    claims = [item for item in verification if item.get("method") == "artifact"]
    selected = dict.fromkeys([*refs, *(ref for item in claims for ref in item.get("refs", []))])
    adopted: dict[str, str] = {}
    for identity in selected:
        source = reader.delivery_artifact(parent.id, identity)
        if source is None:
            raise ValueError("unavailable_artifact_ref")
        if source.task_id == parent.id:
            continue
        artifact = TaskArtifact(
            task_id=parent.id, action_id=source.action_id, name=source.name,
            artifact_type=source.artifact_type, summary=source.summary,
            object_bucket=source.object_bucket, object_key=source.object_key, content_hash=source.content_hash,
            content_size=source.content_size, mime_type=source.mime_type,
        )
        repo.db.add(artifact)
        repo.db.flush()
        inherit_sources(repo.db, "task_artifact", artifact.id, [
            ("agent_task", parent.id), ("agent_task", source.task_id), ("task_artifact", source.id),
        ])
        repo.append_event(parent.id, "artifact_adopted", {
            "artifact_id": artifact.id, "source_task_id": source.task_id, "source_artifact_id": source.id,
            "source_action_id": source.action_id, "content_hash": source.content_hash,
        }, visibility="internal")
        adopted[identity] = artifact.id
    for item in claims:
        item["refs"] = [adopted.get(ref, ref) for ref in item.get("refs", [])]
    return [adopted.get(ref, ref) for ref in refs]


def _state(task: AgentTask) -> dict[str, Any]:
    return {"task_id": task.id, "subagent_id": task.id, "goal": task.goal, "title": task.title, "status": task.status,
            "delegation_id": task.delegation_id}
