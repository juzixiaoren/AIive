"""MemoryStore: internal memory persistence repository.

Provides structured CRUD for MemoryRecord, used exclusively by MemoryWriteService
and read-side components (MemoryReadModel).

Production write paths MUST NOT call create_record() directly; they must go through
MemoryWriteService.

Read paths (get_active, get_by_id, get_by_key_scope, etc.) are safe for
MemoryReadModel to use.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from collections.abc import Sequence
from typing import Any

from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import Session

from aiive.db.models import (
    Event,
    MemoryEvidence,
    MemoryLineage,
    MemoryProposal as MemoryProposalModel,
    MemoryRecord,
)
from aiive.memory.memory_types import MemoryProposal, LifecycleState, ValidityState

logger = logging.getLogger(__name__)

# Phase 4 维护四条 lane（第 1 点）
_MAINTENANCE_LANES: frozenset[str] = frozenset({
    "changed",
    "expired_ephemeral",
    "candidate_due",
    "sleep_due",
})


class MemoryStore:
    """Internal repository for memory_records operations.

    Write operations: called only by MemoryWriteService.
    Read operations: called by MemoryReadModel, Context Builder.
    """

    def __init__(self, db: Session) -> None:
        self._db: Session = db
        self.maintenance_scan: list[MemoryRecord] = []
        self.maintenance_rejected_neighbors: list[MemoryRecord] = []

    # ------------------------------------------------------------------
    # Write operations (internal — called only by MemoryWriteService)
    # ------------------------------------------------------------------

    def create_record(
        self,
        proposal: MemoryProposal,
        lifecycle_state: str = LifecycleState.CANDIDATE.value,
        validity_state: str = ValidityState.VALID.value,
        supersedes: str | None = None,
        revision_of: str | None = None,
        revision_num: int = 1,
    ) -> MemoryRecord:
        """Create a new MemoryRecord from a normalized proposal.

        Called ONLY by MemoryWriteService.
        """
        now = datetime.now(timezone.utc)
        # 语义去重 hash 落库：content_hash 与 ConflictResolver._hash_matches 的
        # 回退算法一致（sha256[:16]）；structured_value_hash 与
        # ConflictResolver.hash_structured 一致。不落库会导致 maintenance
        # planner 的 merge_exact_duplicate 桶永不触发、resolver 的
        # structured_value_hash 分支不可达。
        from aiive.memory.conflict_resolver import ConflictResolver
        content_hash = proposal.content_hash or proposal.compute_content_hash()
        structured_value_hash = (
            ConflictResolver.hash_structured(proposal.structured_value)
            if proposal.structured_value else None
        ) or None
        record = MemoryRecord(
            id=str(uuid.uuid4()),
            memory_type=proposal.memory_type,
            canonical_key=proposal.canonical_key,
            cardinality=self._infer_cardinality(proposal.canonical_key),
            scope_type=proposal.scope_type,
            scope_id=proposal.scope_id,
            content=proposal.content,
            structured_value=proposal.structured_value,
            content_hash=content_hash,
            structured_value_hash=structured_value_hash,
            keywords=proposal.keywords or None,
            # 关系事实与内容同源落库：图谱可由此列重建，无需再次调用 LLM。
            graph_facts=(
                [fact.model_dump(mode="json") for fact in proposal.graph_facts]
                if proposal.graph_facts else None
            ),
            lifecycle_state=lifecycle_state,
            validity_state=validity_state,
            trust_level=proposal.trust_level,
            stability=proposal.stability,
            sensitivity=proposal.sensitivity,
            stability_score=proposal.stability_score,
            confidence=proposal.confidence,
            importance=proposal.importance,
            record_version=1,
            reinforce_count=0,
            source_event_id=proposal.source_event_ids[0] if proposal.source_event_ids else None,
            created_from=proposal.proposal_id,
            revision_of=revision_of,
            supersedes=supersedes,
            revision_num=revision_num,
            valid_from=now,
            valid_to=proposal.valid_to,
            retention_policy=proposal.retention_policy,
            observed_at=now,
            created_at=now,
            updated_at=now,
        )
        self._db.add(record)
        self._db.flush()
        return record

    # ------------------------------------------------------------------
    # Read operations — safe for any consumer
    # ------------------------------------------------------------------

    def get_raw_by_id(self, memory_id: str) -> MemoryRecord | None:
        """Internal mutation/control lookup. Never serialize without purpose authorization."""
        return self._db.get(MemoryRecord, memory_id)

    def get_by_id(self, memory_id: str) -> MemoryRecord | None:
        """Safe content read by default; explicit raw lookup is reserved for internal code."""
        record = self.get_raw_by_id(memory_id)
        if record is None or record.lifecycle_state == "forgotten":
            return None
        return record if self._maintenance_visible([record]) else None

    def get_visible_by_id(self, memory_id: str) -> MemoryRecord | None:
        return self.get_by_id(memory_id)

    # Active = lifecycle='active' AND validity='valid'
    _ACTIVE_VALID: tuple[Any, Any] = (
        MemoryRecord.lifecycle_state == LifecycleState.ACTIVE.value,
        MemoryRecord.validity_state == ValidityState.VALID.value,
    )

    def get_active_by_key_scope_locked(
        self, canonical_key: str, scope_type: str, scope_id: str | None
    ) -> Sequence[MemoryRecord]:
        """SELECT FOR UPDATE on active+valid records + candidates (for conflict resolution).

        Returns all records with same key+scope that are either active+valid or candidate.
        This enables candidate promotion in ConflictResolver.
        """
        query = self._db.query(MemoryRecord).filter(
            MemoryRecord.canonical_key == canonical_key,
            MemoryRecord.scope_type == scope_type,
            MemoryRecord.validity_state == ValidityState.VALID.value,
            MemoryRecord.lifecycle_state.in_([
                LifecycleState.ACTIVE.value,
                LifecycleState.CANDIDATE.value,
            ]),
        )
        if scope_id is not None:
            query = query.filter(MemoryRecord.scope_id == scope_id)
        else:
            query = query.filter(MemoryRecord.scope_id.is_(None))
        # active 排在 candidate 之前（显式 CASE；字符串 desc 会把 candidate 排前）
        state_order = case(
            (MemoryRecord.lifecycle_state == LifecycleState.ACTIVE.value, 0),
            else_=1,
        )
        return self._maintenance_visible(list(query.order_by(
            state_order.asc(), MemoryRecord.updated_at.desc(), MemoryRecord.id.asc(),
        ).with_for_update().all()))

    def get_sleeping_by_key_scope_locked(
        self, canonical_key: str, scope_type: str, scope_id: str | None
    ) -> Sequence[MemoryRecord]:
        """SELECT FOR UPDATE on sleeping records by key+scope.

        供 write 路径在 resolve 前置阶段唤醒 sleeping 同键记忆（J.4/J.5 wake 闭合）。
        按 `updated_at` 倒序返回，调用方取 [0] 作为最近更新的唤醒目标。
        """
        query = self._db.query(MemoryRecord).filter(
            MemoryRecord.canonical_key == canonical_key,
            MemoryRecord.scope_type == scope_type,
            MemoryRecord.validity_state == ValidityState.VALID.value,
            MemoryRecord.lifecycle_state == LifecycleState.SLEEPING.value,
        )
        if scope_id is not None:
            query = query.filter(MemoryRecord.scope_id == scope_id)
        else:
            query = query.filter(MemoryRecord.scope_id.is_(None))
        return self._maintenance_visible(list(query.order_by(
            MemoryRecord.updated_at.desc(), MemoryRecord.id.asc(),
        ).with_for_update().all()))

    def get_by_context_roles(
        self, roles: Sequence[str], *, scope_chain: Sequence[tuple[str, str | None]] | None = None,
    ) -> Sequence[MemoryRecord]:
        """Get active+valid records by context role keys (exact + pattern prefixes).

        Query-based: matches exact canonical_keys OR canonical_key LIKE prefix%.
        No full table scan.
        """
        from sqlalchemy import or_

        from aiive.memory.memory_key_registry import get_memory_key_registry

        registry = get_memory_key_registry()
        exact_keys: set[str] = set()
        prefixes: list[str] = []
        for role in roles:
            exact_keys.update(registry.get_context_role_keys(role))
            prefixes.extend(registry.get_context_role_patterns(role))
        if not exact_keys and not prefixes:
            return []
        conditions = []
        if exact_keys:
            conditions.append(MemoryRecord.canonical_key.in_(list(exact_keys)))
        for pfx in prefixes:
            conditions.append(MemoryRecord.canonical_key.like(f"{pfx}%"))
        scopes = scope_chain if scope_chain is not None else [("global", None)]
        if not scopes:
            return []
        scope_rank = case(*[(and_(MemoryRecord.scope_type == kind, MemoryRecord.scope_id == token
                            if token is not None else MemoryRecord.scope_id.is_(None)), rank)
                            for rank, (kind, token) in enumerate(scopes)], else_=len(scopes))
        scope_filter = or_(*(and_(MemoryRecord.scope_type == kind, MemoryRecord.scope_id == token
                                 if token is not None else MemoryRecord.scope_id.is_(None))
                             for kind, token in scopes))
        return self._maintenance_visible(list(
            self._db.query(MemoryRecord)
            .filter(or_(*conditions), *self._ACTIVE_VALID, scope_filter)
            .order_by(scope_rank.asc(), MemoryRecord.updated_at.desc(), MemoryRecord.id.asc())
            .all()
        ))

    def list_all(
        self, limit: int = 100, *, search: str = "", state: str = "", pinned_only: bool = False,
        before_time: datetime | None = None, after_id: str = "", ids: Sequence[str] | None = None,
        scope_chain: Sequence[tuple[str, str | None]] | None = None,
    ) -> Sequence[MemoryRecord]:
        """Filter the inspection view before taking its most recently updated visible records."""
        from aiive.memory.memory_policy import MemoryPolicyEngine, MemoryReadChannel
        from aiive.memory.memory_types import Sensitivity
        from aiive.memory.read_access import visible_memory_page

        query = self._db.query(MemoryRecord).filter(MemoryRecord.lifecycle_state != "forgotten")
        if state:
            query = query.filter(MemoryRecord.lifecycle_state == state)
        if pinned_only:
            query = query.filter(MemoryRecord.pinned.is_(True))
        if scope_chain is not None:
            if not scope_chain:
                return []
            query = query.filter(MemoryRecord.validity_state == "valid", or_(*(
                and_(MemoryRecord.scope_type == kind, MemoryRecord.scope_id == token)
                for kind, token in scope_chain
            )))
        if ids is not None:
            query = query.filter(MemoryRecord.id.in_(ids))
        if before_time is not None:
            query = query.filter(or_(
                MemoryRecord.updated_at < before_time,
                and_(MemoryRecord.updated_at == before_time, MemoryRecord.id > after_id),
            ))
        if term := search.strip():
            policy = MemoryPolicyEngine()
            readable = [s.value for s in Sensitivity if policy.decide_read(s, MemoryReadChannel.API).allowed]
            # Match exactly the API-visible text, including its placeholder for redacted records.
            display_text = case(
                (func.coalesce(MemoryRecord.sensitivity, Sensitivity.NORMAL.value).in_(readable), MemoryRecord.content),
                else_=policy.REDACTED_CONTENT,
            )
            query = query.filter(or_(
                display_text.icontains(term, autoescape=True),
                MemoryRecord.memory_type.icontains(term, autoescape=True),
            ))
        return visible_memory_page(self._db, query.order_by(MemoryRecord.updated_at.desc()), limit)

    # ------------------------------------------------------------------
    # Phase 4: 维护 dirty-set lane 查询与 Batch 选择
    # ------------------------------------------------------------------

    def select_maintenance_seeds(
        self,
        lane: str,
        *,
        cutoff_updated_at: datetime,
        cursor_time: datetime | None,
        cursor_id: str | None,
        limit: int,
        now: datetime,
        ttl_days: int = 30,
        cooling_days: int | None = None,
        scan_limit: int | None = None,
    ) -> list[MemoryRecord]:
        """选取某 lane 的 seed 记忆（升序，最多 `limit` 条）。

        各 lane 以自身时间维为游标（第 1 点）：
        - changed → updated_at（受 cutoff_updated_at 上界约束）
        - expired_ephemeral → valid_to（不受 updated_at 旧 high-water 限制）
        - candidate_due → created_at（派生 deadline，不受 updated_at 限制）
        - sleep_due → effective_last_accessed_at（不受 updated_at 限制）
        时间游标单独存在时包含边界时间，带 ID 时才排除已处理的键。
        """
        if lane not in _MAINTENANCE_LANES:
            raise ValueError(f"未知维护 lane: {lane}")

        # 时区归一化：SQLite 返回 naive、Postgres 返回 aware，统一按 naive UTC 比较。
        def _naive(dt: datetime | None) -> Any:
            return dt.replace(tzinfo=None) if dt and dt.tzinfo else dt

        cutoff = _naive(cutoff_updated_at)
        now_n = _naive(now)
        ctime = _naive(cursor_time)

        MR = MemoryRecord
        q = self._db.query(MR)

        if lane == "changed":
            q = q.filter(
                MR.lifecycle_state.in_([
                    LifecycleState.CANDIDATE.value,
                    LifecycleState.ACTIVE.value,
                    LifecycleState.SLEEPING.value,
                ]),
                MR.updated_at <= cutoff,
            )
            time_column = MR.updated_at

        elif lane == "expired_ephemeral":
            q = q.filter(
                MR.lifecycle_state.in_([
                    LifecycleState.ACTIVE.value,
                    LifecycleState.CANDIDATE.value,
                ]),
                MR.retention_policy == "ephemeral",
                MR.valid_to.isnot(None),
                MR.valid_to <= now_n,
            )
            time_column = MR.valid_to

        elif lane == "candidate_due":
            deadline = now_n - timedelta(days=ttl_days)
            q = q.filter(
                MR.lifecycle_state == LifecycleState.CANDIDATE.value,
                MR.created_at <= deadline,
            )
            time_column = MR.created_at

        else:  # sleep_due
            # 有效访问时间回退：last_accessed_at → observed_at → created_at
            eff = func.coalesce(MR.last_accessed_at, MR.observed_at, MR.created_at)
            q = q.filter(
                MR.lifecycle_state.in_([
                    LifecycleState.ACTIVE.value,
                    LifecycleState.SLEEPING.value,
                ]),
                MR.pinned == False,  # noqa: E712
                MR.retention_policy != "pinned",
            )
            # 冷却阈值下推：未达冷却期的不选为 seed，避免每次 daily Run 把全部
            # 非 pinned 记录拉进 planner（planner 再用 cooling_days 过滤多数 no_op）。
            if cooling_days is not None:
                q = q.filter(eff <= now_n - timedelta(days=cooling_days))
            time_column = eff

        if ctime is not None:
            if cursor_id is None:
                q = q.filter(time_column >= ctime)
            else:
                q = q.filter(or_(time_column > ctime, and_(time_column == ctime, MR.id > cursor_id)))
        q = q.order_by(time_column.asc(), MR.id.asc())

        # Filter before applying the caller's visible limit: a blocked first page
        # must not hide later valid seeds or stall the lane cursor.
        visible: list[MemoryRecord] = []
        self.maintenance_scan = []
        offset = 0
        while len(visible) < limit and (scan_limit is None or len(self.maintenance_scan) < scan_limit):
            page = q.offset(offset).limit(max(limit, 100)).all()
            if not page:
                break
            allowed = {record.id for record in self._maintenance_visible(page)}
            for record in page:
                self.maintenance_scan.append(record)
                if record.id in allowed:
                    visible.append(record)
                if len(visible) == limit or (scan_limit is not None and len(self.maintenance_scan) == scan_limit):
                    break
            offset += len(page)
        return visible[:limit]

    def _maintenance_visible(self, records: list[MemoryRecord]) -> list[MemoryRecord]:
        from aiive.forget.visibility_service import ForgetVisibilityService

        allowed = set(ForgetVisibilityService.filter_memory_ids(self._db, [r.id for r in records]))
        return [r for r in records if r.id in allowed]

    def expand_maintenance_neighbors(self, seed: MemoryRecord) -> list[MemoryRecord]:
        """扩展 seed 的同 (canonical_key, scope_type, scope_id) 邻域（第 4 点）。"""
        MR = MemoryRecord
        conditions = [
            MR.canonical_key == seed.canonical_key,
            MR.scope_type == seed.scope_type,
            MR.lifecycle_state.in_([
                LifecycleState.CANDIDATE.value,
                LifecycleState.ACTIVE.value,
                LifecycleState.SLEEPING.value,
            ]),
        ]
        if seed.scope_id is None:
            conditions.append(MR.scope_id.is_(None))
        else:
            conditions.append(MR.scope_id == seed.scope_id)
        records = self._db.query(MR).filter(*conditions).order_by(MR.id.asc()).all()
        visible = self._maintenance_visible(records)
        allowed = {record.id for record in visible}
        self.maintenance_rejected_neighbors.extend(record for record in records if record.id not in allowed)
        return visible

    def count_independent_evidence(self, memory_id: str) -> int:
        """独立 evidence 计数：COUNT(DISTINCT source_event_id) 且 source_event 属真实 user_message Event。

        v1 不新增 `source_turn_record_id`（第 8 点）。
        """
        return (
            self._db.query(
                func.count(func.distinct(MemoryEvidence.source_event_id))
            )
            .select_from(MemoryEvidence)
            .join(Event, Event.id == MemoryEvidence.source_event_id)
            .filter(
                MemoryEvidence.memory_id == memory_id,
                Event.event_type == "user_message",
            )
            .scalar()
            or 0
        )

    def is_user_required_protected(self, memory_id: str) -> tuple[bool, list[str]]:
        """判定记忆是否受 user-required 保护，并汇总来源 proposal id（J.3）。

        沿三类来源追溯：直接 MemoryProposal / predecessor|successor lineage /
        merge·supersede 来源记录。命中任一即视为受保护。
        """
        source_ids: list[str] = []
        direct = (
            self._db.query(MemoryProposalModel)
            .filter(
                MemoryProposalModel.final_memory_id == memory_id,
                MemoryProposalModel.execution_mode == "user_required",
            )
            .first()
        )
        if direct is not None:
            source_ids.append(direct.proposal_id)

        lineages = (
            self._db.query(MemoryLineage)
            .filter(
                or_(
                    MemoryLineage.predecessor_id == memory_id,
                    MemoryLineage.successor_id == memory_id,
                )
            )
            .all()
        )
        for lin in lineages:
            other = (
                lin.successor_id
                if lin.predecessor_id == memory_id
                else lin.predecessor_id
            )
            if other == memory_id:
                continue
            via = (
                self._db.query(MemoryProposalModel)
                .filter(
                    MemoryProposalModel.final_memory_id == other,
                    MemoryProposalModel.execution_mode == "user_required",
                )
                .first()
            )
            if via is not None:
                source_ids.append(via.proposal_id)

        return (len(source_ids) > 0, sorted(set(source_ids)))

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _infer_cardinality(canonical_key: str) -> str:
        """Quick cardinality check without full registry resolution."""
        from aiive.memory.memory_key_registry import get_memory_key_registry
        registry = get_memory_key_registry()
        if registry.is_single_cardinality(canonical_key):
            return "single"
        return "multi"
