"""Bind bounded handoff notes to visible, same-thread source material."""
from __future__ import annotations

from typing import TYPE_CHECKING

from aiive.db.models import AgentTask, Event, TaskArtifact, TaskEvidence
from aiive.forget.durable_sources import persist_sources, references_visible
from aiive.task_runtime.read_repository import TaskReadRepository, inherit_sources
from aiive.task_runtime.schemas import HandoffContext, HandoffReference

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


def all_references(context: HandoffContext) -> set[tuple[str, str]]:
    refs = list(context.references)
    for field in ("decisions", "relevant_facts", "user_constraints", "rejected_alternatives", "previous_attempts"):
        for note in getattr(context, field):
            refs.extend(note.sources)
    return {(ref.kind, ref.id) for ref in refs}


def declared_reference(task: AgentTask, kind: str, identity: str) -> bool:
    for raw in ((task.task_brief or {}).get("handoff_context"), (task.task_state or {}).get("worker_handoff")):
        if raw and (kind, identity) in all_references(HandoffContext.model_validate(raw)):
            return True
    return False


def file_owner(reader: TaskReadRepository, task: AgentTask, kind: str, identity: str) -> str | None:
    row = reader.db.get(TaskEvidence if kind == "evidence" else TaskArtifact, identity)
    if row is None:
        return None
    parent = reader.get_task(row.task_id)
    if parent is None or parent.thread_id != task.thread_id:
        return None
    getter = reader.get_evidence if kind == "evidence" else reader.get_artifact
    return parent.id if getter(parent.id, identity) is not None else None


def visible_message(db: Session, task: AgentTask, reference: HandoffReference) -> Event | None:
    event = db.get(Event, reference.id)
    if (event is not None and event.thread_id == task.thread_id
            and event.event_type in {"user_message", "llm_response"}
            and references_visible(db, {"event": [reference.id]})):
        return event
    return None


def bind_references(db: Session, task: AgentTask, context: HandoffContext) -> None:
    from aiive.forget.concurrency import acquire_forget_shared_lock

    acquire_forget_shared_lock(db)
    reader = TaskReadRepository(db)
    parents = []
    event_ids = []
    for kind, identity in sorted(all_references(context)):
        if kind == "message":
            if visible_message(db, task, HandoffReference(kind="message", id=identity)) is None:
                raise ValueError("handoff_message_unavailable")
            event_ids.append(identity)
        else:
            owner = file_owner(reader, task, kind, identity)
            if owner is None:
                raise ValueError("handoff_task_file_unavailable")
            parents.append((f"task_{kind}", identity))
    persist_sources(db, "agent_task", task.id, {"event_ids": event_ids})
    inherit_sources(db, "agent_task", task.id, parents)
