"""Durable dependency proofs for task-derived text; no content is stored here."""
from collections.abc import Collection, Mapping
import hashlib
import json
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session, aliased

from aiive.db.models import SegmentSummary
from aiive.db.forget_models import ContentProvenanceRef
from aiive.forget.reference_ids import parse_reference_ids

# Only immutable task children share inherited sets. A task itself keeps direct edges.
SET_KIND = "task_source_set"
SHARED_OWNERS = frozenset({
    "agent_task_event", "agent_run", "agent_action", "agent_task_checkpoint", "task_artifact", "task_evidence",
})


def source_rows() -> Any:
    """Expand one level. Missing membership stays an unknown kind (invisible)."""
    ref = ContentProvenanceRef
    member = aliased(ref)
    return select(
        ref.owner_type, ref.owner_id,
        func.coalesce(member.source_type, ref.source_type).label("source_type"),
        func.coalesce(member.source_id, ref.source_id).label("source_id"),
    ).outerjoin(member, and_(
        ref.source_type == SET_KIND, member.owner_type == SET_KIND, member.owner_id == ref.source_id,
    )).where(ref.owner_type != SET_KIND).subquery().c


def share_sources(db: Session, sources: set[tuple[str, str]]) -> str:
    """Use the existing owner/source unique index for concurrent creation."""
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    members = sorted(sources)
    key = hashlib.sha256(json.dumps(members, separators=(",", ":")).encode()).hexdigest()[:36]
    ref = ContentProvenanceRef
    if not db.query(ref.id).filter_by(owner_type=SET_KIND, owner_id=key).first():
        insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        db.execute(insert(ref).on_conflict_do_nothing(), [
            dict(owner_type=SET_KIND, owner_id=key, source_type=kind, source_id=identity)
            for kind, identity in members
        ])
    return key


REFERENCE_KEYS = {
    "user_event_id": "event", "trigger_event_id": "event", "event_ids": "event",
    "event_id": "event", "source_event_id": "event", "source_event_ids": "event",
    "memory_id": "memory_record", "source_memory_id": "memory_record", "memory_ids": "memory_record",
    "turn_record_id": "turn_record", "source_turn_record_id": "turn_record",
    "turn_id": "turn_record", "source_turn_id": "turn_record",
}


def collect_sources(value: object, refs: set[tuple[str, str]]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in REFERENCE_KEYS and item is not None:
                ids = set()
                if not parse_reference_ids(item, ids):
                    raise ValueError("invalid_source_reference")
                refs.update((REFERENCE_KEYS[key], token) for token in ids)
            elif isinstance(item, (dict, list)):
                collect_sources(item, refs)
    elif isinstance(value, list):
        for item in value:
            collect_sources(item, refs)


def persist_sources(db: Session, owner_type: str, owner_id: str, *payloads: object) -> None:
    refs = set()
    try:
        for payload in payloads:
            collect_sources(payload, refs)
    except ValueError:
        refs = {("unresolved", "invalid_source_reference")}
    if not refs:
        return
    ref = source_rows()
    existing = set(db.query(ref.source_type, ref.source_id).filter(
        ref.owner_type == owner_type, ref.owner_id == owner_id,
        ref.source_id.in_({token for _, token in refs})))
    for kind, token in refs - existing:
        db.add(ContentProvenanceRef(owner_type=owner_type, owner_id=owner_id, source_type=kind, source_id=token))


def references_visible(db: Session, grouped: Mapping[str, Collection[str]]) -> bool:
    from aiive.forget.source_policy import DURABLE_SOURCE_TYPES, blocked_durable_references

    return grouped.keys() <= DURABLE_SOURCE_TYPES and not blocked_durable_references(db, grouped)


def sources_visible(db: Session, owner_type: str, owner_id: str) -> bool:
    ref = source_rows()
    refs = db.query(ref.source_type, ref.source_id).filter(ref.owner_type == owner_type, ref.owner_id == owner_id).all()
    if not refs:
        return False
    grouped = {}
    for ref in refs:
        grouped.setdefault(ref.source_type, set()).add(ref.source_id)
    return references_visible(db, grouped)


def blocked_summary_ids(db: Session, summaries: Collection[SegmentSummary]) -> set[str]:
    """Check shared dependencies once per batch, keeping visibility per summary."""
    from aiive.forget.source_policy import blocked_durable_references

    dependencies: dict[str, set[tuple[str, str]]] = {}
    blocked: set[str] = set()
    for row in summaries:
        refs = dependencies[row.id] = set()
        try:
            collect_sources({"source_event_ids": row.source_event_ids,
                             "source_turn_id": row.source_turn_ids}, refs)
        except ValueError:
            blocked.add(row.id)
    ref = ContentProvenanceRef
    for owner, kind, token in db.query(ref.owner_id, ref.source_type, ref.source_id).filter(
        ref.owner_type == "segment_summary", ref.owner_id.in_(dependencies.keys()),
    ):
        dependencies[owner].add((kind, token))
    grouped: dict[str, set[str]] = {}
    for refs in dependencies.values():
        for kind, token in refs:
            grouped.setdefault(kind, set()).add(token)
    unsafe = blocked_durable_references(db, grouped)
    blocked.update(key for key, refs in dependencies.items() if not refs or unsafe.intersection(refs))
    return blocked


def summary_sources_visible(db: Session, summary: SegmentSummary) -> bool:
    return not blocked_summary_ids(db, [summary])
