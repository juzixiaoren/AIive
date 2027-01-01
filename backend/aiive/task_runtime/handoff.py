"""Bind bounded handoff notes to visible, same-thread source material."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from sqlalchemy import ColumnElement, and_, case, func, literal, or_

from aiive.core.redaction import redact_credentials
from aiive.db.models import AgentTask, Attachment, Event, TaskArtifact, TaskEvidence, TurnRecord
from aiive.forget.durable_sources import persist_sources, references_visible
from aiive.forget.source_policy import blocked_durable_references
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


def _conversation_message() -> ColumnElement[bool]:
    """Internal wakeups share the user_message event type with real user input."""
    return or_(
        Event.event_type == "llm_response",
        and_(Event.event_type == "user_message",
             func.coalesce(Event.payload["message_source"].as_string(), "user") == "user"),
    )


def visible_message(db: Session, task: AgentTask, reference: HandoffReference) -> Event | None:
    event = db.query(Event).filter(Event.id == reference.id, Event.thread_id == task.thread_id,
                                   _conversation_message()).one_or_none()
    return event if event and references_visible(db, {"event": [event.id]}) else None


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


def conversation_origin(task: AgentTask) -> str | None:
    value = (task.task_state or {}).get("source_message_id")
    return value if isinstance(value, str) and task.source_turn_record_id else None


def bind_conversation_origin(db: Session, task: AgentTask) -> None:
    turn = db.get(TurnRecord, task.source_turn_record_id) if task.source_turn_record_id else None
    if turn is None or turn.source != "user" or not turn.request_event_id:
        return
    event = visible_message(db, task, HandoffReference(kind="message", id=turn.request_event_id))
    if event is None or event.event_type != "user_message" or event.turn_id != turn.turn_id:
        return
    task.task_state = {**(task.task_state or {}), "source_message_id": event.id}
    persist_sources(db, "agent_task", task.id, {"event_ids": [event.id]})


def source_attachments(db: Session, task: AgentTask, event_ids: list[str]) -> list[dict[str, Any]]:
    from aiive.runtime.attachments import visible_rows

    # Explicit references can precede the recent history window.
    selected = (task.task_state or {}).get("required_attachment_ids")
    if not selected and not event_ids:
        return []
    rows = db.query(Attachment).filter(
        Attachment.thread_id == task.thread_id,
        Attachment.id.in_(selected) if selected else Attachment.event_id.in_(event_ids),
    ).order_by(Attachment.created_at.desc(), Attachment.id.desc()).limit(20).all()
    return [{"id": row.id, "message_id": row.event_id, "name": row.filename, "mime": row.mime, "size": row.size}
            for row in visible_rows(db, rows)]


def source_history(
    db: Session, task: AgentTask, *, max_chars: int, max_messages: int,
) -> list[dict[str, Any]]:
    """来源会话中截至委派消息的可见用户消息，以及它们所回答的主 Agent 提问（时间正序）。

    在字符预算内保留最近的原文；更早的内容由 Worker 通过 task_find_sources /
    task_read_handoff_message 查阅，不在这里截断丢弃后遗忘。
    """
    turn = db.get(TurnRecord, task.source_turn_record_id) if task.source_turn_record_id else None
    anchor = db.get(Event, turn.request_event_id) if turn is not None and turn.request_event_id else None
    if anchor is None or anchor.thread_id != task.thread_id:
        return []
    # Only an explicitly self-contained delegation with a bound user message
    # can skip earlier turns. The original message still follows normal visibility and paging.
    initial = (task.task_brief or {}).get("initial_input") or {}
    standalone = initial.get("standalone") and conversation_origin(task) == anchor.id
    rows = db.query(
        Event.id, Event.event_type, func.substr(Event.payload["content"].as_string(), 1, max_chars + 1),
    ).filter(
        Event.thread_id == task.thread_id, _conversation_message(),
        Event.id == anchor.id if standalone else or_(Event.created_at < anchor.created_at,
            and_(Event.created_at == anchor.created_at, Event.id <= anchor.id)),
    ).order_by(Event.created_at.desc(), Event.id.desc()).limit(200).all()
    blocked = blocked_durable_references(db, {"event": [row.id for row in rows]})
    selected: list[dict[str, Any]] = []
    used = 0
    user_count = 0
    next_user_visible = False
    for identity, kind, content in rows:
        visible = ("event", identity) not in blocked
        user = kind == "user_message"
        include = visible and (user or next_user_visible)
        next_user_visible = user and visible
        if not include:
            continue
        item: dict[str, Any] = {"id": identity, "role": "user" if user else "assistant", "content": str(content or "")}
        if used >= max_chars:
            break
        if item["role"] == "user":
            if user_count >= max_messages:
                break
            user_count += 1
        remaining = max_chars - used
        if len(item["content"]) > remaining:
            if not selected:
                item["content"], item["truncated"] = item["content"][:remaining], True
                selected.append(item)
            break
        selected.append(item)
        used += len(item["content"])
    selected.reverse()
    return selected


def _source_terms(query: str) -> list[str]:
    # Preserve identifiers and URLs. Do not require an entire natural-language
    # tool query to occur verbatim in a single historical message.
    return list(dict.fromkeys(re.findall(r"[^\s,，、;；|]+", query[:512].lower())))[:12]


def _source_excerpt(content: str, terms: list[str]) -> str:
    safe = redact_credentials(content) or ""
    text = safe.lower()
    hits = [text.find(word) for word in terms if word in text]
    start = max(0, min(hits) - 80) if hits else 0
    return ("…" if start else "") + safe[start:start + 400]


def _source_match(text: ColumnElement[str], terms: list[str]) -> tuple[ColumnElement[bool], ColumnElement[int]]:
    matches = [text.contains(word, autoescape=True) for word in terms]
    rank: ColumnElement[int] = literal(0)
    for hit in matches:
        rank = rank + case((hit, 1), else_=0)
    return or_(*matches), rank.desc()


def find_sources(db: Session, task: AgentTask, *, kind: str, query: str, offset: int) -> dict[str, object]:
    from aiive.forget.concurrency import acquire_forget_shared_lock

    acquire_forget_shared_lock(db)
    if conversation_origin(task) is None or not TaskReadRepository(db).task_visible(task):
        return {"items": [], "next_offset": None}
    terms = _source_terms(query)
    # Filter before pagination. An empty query still browses in reverse chronological
    # order. Keep visibility checks and provenance binding on returned rows.
    size = 30
    if kind == "task":
        tasks = db.query(AgentTask).filter(
            AgentTask.thread_id == task.thread_id, AgentTask.id != task.id, AgentTask.parent_task_id.is_(None),
        )
        if terms:
            match, order = _source_match(func.lower(AgentTask.id + " " + AgentTask.title + " " + AgentTask.goal), terms)
            tasks = tasks.filter(match).order_by(order)
        rows = tasks.order_by(
            AgentTask.created_at.desc(), AgentTask.id.desc(),
        ).offset(offset).limit(size + 1).all()
        visible = TaskReadRepository(db).task_visible_many(rows[:size])
        items = [{"id": row.id, "title": redact_credentials(row.title) or "", "status": row.status} for row in rows[:size]
                 if row.id in visible]
        inherit_sources(db, "agent_task", task.id, [("agent_task", str(item["id"])) for item in items])
        more = len(rows) > size
    else:
        messages = db.query(Event).filter(
            Event.thread_id == task.thread_id, _conversation_message(),
        )
        if terms:
            match, order = _source_match(func.lower(Event.payload["content"].as_string()), terms)
            messages = messages.filter(match).order_by(order)
        events = messages.order_by(
            Event.created_at.desc(), Event.id.desc(),
        ).offset(offset).limit(size + 1).all()
        blocked = blocked_durable_references(db, {"event": [event.id for event in events[:size]]})
        items = []
        for event in events[:size]:
            if ("event", event.id) not in blocked:
                content = str((event.payload or {}).get("content") or "")
                items.append({"id": event.id, "role": event.event_type, "summary": _source_excerpt(content, terms)})
        persist_sources(db, "agent_task", task.id, {"event_ids": [item["id"] for item in items]})
        more = len(events) > size
    return {"items": items, "next_offset": offset + size if more else None}
