"""Bounded, source-linked observations of execution. Raw recall never activates a Skill."""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, override

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from aiive.config import settings
from aiive.context.run_context import RunContext
from aiive.tools.base import DatabaseTool
from aiive.db.models import AgentAction, AgentTask, Event, ExperienceEpisode, ExperienceSignal
from aiive.experience.capture import POSITIVE, episode_visible, result_for, signals_by_episode, utc, visible_episodes
from aiive.experience.families import match_terms
from aiive.experience.insights import independent_key
from aiive.memory.embedding_provider import EmbeddingProviderError
from aiive.memory.vector_projection import build_embedding_provider, embedding_model_identity
from aiive.retrieval.index_tokenizer import tokenize_for_index
from aiive.retrieval.retrieval_index import RetrievalIndexManager

logger = logging.getLogger(__name__)
TOOL_TRACE_VERSION = 2


def episode_version(row: ExperienceEpisode) -> int:
    return int(utc(row.completed_at).timestamp() * 1_000_000)


def _trajectory(db: Session, row: ExperienceEpisode) -> dict[str, Any]:
    if row.kind == "turn":
        request = db.get(Event, row.refs.get("request_event_id"))
        goal = str(request.payload.get("content") or "") if request else ""
        from aiive.experience.capture import add_signal
        from aiive.experience.tool_trajectory import turn_tool_trace
        from aiive.forget.durable_sources import persist_sources

        identities = set(row.refs.get("event_ids", []))
        turn_id = request.turn_id if request else None
        actions = db.query(Event).filter_by(thread_id=row.thread_id, turn_id=turn_id).filter(
            Event.event_type.in_(("tool_call", "tool_result")),
        ).order_by(Event.turn_event_index, Event.id)
        trace = turn_tool_trace([event for event in actions if event.id in identities]) if turn_id else turn_tool_trace([])
        attempts = trace.attempts
        for event, kind, details in trace.signals:
            signal = add_signal(db, row, kind, event.id, details, created_at=event.created_at)
            persist_sources(db, "experience_signal", signal.id, details)
        reply = db.get(Event, row.refs.get("assistant_event_id"))
        outcome = str(reply.payload.get("content") or "")[:240] if reply else ""
    else:
        task = db.get(AgentTask, row.source_id)
        if task is None:
            return {}
        goal = task.goal
        outcome = str((task.report or {}).get("summary") or "")[:240]
        actions = db.query(AgentAction).filter_by(task_id=task.id)
        from aiive.experience.capture import add_signal

        for action in actions.filter_by(capability_id="report_harness_issue", status="succeeded"):
            if action.id in row.refs.get("action_ids", []):
                add_signal(db, row, "harness_issue", action.id, {"source_type": "agent_action"},
                           created_at=action.completed_at)
        newest = actions.order_by(AgentAction.sequence.desc()).limit(5).all()
        failed = actions.filter(AgentAction.status.in_(("failed", "unknown"))).order_by(
            AgentAction.sequence.desc()).limit(2).all()
        selected = {a.id: a for a in [*failed, *newest] if a.id in row.refs.get("action_ids", [])}
        attempts = [{"source": a.id, "tool": a.capability_id, "result": a.status,
                     **({"error": a.error_message[:160]} if a.error_message else {}),
                     **({"receipt": a.evidence_refs[-1]["evidence_id"]} if a.evidence_refs else {})}
                    for a in sorted(selected.values(), key=lambda a: a.sequence)]
    from aiive.db.models import AgentTaskEvent

    if row.kind == "task":
        discoveries = db.query(AgentTaskEvent).filter(
            AgentTaskEvent.task_id == row.source_id,
            AgentTaskEvent.id.in_(row.refs.get("task_event_ids", [])),
            AgentTaskEvent.event_type.in_(("tool_search", "tool_describe")),
        ).order_by(AgentTaskEvent.sequence.desc()).limit(3)
        attempts = [{"source": e.id, "tool": e.event_type, "result": e.payload.get("experience_classification"),
                     "error": str(e.payload.get("capability_id") or e.payload.get("query") or "")[:128]}
                    for e in reversed(discoveries.all())] + attempts
    return {"goal": goal[:280], "attempts": attempts, "result": outcome,
            **({"tool_trace_version": TOOL_TRACE_VERSION} if row.kind == "turn" else {})}


