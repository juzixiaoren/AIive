"""Connect a terminal task's observed catalog misses to an isolated SelfDev worker."""
from __future__ import annotations

from typing import Any
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy.orm import Session

from aiive.db.models import AgentTask, AgentTaskEvent
from aiive.experience.capture import known_capability
from aiive.experience.insights import CAPABILITY
from aiive.forget.durable_sources import persist_sources
from aiive.task_runtime.read_repository import TaskReadRepository, inherit_sources
from aiive.task_runtime.router import SELFDEV_TASK_TYPES


def gap_evidence(db: Session, task: AgentTask) -> dict[str, Any]:
    if task.status not in {"partial", "failed"} or task.task_type in SELFDEV_TASK_TYPES:
        return {}
    report = task.report or {}
    candidates: dict[str, str | None] = {}
    if report.get("stop_reason") == "required_capability_unavailable":
        for item in report.get("unresolved") or []:
            if isinstance(item, str) and item.startswith("capability_unavailable:"):
                candidates[item.removeprefix("capability_unavailable:")] = None
    events = db.query(AgentTaskEvent).filter(
        AgentTaskEvent.task_id == task.id, AgentTaskEvent.event_type == "tool_describe",
        AgentTaskEvent.payload["experience_classification"].as_string() == "capability_missing_from_catalog",
    ).order_by(AgentTaskEvent.sequence.desc()).limit(64).all()
    for event in TaskReadRepository(db).filter_children("agent_task_event", events):
        key = event.payload.get("capability_id")
        if isinstance(key, str):
            candidates.setdefault(key, event.id)

    allowed = (task.task_brief.get("scope") or {}).get("allowed_capabilities") or []
    missing = []
    event_ids = []
    for key, event_id in candidates.items():
        if (not CAPABILITY.fullmatch(key) or key == "no_registered_tools"
                or (allowed and key not in allowed) or known_capability(db, key)):
            continue
        missing.append(key)
        if event_id:
            event_ids.append(event_id)
        if len(missing) == 8:
            break
    # An unsuccessful global search is a diagnostic lead, not proof a tool is absent.
    unmatched_query = None
    if not missing and not allowed:
        last = db.query(AgentTaskEvent).filter(
            AgentTaskEvent.task_id == task.id,
            AgentTaskEvent.event_type.in_(("tool_search", "tool_describe")),
        ).order_by(AgentTaskEvent.sequence.desc()).first()
        if (last is not None and last.event_type == "tool_search"
                and last.payload.get("experience_classification") == "search_no_results"
                and last.payload.get("status") in {"ready", "disabled"} and not last.payload.get("namespace_ids")
                and TaskReadRepository(db).visible_child("agent_task_event", last)):
            unmatched_query = str(last.payload.get("query") or "")[:240]
            event_ids.append(last.id)
    if not missing and not unmatched_query:
        return {}
    return {
        "source_task_id": task.id, "original_goal": task.goal,
        "acceptance_criteria": task.task_brief.get("acceptance_criteria") or [],
        "constraints": task.task_brief.get("constraints") or [],
        "missing": missing, "unmatched_query": unmatched_query, "discovery_event_ids": event_ids,
    }


def prepare_gap_repair(db: Session, thread_id: str, source_id: str):
    reader = TaskReadRepository(db)
    parent = reader.get_task(source_id, for_update=True)
    if parent is None or parent.thread_id != thread_id:
        raise ValueError("task_not_found")
    repair_id = str(uuid5(NAMESPACE_URL, f"aiive:capability-gap:{source_id}"))
    if db.get(AgentTask, repair_id) is not None:
        existing = reader.get_task(repair_id)
        if existing is None or existing.thread_id != thread_id:
            raise ValueError("task_not_found")
        return parent, repair_id, {}, existing
    evidence = gap_evidence(db, parent)
    if not evidence:
        raise ValueError("no_observed_capability_gap")
    return parent, repair_id, evidence, None


def link_gap_sources(db: Session, repair_id: str, parent: AgentTask, evidence: dict[str, Any]) -> None:
    inherit_sources(db, "agent_task", repair_id, [
        ("agent_task", parent.id), ("goal_plan", parent.id),
        *(("agent_task_event", identity) for identity in evidence["discovery_event_ids"]),
    ])
    if parent.source_turn_record_id:
        persist_sources(db, "agent_task", repair_id, {"source_turn_record_id": parent.source_turn_record_id})