def project(db: Session, row: ExperienceEpisode) -> None:
    from aiive.retrieval.indexing_service import refresh_source
    from aiive.forget.concurrency import acquire_forget_shared_lock

    acquire_forget_shared_lock(db)
    if not episode_visible(db, row):
        return
    from aiive.experience.insights import source_payload
    from aiive.forget.durable_sources import persist_sources
    from aiive.forget.source_policy import turn_source_events

    row.trajectory = _trajectory(db, row)
    refs = source_payload(db, [{"kind": "episode", "id": row.id, "version": episode_version(row)}])
    events = set(refs.get("event", []))
    for resolved in turn_source_events(db, set(refs.get("turn_record", []))).values():
        events.update(resolved)
    persist_sources(db, "experience_episode", row.id, {
        "source_turn_record_id": refs.get("turn_record", []),
        "source_event_ids": sorted(events),
        "memory_ids": refs.get("memory_record", []),
    })
    row.embedding = None
    row.embedding_model = None
    if settings.aiive_memory_vector_enabled and db.get_bind().dialect.name == "postgresql":
        try:
            row.embedding = build_embedding_provider().embed(search_text(row), input_type="document")
            row.embedding_model = embedding_model_identity()
        except (EmbeddingProviderError, ValueError):
            logger.warning("Episode embedding unavailable for %s", row.id)
    refresh_source(db, "experience_episode", row.id, "experience.captured")


def episode_attempts(row: ExperienceEpisode) -> list[dict[str, Any]]:
    data = row.trajectory or {}
    attempts = data.get("attempts", [])
    if row.kind != "turn" or data.get("tool_trace_version") == TOOL_TRACE_VERSION:
        return attempts
    # Historical projections lacked side-effect checks. Keep observations and suppress old links.
    links = {"failure_source", "failure_call_source", "recovery_method", "recovered_from"}
    return [{key: value for key, value in attempt.items() if key not in links} for attempt in attempts]


def search_text(row: ExperienceEpisode) -> str:
    data = row.trajectory or {}
    return " ".join([str(data.get("goal") or ""), row.outcome, str(data.get("result") or ""),
                     *row.metrics.get("verified_tools", []), *row.metrics.get("verified_steps", []),
                     *(" ".join(str(a.get(k) or "") for k in ("tool", "result", "error_type", "error", "summary", "recovery_method"))
                       for a in episode_attempts(row))])


def index_fields(db: Session, row: ExperienceEpisode) -> dict[str, Any] | None:
    if not row.trajectory or not episode_visible(db, row):
        return None
    text = search_text(row)
    return dict(source_type="experience_episode", source_id=row.id, source_version=str(episode_version(row)),
                source_hash=hashlib.sha256(text.encode()).hexdigest(), title=row.trajectory["goal"],
                search_text=text, snippet="", scope_type="global", scope_id=None, canonical_key=None,
                lifecycle_state=None, validity_state=None, retrieval_tier="warm", thread_id=row.thread_id,
                metadata={}, created_source_at=row.completed_at, updated_source_at=row.completed_at,
                tokens=tokenize_for_index(text))


def _lesson(row: ExperienceEpisode, outcome: str, recoveries: set[str]) -> dict[str, Any] | None:
    """Expose only what the evidence supports. Detailed receipts stay available on demand."""
    if not row.trajectory or outcome in {"corrected", "rework"}:
        return None
    steps = row.metrics.get("verified_steps") or []
    positive = outcome in POSITIVE
    attempts = episode_attempts(row)
    pairs = {source for item in attempts if item["source"] in recoveries and item.get("recovered_from")
             for source in (item["source"], item["recovered_from"])}
    if not (positive or pairs or steps):
        return None
    lesson: dict[str, Any] = {"episode_id": row.id, "outcome": outcome}
    if steps:
        lesson["verified_steps"] = list(dict.fromkeys(steps))
        if row.metrics.get("verified_tools"):
            lesson["verified_tools"] = row.metrics["verified_tools"]
    if positive:
        lesson["result"] = row.trajectory["result"]
    # A successful task does not prove a causal link between individual calls.
    compact: list[dict[str, Any]] = []
    for attempt in attempts:
        paired = attempt["source"] in pairs
        if not paired and not (positive and attempt["result"] in {"failed", "completed", "succeeded"}):
            continue
        fields = ("tool", "result", "error_type", "error", "recovery_method", "summary")
        view = {key: attempt[key] for key in fields if key in attempt}
        if view not in compact:
            compact.append(view)
    if compact:
        lesson["attempts"] = compact
    return lesson


def recall(
    db: Session, query: str, family: str, *, exclude_task: str | None = None,
    covered: set[str] | None = None,
) -> list[dict[str, Any]]:
    terms = match_terms(query)
    if not terms:
        return []
    # Filter before both top-k limits so routine turns cannot displace a real recovery.
    supported = select(ExperienceSignal.episode_id).where(
        ExperienceSignal.kind.in_(("explicit_positive", "tool_recovery")),
    )
    eligible = select(ExperienceEpisode.id).where(
        ExperienceEpisode.outcome != "cancelled",
        or_(ExperienceEpisode.outcome.in_(POSITIVE), ExperienceEpisode.id.in_(supported),
            ExperienceEpisode.metrics["verified_steps"][0].as_string().is_not(None)),
    )
    index = RetrievalIndexManager()
    generation = index.get_active_generation(db)
    ranks: list[list[str]] = []
    semantic: list[str] = []
    if generation:
        matches = index.query_tokens(db, generation.index_version, [t for t, _ in tokenize_for_index(query)],
                                     24, source_types=["experience_episode"], source_ids=eligible)
        entries = {e.id: e.source_id for e in index.fetch_entries_by_ids(db, generation.index_version,
                                                                         [key for key, _ in matches])}
        ranks.append([entries[key] for key, _ in matches if key in entries])
    if settings.aiive_memory_vector_enabled and db.get_bind().dialect.name == "postgresql":
        model = embedding_model_identity()
        vectors = db.query(ExperienceEpisode.id).filter_by(embedding_model=model).filter(
            ExperienceEpisode.id.in_(eligible),
        )
        if vectors.first():
            try:
                vector = build_embedding_provider().embed(query, input_type="query")
                distance = ExperienceEpisode.embedding.cosine_distance(vector)
                semantic = [key for (key,) in vectors.filter(distance < 0.45).order_by(distance).limit(24)]
                ranks.append(semantic)
            except (EmbeddingProviderError, ValueError):
                logger.warning("Episode query embedding unavailable")
    scores: dict[str, float] = {}
    for ranking in ranks:
        for rank, key in enumerate(ranking):
            scores[key] = scores.get(key, 0) + 1 / (12 + rank)
    if not scores:
        return []
    seen: set[str] = set(covered or ())
    candidates = db.query(ExperienceEpisode).filter(ExperienceEpisode.id.in_(scores))
    rows = [row for row in candidates if row.trajectory and row.source_id != exclude_task
            and independent_key(row) not in seen]
    signals = signals_by_episode(db, [row.id for row in rows])
    items: list[tuple[float, ExperienceEpisode, dict[str, Any]]] = []
    for row in rows:
        outcome = result_for(row, signals[row.id])
        recoveries = {s.source_id for s in signals[row.id] if s.kind == "tool_recovery"}
        lesson = _lesson(row, outcome, recoveries)
        if not lesson:
            continue
        goal = (row.trajectory or {})["goal"]
        if row.id not in semantic and goal.strip().casefold() != query.strip().casefold():
            relevant = match_terms(goal + " " + " ".join(lesson.get("verified_tools", [])))
            for attempt in lesson.get("attempts", []):
                relevant.update(match_terms(attempt.get("error_type", "")))
            if len(relevant & terms) < 2:
                continue
        score = scores[row.id] * (1 + 0.12 * (row.family == family) + 0.12 * (outcome == "verified_success"))
        items.append((score, row, lesson))

    # Validate provenance only for candidates that could actually enter the prompt.
    visible = {row.id for row in visible_episodes(db, [row for _, row, _ in items])}
    result = []
    for _, row, lesson in sorted(items, key=lambda item: (-item[0], item[1].id)):
        source = independent_key(row)
        if row.id not in visible or source in seen:
            continue
        seen.add(source)
        result.append({
            "kind": "episode", "id": row.id, "version": episode_version(row), "title": (row.trajectory or {})["goal"],
            "text": json.dumps(lesson, ensure_ascii=False, separators=(",", ":")),
        })
        if len(result) == 2:
            break
    return result


class ReadExperienceEpisodeTool(DatabaseTool):
    @override
    def _run(self, db: Session, episode_id: str, ctx: RunContext | None = None) -> dict[str, Any]:
        from aiive.experience.history import episode_detail
        from aiive.experience.insights import source_payload
        from aiive.forget.concurrency import acquire_forget_shared_lock
        from aiive.forget.durable_sources import persist_sources

        if ctx is None or not (ctx.task_id or ctx.turn_record_id):
            raise ValueError("experience_read_context_required")
        acquire_forget_shared_lock(db)
        row = db.get(ExperienceEpisode, episode_id)
        if row is None or not episode_visible(db, row):
            raise ValueError("experience_source_unavailable")
        refs = source_payload(db, [{"kind": "episode", "id": row.id, "version": episode_version(row)}])
        if refs:
            persist_sources(db, "agent_task" if ctx.task_id else "experience_turn_context",
                            ctx.task_id or ctx.turn_record_id, {
                "source_turn_record_id": refs.get("turn_record", []),
                "source_event_ids": refs.get("event", []),
                "memory_ids": refs.get("memory_record", []),
            })
        detail = episode_detail(db, row)
        return {key: detail[key] for key in ("id", "source_id", "kind", "outcome", "result_preview", "result_truncated")} | {
            "attempts": episode_attempts(row),
            "verification_event_id": row.refs.get("verification_event_id"),
            "verified_steps": row.metrics.get("verified_steps", []),
            "verified_tools": row.metrics.get("verified_tools", []),
        }
