"""MemoryWriteService: unified transactional memory write pipeline.

THE ONLY entry point for all memory writes. Handles:
1. Advisory lock acquisition (per canonical_key + scope)
2. SELECT FOR UPDATE on existing active records
3. Conflict resolution (via ConflictResolver)
4. Atomic write: memory_records + evidence + lineage + proposal + event + outbox
5. Strong-consistency boundary: PostgreSQL transaction only
6. Outbox enqueue for async projection (KG/vector/markdown/cache)

All creates, reinforces, revises, supersedes, merges, sleeps, archives, forgets
MUST go through this service. No other module writes directly to MemoryStore.
"""

from __future__ import annotations

import hashlib
import logging
import struct
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from aiive.context.run_context import RUN_CTX_API, RunContext
from aiive.db.models import (
    MemoryEvidence,
    MemoryIngestionRun,
    MemoryLineage,
    MemoryProposal as MemoryProposalModel,
    MemoryRecord,
)
from aiive.db.forget_models import ContentProvenanceRef
from aiive.forget.concurrency import (
    FORGET_LOCK_KEY as FORGET_LOCK_KEY,
    FORGET_LOCK_NAMESPACE as FORGET_LOCK_NAMESPACE,
    acquire_forget_shared_lock,
)
from aiive.forget.phase_a_shield import execute_phase_a_shield
from aiive.forget.visibility_service import ForgetVisibilityService
from aiive.memory.conflict_resolver import ConflictResolver, ResolutionResult
from aiive.memory.memory_gate import GateDecision, MemoryGate
from aiive.memory.memory_key_registry import MemoryKeyRegistry, get_memory_key_registry
from aiive.memory.memory_lifecycle_service import MemoryLifecycleService
from aiive.memory.memory_mutation import MemoryMutationExecutor
from aiive.memory.memory_store import MemoryStore
from aiive.memory.memory_types import (
    EvidenceItem,
    LifecycleState,
    LineageOperation,
    MemoryProposal,
    TrustLevel,
    ValidityState,
    WriteOutcome,
)
from aiive.runtime.event_logger import EventLogger

logger = logging.getLogger(__name__)

# ============================================================================
# Forget / MemoryWrite 并发控制锁协议
# ============================================================================
#
# 锁协议与实现集中在 aiive.forget.concurrency：
#   - 写入路径（write / write_batch）在读取任何 Shield 之前获取全局共享锁；
#   - 排他锁由 execute_phase_a_shield 统一获取（API / Tool / 本服务 forget
#     均经该入口），因此不存在绕过锁协议的调用路径。
#
# 锁顺序：全局 Forget 锁 → Memory Key 锁（两者都在本服务内获取），
# forget 只取全局排他锁，因此不存在反向获取，不会死锁。
# 隔离级别：PostgreSQL 下要求 READ COMMITTED，否则 fail-closed（见模块文档）。

REINGESTION_BLOCKED_REASON = (
    "Reingestion blocked: proposal contains shielded/tombstone-blocked source"
)


# ============================================================================
# Write result
# ============================================================================

class WriteResult:
    """Result of a single MemoryWriteService.write() call."""

    outcome: WriteOutcome
    written: bool
    operation: str
    memory_id: str
    state: str
    reason: str
    superseded_ids: list[str]

    def __init__(
        self,
        outcome: WriteOutcome,
        operation: str = "",
        memory_id: str = "",
        state: str = "",
        reason: str = "",
        superseded_ids: list[str] | None = None,
    ) -> None:
        self.outcome = outcome
        self.written = outcome == WriteOutcome.WRITTEN
        self.operation = operation
        self.memory_id = memory_id
        self.state = state
        self.reason = reason
        self.superseded_ids = superseded_ids or []

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.outcome != WriteOutcome.FAILED,
            "written": self.written,
            "outcome": self.outcome.value,
            "operation": self.operation,
            "memory_id": self.memory_id,
            "state": self.state,
            "reason": self.reason,
            "superseded_ids": self.superseded_ids,
        }


# ============================================================================
# MemoryBatchWriteError
# ============================================================================


class MemoryBatchWriteError(Exception):
    """write_batch 中某个 Proposal 不可恢复失败。"""


# ============================================================================
# MemoryWriteService
# ============================================================================

class MemoryWriteService:
    """Unified transactional memory write service.

    Strong consistency boundary: PostgreSQL transaction.
    Async projections (KG/vector/markdown/cache) are enqueued via Outbox.
    """

    def __init__(
        self,
        db: Session,
        registry: MemoryKeyRegistry | None = None,
    ) -> None:
        self._db: Session = db
        self._store: MemoryStore = MemoryStore(db)
        self._gate: MemoryGate = MemoryGate(registry)
        self._resolver: ConflictResolver = ConflictResolver(registry)
        self._logger: EventLogger = EventLogger(db)
        self._registry: MemoryKeyRegistry = registry or get_memory_key_registry()
        # 共享底层 mutation executor + lifecycle service（单向依赖，见 L 节）：
        # promote/execute_maintenance 委托 lifecycle，_enqueue_projection 委托 executor，
        # 全链路复用同一套「锁 + 版本 bump + lineage + 投影」语义。
        self._executor: MemoryMutationExecutor = MemoryMutationExecutor(
            db, registry=self._registry, logger=self._logger
        )
        self._lifecycle: MemoryLifecycleService = MemoryLifecycleService(
            db, executor=self._executor, registry=self._registry
        )

    # ------------------------------------------------------------------
    # write_batch: atomic batch write
    # ------------------------------------------------------------------

    # 合法 no-op outcome，不导致批次回滚
    _VALID_NOOP_OUTCOMES: frozenset[WriteOutcome] = frozenset({
        WriteOutcome.GATE_REJECTED,
        WriteOutcome.IGNORED,
        WriteOutcome.REINFORCE_SKIPPED,
        # 待确认冲突是"挂起"而非失败：提案已进案例表，等用户回复再正式写入。
        WriteOutcome.CONFLICT_PENDING,
    })

    def write_batch(
        self,
        proposals: list[MemoryProposal],
        ingestion_run: MemoryIngestionRun,
        run_context: RunContext,
        conflict_plan: dict[str, Any] | None = None,
    ) -> list[WriteResult]:
        """原子写入一个提取批次。

        前置: ingestion_run 已通过 SELECT FOR UPDATE 锁定，status='running'。
        事务: 所有 Proposal 在同一 Session 中，不自行 commit。
        锁: 在事务开头一次性按序获取所有 advisory lock。

        conflict_plan: 事务外预判的冲突处理计划（proposal_id → ProposalConflictPlan）。
            计划为 defer 的提案只建待确认案例（不写记忆、不写图谱关系），
            由用户回复后再走本服务的正式写入路径。为空时行为与历史完全一致。
        """
        # Step -1: 全局 Forget 共享锁（锁顺序：全局 → Memory Key，避免死锁）
        # 必须在任何 Shield 读取之前获取，并由本事务持有到提交。
        self._acquire_shared_write_lock()

        # Step 0: 收集并排序所有 lock_id
        lock_ids: list[int] = []
        seen: set[int] = set()
        for p in proposals:
            lid = self._compute_lock_id(p.canonical_key, p.scope_type, p.scope_id)
            if lid not in seen:
                seen.add(lid)
                lock_ids.append(lid)
        lock_ids.sort()

        # Step 1: 一次性按序获取所有 advisory lock
        for lid in lock_ids:
            self._acquire_lock(lid)

        # Step 2: 逐 Proposal 写入
        # forget_memo：同批次内共享同一批来源的 Shield 判定，避免重复查询。
        forget_memo: dict[tuple[str, str], bool] = {}
        results: list[WriteResult] = []
        for i, p in enumerate(proposals):
            p.ingestion_run_id = ingestion_run.id
            p.proposal_index = i
            p.source_turn_id = run_context.turn_id
            p.source_turn_record_id = run_context.turn_record_id
            p.execution_mode = run_context.execution_mode

            result = self._write_single_in_transaction(
                p, run_context, conflict_plan=conflict_plan, forget_memo=forget_memo,
            )
            results.append(result)

            if result.outcome not in self._VALID_NOOP_OUTCOMES and result.outcome != WriteOutcome.WRITTEN:
                raise MemoryBatchWriteError(
                    f"Proposal {i} failed: outcome={result.outcome.value}, reason={result.reason}"
                )

        self._db.flush()
        return results

    def _load_existing_or_wake_sleeping(
        self, proposal: MemoryProposal, run_context: RunContext,
    ) -> Sequence[MemoryRecord]:
        """resolve 前置：加载 active 同键记录；若为空则唤醒 sleeping 同键记录。

        J.4/J.5「wake 闭合」：用户再次确认或显式更新 sleeping 记忆时，write 路径
        必须先唤醒原记录再 resolve，否则 resolver 找不到 active 记录会新建一条，
        造成与旧 sleeping 记忆重复/分叉。唤醒走共享 executor，同事务内改动可见。
        """
        existing = self._store.get_active_by_key_scope_locked(
            proposal.canonical_key, proposal.scope_type, proposal.scope_id,
        )
        if existing:
            return existing
        sleeping = self._store.get_sleeping_by_key_scope_locked(
            proposal.canonical_key, proposal.scope_type, proposal.scope_id,
        )
        if sleeping:
            # 唤醒最近更新的一条 sleeping 记录，再重新加载 active 视野
            self._lifecycle.wake(
                sleeping[0].id,
                trace_id=run_context.trace_id or "",
                thread_id=run_context.thread_id,
            )
            existing = self._store.get_active_by_key_scope_locked(
                proposal.canonical_key, proposal.scope_type, proposal.scope_id,
            )
        return existing

    # ------------------------------------------------------------------
    # Forget 防重抽：write / write_batch 共用的唯一检查入口
    # ------------------------------------------------------------------

    @staticmethod
    def _collect_forget_sources(
        proposal: MemoryProposal, run_context: RunContext | None,
    ) -> tuple[set[str], set[str]]:
        """收集 Proposal 携带的全部遗忘来源（Event ID 与 Turn 标识）。

        纯 Turn 来源（没有任何 Event ID）同样必须被识别：被遗忘 Turn 的重抽
        若只检查 Evidence.source_event_id 会整体绕过。Turn 标识同时包含
        TurnRecord.id 与逻辑 turn_id 两种历史写法。
        """
        event_ids: set[str] = set()
        turn_ids: set[str] = set()

        for ev in proposal.evidence:
            if ev.source_event_id:
                event_ids.add(ev.source_event_id)
        for eid in proposal.source_event_ids or []:
            if eid:
                event_ids.add(eid)
        for tid in (proposal.source_turn_record_id, proposal.source_turn_id):
            if tid:
                turn_ids.add(tid)
        if run_context is not None:
            for tid in (run_context.turn_record_id, run_context.turn_id):
                if tid:
                    turn_ids.add(tid)
            for eid in run_context.source_event_ids or []:
                if eid:
                    event_ids.add(eid)
        return event_ids, turn_ids

    def _is_reingestion_blocked(
        self, proposal: MemoryProposal, run_context: RunContext | None,
        memo: dict[tuple[str, str], bool] | None = None,
    ) -> bool:
        """任一来源命中 active Shield 或 block_reingestion Tombstone → 拒绝整个 Proposal。

        fail-closed：混合 Evidence 不做部分写入；被拒绝的 Proposal 不得进入
        MemoryRecord / MemoryEvidence / ContentProvenanceRef / MemoryProposal
        （不落 content / structured_value / evidence / raw_payload）。

        memo: 同一批次内的判定缓存（key = ("event"|"turn", id)）。抽取批次里
        多个 Proposal 共享同一批 source_event_ids，逐条重复查 Shield 会放大成
        数百次查询；缓存只在单个事务的 write_batch 内复用，不跨事务。
        """
        event_ids, turn_ids = self._collect_forget_sources(proposal, run_context)
        # Turn-only is not a durable source contract: resolve real events or reject.
        if turn_ids:
            from aiive.db.models import TurnRecord, Event
            from sqlalchemy import or_
            turns = self._db.query(TurnRecord).filter(or_(
                TurnRecord.id.in_(turn_ids), TurnRecord.turn_id.in_(turn_ids))).all()
            if not event_ids:
                tokens = {t.turn_id for t in turns}
                event_ids.update(r[0] for r in self._db.query(Event.id).filter(Event.turn_id.in_(tokens)).all())
                if not event_ids:
                    return True
            record_match = next((t for t in turns if proposal.source_turn_record_id in {t.id, t.turn_id}), None)
            logical_match = next((t for t in turns if proposal.source_turn_id in {t.id, t.turn_id}), None)
            if record_match is not None and logical_match is not None and record_match.id != logical_match.id:
                return True
            resolved = record_match or logical_match
            if resolved is not None:
                proposal.source_turn_record_id = resolved.id
                proposal.source_turn_id = resolved.turn_id
        proposal.source_event_ids = sorted(event_ids)
        cache = memo if memo is not None else {}

        def _blocked(kind: str, value: str) -> bool:
            key = (kind, value)
            if key not in cache:
                if kind == "event":
                    cache[key] = ForgetVisibilityService.is_tombstone_blocked_reingestion(
                        self._db, source_event_id=value,
                    )
                else:
                    cache[key] = ForgetVisibilityService.is_tombstone_blocked_reingestion(
                        self._db, source_turn_record_id=value,
                    )
            return cache[key]

        for eid in sorted(event_ids):
            if _blocked("event", eid):
                return True
        for tid in sorted(turn_ids):
            if _blocked("turn", tid):
                return True
        return False

    def _write_single_in_transaction(
        self, proposal: MemoryProposal, run_context: RunContext,
        conflict_plan: dict[str, Any] | None = None,
        forget_memo: dict[tuple[str, str], bool] | None = None,
    ) -> WriteResult:
        """单个 Proposal 的 Forget 防重抽 → Gate → Resolve → Execute → Persist 流程。

        不再获取/释放 advisory lock（由 write_batch 统一管理）。
        """
        # 0. Phase 6A 防重抽检查必须早于任何可能持久化 Proposal 内容的分支
        #    （含 Gate Reject 的 _persist_proposal、Reinforce / Merge / Supersede
        #    与强制决策）：否则被遗忘来源的原文会经 memory_proposals 重新落库。
        if self._is_reingestion_blocked(proposal, run_context, memo=forget_memo):
            return WriteResult(
                outcome=WriteOutcome.GATE_REJECTED,
                reason=REINGESTION_BLOCKED_REASON,
            )

        # 1. Gate admission
        gate_decision = self._gate.decide(proposal)
        if gate_decision.decision == "reject":
            self._persist_proposal(proposal, gate_decision, final_op="reject")
            return WriteResult(outcome=WriteOutcome.GATE_REJECTED, reason=gate_decision.reason)

        # 1.6. 语义冲突待确认：只建案例（含提案审计行 + 澄清问题任务），
        # 不写 memory_records、不写图谱关系，现有记忆与有效关系保持原样。
        plan = (conflict_plan or {}).get(proposal.proposal_id)
        if plan is not None and getattr(plan, "action", "") == "defer":
            from aiive.memory.conflict_confirmation import MemoryConflictService

            case_id = MemoryConflictService.park(
                self._db, proposal=proposal, plan=plan, run_context=run_context,
            )
            self._persist_proposal(
                proposal, gate_decision, final_op="conflict_pending",
            )
            return WriteResult(
                outcome=WriteOutcome.CONFLICT_PENDING,
                operation="conflict_pending",
                memory_id=case_id,
                state="pending_confirmation",
                reason=plan.adjudication.reason or "semantic_conflict_needs_confirmation",
            )

        replay = self._replay_completed_write(proposal)
        if replay is not None:
            return replay
        existing_active = self._load_existing_or_wake_sleeping(proposal, run_context)
        resolution = self._resolver.resolve(proposal, existing_active)
        if plan and resolution.operation == "create" and gate_decision.decision == "active":
            from aiive.memory.conflict_confirmation import ProposalConflictPlan

            if isinstance(plan, ProposalConflictPlan):
                resolution = plan.combine(proposal, existing_active) or resolution
        tid = run_context.thread_id

        if resolution.operation == "reinforce":
            return self._execute_reinforce_in_transaction(
                proposal, resolution.existing_record or existing_active[0],
                gate_decision, tid,
            )
        elif resolution.operation in ("supersede", "revise"):
            return self._execute_supersede_or_revise(
                proposal, resolution, gate_decision, tid,
            )
        elif resolution.operation == "promote":
            return self._execute_promote_candidate(proposal, resolution, gate_decision, tid)
        elif resolution.operation == "merge":
            return self._execute_merge(proposal, resolution, gate_decision, tid)
        elif resolution.operation == "ignore":
            self._persist_proposal(proposal, gate_decision, final_op="ignore")
            return WriteResult(outcome=WriteOutcome.IGNORED, reason=resolution.reason)
        else:
            target_state = (
                LifecycleState.CANDIDATE.value
                if gate_decision.decision == "candidate"
                else LifecycleState.ACTIVE.value
            )
            record = self._store.create_record(
                proposal=proposal, lifecycle_state=target_state,
                validity_state=ValidityState.VALID.value,
            )
            self._write_evidence_batch(record.id, proposal.evidence, proposal.source_event_ids)
            self._persist_proposal(proposal, gate_decision, final_op="create", final_memory_id=record.id)
            self._log_event(tid, proposal, "memory.created", record.id)
            self._enqueue_projection(record, "memory.created")
            return WriteResult(outcome=WriteOutcome.WRITTEN, operation="create",
                               memory_id=record.id, state=target_state)

    def _execute_reinforce_in_transaction(
        self,
        proposal: MemoryProposal,
        existing: MemoryRecord,
        gate_decision: GateDecision,
        thread_id: str,
    ) -> WriteResult:
        """Reinforce variant for batch writes。"""
        # 幂等前置检查：同 idempotency_key 的 proposal 已持久化 → 整个重复请求
        # 直接跳过，绝不能先 bump confidence 再在 _persist_proposal 阶段发现重复。
        if self._proposal_already_persisted(proposal):
            return WriteResult(
                outcome=WriteOutcome.REINFORCE_SKIPPED,
                operation="ignore",
                memory_id=existing.id,
                state=existing.lifecycle_state,
                reason="重复请求（幂等键已存在），跳过强化",
            )

        if existing.validity_state != "valid" or not ForgetVisibilityService.filter_memory_ids(self._db, [existing.id]):
            return WriteResult(outcome=WriteOutcome.FAILED, reason="decision_target_stale")
        new_event_ids = set(proposal.source_event_ids or [])
        if new_event_ids:
            existing_event_ids = {
                e.source_event_id for e in
                self._db.query(MemoryEvidence).filter(
                    MemoryEvidence.memory_id == existing.id,
                    MemoryEvidence.source_event_id.in_(list(new_event_ids)),
                ).all()
            }
            new_count = len(new_event_ids - existing_event_ids)
            if new_count == 0:
                self._persist_proposal(proposal, gate_decision, final_op="ignore", final_memory_id=existing.id)
                return WriteResult(
                    outcome=WriteOutcome.REINFORCE_SKIPPED,
                    reason="All source_events already counted",
                )
        else:
            new_count = 1

        trust_mult = 0.1 if proposal.trust_level == TrustLevel.TRUSTED.value else 0.05
        existing.confidence = min(1.0, (existing.confidence or 0.5) + trust_mult * new_count)
        existing.reinforce_count = (existing.reinforce_count or 0) + new_count
        existing.last_reinforced_at = datetime.now(timezone.utc)
        existing.observed_at = datetime.now(timezone.utc)
        existing.record_version += 1
        existing.updated_at = datetime.now(timezone.utc)

        self._merge_reinforce_keywords(proposal, existing)
        self._write_evidence_batch(existing.id, proposal.evidence, proposal.source_event_ids)
        self._persist_proposal(proposal, gate_decision, final_op="reinforce", final_memory_id=existing.id)
        self._log_event(thread_id, proposal, "memory.reinforced", existing.id)
        self._enqueue_projection(existing, "memory.reinforced")
        return WriteResult(outcome=WriteOutcome.WRITTEN, operation="reinforce",
                           memory_id=existing.id, state=LifecycleState.ACTIVE.value)

    # ------------------------------------------------------------------
    # Public API: write a normalized proposal
    # ------------------------------------------------------------------

    def write(
        self,
        proposal: MemoryProposal,
        run_context: RunContext | None = None,
        _enqueue_projections: bool = True,
        decision: str = "",
        decision_target_id: str = "",
    ) -> WriteResult:
        """Write a normalized MemoryProposal through the full pipeline.

        LLM extraction must happen OUTSIDE the database transaction.
        This method only does deterministic gate/resolve/persist.

        decision: 用户已明确表态时传入的强制决策（accept_new / revise / merge /
            keep_both / keep_old / reject_new）。为空时走原有确定性解析流程。
            强制决策仍然经过 Gate 与本服务的事务/版本/投影语义，不做旁路写入。
        decision_target_id: 强制决策要取代/保留的既有记忆 id（跨 canonical_key
            的语义冲突必须显式指定，否则只能按同键记录处理）。
        """
        if run_context is None or not run_context.thread_id:
            raise RuntimeError("MemoryWriteService.write() requires valid RunContext")
        tid: str = run_context.thread_id

        # 0. Forget 并发控制共享锁：必须先于任何 Shield 读取与记忆写入，
        #    由当前事务持有到 COMMIT/ROLLBACK（见文件头锁协议）。
        self._acquire_shared_write_lock()

        # 0.5 Phase 6A 防重抽检查必须早于 Gate Reject 持久化 / 强制决策 /
        #     Reinforce / Merge / Supersede，避免被遗忘来源的原文重新落库。
        if self._is_reingestion_blocked(proposal, run_context):
            return WriteResult(
                outcome=WriteOutcome.GATE_REJECTED,
                reason=REINGESTION_BLOCKED_REASON,
            )

        # 1. Gate admission
        gate_decision: GateDecision = self._gate.decide(proposal)
        if gate_decision.decision == "reject":
            self._persist_proposal(proposal, gate_decision, final_op="reject")
            return WriteResult(
                outcome=WriteOutcome.GATE_REJECTED,
                reason=f"Gate rejected: {gate_decision.reason}",
            )

        # 2. Acquire advisory lock (hash of canonical_key + scope)
        lock_id: int = self._compute_lock_id(
            proposal.canonical_key, proposal.scope_type, proposal.scope_id
        )
        # 强制决策可能作用于另一个 canonical_key 的旧记忆（跨键语义冲突），
        # 一并加锁并按 id 升序获取，避免与并发写入交叉死锁。
        lock_ids: set[int] = {lock_id}
        if decision and decision_target_id:
            target_record = self._store.get_by_id(decision_target_id)
            if target_record is not None:
                lock_ids.add(self._compute_lock_id(
                    target_record.canonical_key or "",
                    target_record.scope_type or "global",
                    target_record.scope_id,
                ))
        for lid in sorted(lock_ids):
            self._acquire_lock(lid)

        try:
            replay = self._replay_completed_write(proposal)
            if replay is not None:
                return replay
            # 3. SELECT FOR UPDATE existing active records（无 active 则先唤醒 sleeping 同键记录）
            existing_active: Sequence[MemoryRecord] = self._load_existing_or_wake_sleeping(
                proposal, run_context
            )

            # 3.5 用户已明确决策：按决策执行，不再重复语义裁决。
            if decision:
                forced = self._execute_forced_decision(
                    proposal, decision, decision_target_id, existing_active,
                    gate_decision, tid,
                )
                if forced is not None:
                    return forced

            # 4. Conflict resolution
            resolution: ResolutionResult = self._resolver.resolve(
                proposal, existing_active
            )

            # 5. Execute the operation
            result: WriteResult
            if resolution.operation == "reinforce":
                result = self._execute_reinforce(
                    proposal, resolution.existing_record or existing_active[0],
                    gate_decision, tid,
                )
            elif resolution.operation in ("supersede", "revise"):
                result = self._execute_supersede_or_revise(
                    proposal, resolution, gate_decision, tid,
                )
            elif resolution.operation == "promote":
                result = self._execute_promote_candidate(
                    proposal, resolution, gate_decision, tid,
                )
            elif resolution.operation == "merge":
                result = self._execute_merge(
                    proposal, resolution, gate_decision, tid,
                )
            elif resolution.operation == "ignore":
                self._persist_proposal(proposal, gate_decision, final_op="ignore")
                result = WriteResult(
                    outcome=WriteOutcome.IGNORED,
                    operation="ignore",
                    reason=resolution.reason,
                )
            else:
                # create (including candidate from Gate)
                target_state: str = (
                    LifecycleState.CANDIDATE.value
                    if gate_decision.decision == "candidate"
                    else LifecycleState.ACTIVE.value
                )
                record: MemoryRecord = self._store.create_record(
                    proposal=proposal,
                    lifecycle_state=target_state,
                    validity_state=ValidityState.VALID.value,
                )
                self._write_evidence_batch(record.id, proposal.evidence, proposal.source_event_ids)
                self._persist_proposal(
                    proposal, gate_decision,
                    final_op="create", final_memory_id=record.id,
                )
                self._log_event(tid, proposal, "memory.created", record.id)
                self._enqueue_projection(record, "memory.created")
                result = WriteResult(
                    outcome=WriteOutcome.WRITTEN,
                    operation="create",
                    memory_id=record.id,
                    state=target_state,
                )

            return result
        finally:
            self._release_lock(lock_id)

    # ------------------------------------------------------------------
    # Maintenance operations (sleep, archive, wake)
    # ------------------------------------------------------------------

    def execute_maintenance(
        self,
        proposal: MemoryProposal,
        run_context: RunContext,
    ) -> WriteResult:
        """Execute a maintenance proposal (sleep/archive/wake) on an existing record.

        委托到 `MemoryLifecycleService`：走共享 executor（版本 bump + lineage +
        投影），消除此前 `self._store.update_lifecycle` 的无版本校验旁路（L 节）。
        """
        tid: str = run_context.thread_id
        trace: str = run_context.trace_id
        target_memory_id: str = proposal.source_event_ids[0] if proposal.source_event_ids else ""

        if not target_memory_id:
            return WriteResult(
                outcome=WriteOutcome.FAILED,
                reason="维护 Proposal 中缺少目标 memory_id",
            )

        record: MemoryRecord | None = self._store.get_by_id(target_memory_id)
        if record is None:
            return WriteResult(
                outcome=WriteOutcome.FAILED,
                reason=f"记忆不存在: {target_memory_id}",
            )

        op: str = proposal.proposed_operation

        if op == "sleep":
            ok, reason = self._lifecycle.sleep(record.id, trace_id=trace, thread_id=tid)
            return WriteResult(
                outcome=WriteOutcome.WRITTEN if ok else WriteOutcome.FAILED,
                operation="sleep",
                memory_id=record.id,
                reason="" if ok else reason,
            )

        if op == "archive":
            ok, reason = self._lifecycle.archive(record.id, trace_id=trace, thread_id=tid)
            return WriteResult(
                outcome=WriteOutcome.WRITTEN if ok else WriteOutcome.FAILED,
                operation="archive",
                memory_id=record.id,
                reason="" if ok else reason,
            )

        if op == "wake":
            ok = self._lifecycle.wake(
                record.id, trace_id=trace, thread_id=tid,
                reason="woken_by_user" if run_context.source == RUN_CTX_API else "woken_by_maintenance",
            )
            return WriteResult(
                outcome=WriteOutcome.WRITTEN if ok else WriteOutcome.FAILED,
                operation="wake",
                memory_id=record.id,
                reason="" if ok else "只有仍然有效、可见的休眠记忆才能唤醒",
            )

        return WriteResult(
            outcome=WriteOutcome.FAILED,
            reason=f"未知的维护操作: {op}",
        )

    # ------------------------------------------------------------------
    # Forget (Saga — covers all layers)
    # ------------------------------------------------------------------

    def forget(
        self,
        memory_id: str = "",
        reason: str = "",
        run_context: RunContext | None = None,
        *,
        # Phase 6A 扩展参数
        mode: str = "memory_only",
        memory_ids: list[str] | None = None,
        turn_ids: list[str] | None = None,
        event_ids: list[str] | None = None,
        thread_id: str = "",
        canonical_key: str = "",
        scope_type: str = "",
        scope_id: str = "",
        all_user_data: bool = False,
        operation_key: str = "",
    ) -> WriteResult:
        """默认仅清除长期记忆。显式删除历史或彻底清除走异步级联。"""
        # 向后兼容旧 API
        if memory_id and not memory_ids:
            memory_ids = [memory_id]

        if not memory_ids and not turn_ids and not event_ids and not thread_id \
                and not canonical_key and not all_user_data \
                and not (scope_type and scope_id):
            return WriteResult(
                outcome=WriteOutcome.FAILED,
                reason="遗忘操作未指定目标",
            )

        try:
            # 排他锁由 execute_phase_a_shield 统一获取（唯一入口）：
            #   - 与所有在途 MemoryWrite 互斥（等它们提交后才继续）；
            #   - cutoff 在获得锁之后才计算，等待期间提交的写入不会被遗漏；
            #   - 锁持有到本次事务提交，提交后的写入必然读到 active Shield。
            result = execute_phase_a_shield(
                session=self._db,
                mode=mode,
                memory_ids=memory_ids,
                turn_ids=turn_ids,
                event_ids=event_ids,
                thread_id=thread_id if thread_id else None,
                canonical_key=canonical_key if canonical_key else None,
                scope_type=scope_type if scope_type else None,
                scope_id=scope_id if scope_id else None,
                all_user_data=all_user_data,
                reason=reason,
                requested_by=run_context.trace_id if run_context else "",
                operation_key=operation_key if operation_key else None,
            )

            # 记录 tombstone event（向后兼容）
            if run_context and run_context.thread_id:
                self._executor.log_event(
                    trace_id=run_context.trace_id,
                    event_type="memory.forgotten",
                    memory_id=memory_ids[0] if memory_ids else "",
                    payload={
                        "operation_key": result["operation_key"],
                        "mode": mode,
                        "target_count": result["target_count"],
                        "reason": reason,
                    },
                    thread_id=run_context.thread_id,
                )

            return WriteResult(
                outcome=WriteOutcome.WRITTEN,
                operation="forget",
                memory_id=memory_ids[0] if memory_ids else "",
                reason=f"遗忘操作 {result['status']}: {result['operation_key']}",
            )
        except Exception as exc:
            logger.exception("Phase A 屏蔽失败")
            # 回滚半成品写入：调用方通常在返回后无条件 commit，若不回滚会把
            # 失败路径上已 flush 的部分屏蔽状态提交为半成品。
            try:
                self._db.rollback()
            except Exception:
                logger.exception("遗忘失败后回滚异常")
            return WriteResult(
                outcome=WriteOutcome.FAILED,
                reason=f"遗忘失败: {exc}",
            )

    # ------------------------------------------------------------------
    # Promotion: candidate → active
    # ------------------------------------------------------------------

    def promote(self, memory_id: str, run_context: RunContext) -> WriteResult:
        """Promote a candidate record to active (with lineage).

        委托到 `MemoryLifecycleService.promote`：走共享 executor（版本 bump +
        lineage + 投影），不再直接改写 lifecycle（L 节）。
        """
        ok, reason = self._lifecycle.promote(
            memory_id,
            trace_id=run_context.trace_id,
            thread_id=run_context.thread_id,
            reason="Candidate promoted to active",
        )
        if not ok:
            return WriteResult(outcome=WriteOutcome.FAILED, reason=reason)
        return WriteResult(
            outcome=WriteOutcome.WRITTEN,
            operation="promote",
            memory_id=memory_id,
        )

    # ------------------------------------------------------------------
    # Internal execution helpers
    # ------------------------------------------------------------------

    def _execute_forced_decision(
        self,
        proposal: MemoryProposal,
        decision: str,
        target_id: str,
        existing_active: Sequence[MemoryRecord],
        gate_decision: GateDecision,
        thread_id: str,
    ) -> WriteResult | None:
        """按用户明确决策执行（仍走 Gate / 事务 / lineage / 投影）。

        返回 None 表示该决策不在这里处理（交给普通解析流程）。
        """
        if decision in ("keep_old", "reject_new"):
            # 保留旧记忆 / 拒绝新提案：不产生新记录，因此也不产生任何新关系。
            self._persist_proposal(proposal, gate_decision, final_op=decision)
            return WriteResult(
                outcome=WriteOutcome.IGNORED,
                operation=decision,
                reason="用户决策：不写入新记忆，旧记忆与现有关系保持不变",
            )

        if decision == "keep_both":
            # 两条事实并存：新记录独立落库，旧记录与其关系一律不动。
            # Gate 判为 candidate 时不得越过准入直接 active（准入仍由 Gate 决定）。
            target_state = (
                LifecycleState.CANDIDATE.value
                if gate_decision.decision == "candidate"
                else LifecycleState.ACTIVE.value
            )
            record = self._store.create_record(
                proposal=proposal,
                lifecycle_state=target_state,
                validity_state=ValidityState.VALID.value,
            )
            self._write_evidence_batch(record.id, proposal.evidence, proposal.source_event_ids)
            self._persist_proposal(
                proposal, gate_decision, final_op="create", final_memory_id=record.id,
            )
            self._log_event(thread_id, proposal, "memory.created", record.id)
            self._enqueue_projection(record, "memory.created")
            return WriteResult(
                outcome=WriteOutcome.WRITTEN,
                operation="create",
                memory_id=record.id,
                state=LifecycleState.ACTIVE.value,
                reason="用户决策：两条事实并存",
            )

        if decision in ("accept_new", "revise", "merge"):
            target: MemoryRecord | None = None
            if target_id:
                targets = self._db.query(MemoryRecord).filter(MemoryRecord.id == target_id).populate_existing().with_for_update().all()
                target = targets[0] if targets else None
            if target_id and (target is None or target.scope_type != proposal.scope_type or target.scope_id != proposal.scope_id
                    or target.validity_state != "valid" or target.lifecycle_state not in {"active", "candidate"}
                    or not ForgetVisibilityService.filter_memory_ids(self._db, [target_id])):
                return WriteResult(outcome=WriteOutcome.FAILED, reason="decision_target_stale")
            if target is None and existing_active:
                target = existing_active[0]
            if target is None:
                return WriteResult(
                    outcome=WriteOutcome.FAILED,
                    reason="没有可取代的现有记忆",
                )
            if decision == "merge" and gate_decision.decision == "active":
                return self._execute_merge(
                    proposal, ResolutionResult(operation="merge", existing_records=[target], reason="合并互补记忆"),
                    gate_decision, thread_id,
                )
            operation = "revise" if decision == "revise" else "supersede"
            resolution = ResolutionResult(
                operation=operation,
                existing_record=target,
                reason=f"用户决策：{decision}",
            )
            return self._execute_supersede_or_revise(
                proposal, resolution, gate_decision, thread_id,
            )

        return None

    def _execute_promote_candidate(
        self,
        proposal: MemoryProposal,
        resolution: ResolutionResult,
        gate_decision: GateDecision,
        thread_id: str,
    ) -> WriteResult:
        """Promote candidate → active with lineage."""
        candidate = resolution.candidate_record
        if candidate is None:
            return WriteResult(
                outcome=WriteOutcome.FAILED,
                reason="没有可提升的 candidate 记忆",
            )

        if not ForgetVisibilityService.filter_memory_ids(self._db, [candidate.id]) or candidate.validity_state != "valid":
            return WriteResult(outcome=WriteOutcome.FAILED, reason="decision_target_stale")

        self._db.add(MemoryLineage(
            predecessor_id=candidate.id,
            successor_id=candidate.id,
            operation=LineageOperation.PROMOTE.value,
            reason=resolution.reason,
        ))

        candidate.lifecycle_state = LifecycleState.ACTIVE.value
        candidate.confidence = min(1.0, (candidate.confidence or 0.5) + 0.1)
        candidate.observed_at = datetime.now(timezone.utc)
        candidate.record_version += 1
        candidate.updated_at = datetime.now(timezone.utc)

        self._write_evidence_batch(candidate.id, proposal.evidence, proposal.source_event_ids)
        self._persist_proposal(
            proposal, gate_decision,
            final_op="promote", final_memory_id=candidate.id,
        )
        self._log_event(thread_id, proposal, "memory.promoted", candidate.id)
        self._enqueue_projection(candidate, "memory.promoted")

        return WriteResult(
            outcome=WriteOutcome.WRITTEN,
            operation="promote",
            memory_id=candidate.id,
            state=LifecycleState.ACTIVE.value,
        )

    def _execute_reinforce(
        self,
        proposal: MemoryProposal,
        existing: MemoryRecord,
        gate_decision: GateDecision,
        thread_id: str,
    ) -> WriteResult:
        """Reinforce: update existing record. Skip if source_event already exists."""
        # 幂等前置检查：同 idempotency_key 的 proposal 已持久化 → 整个重复请求
        # 直接跳过（防同 Turn 内重复调用工具重复强化）。必须先于任何记录修改。
        if self._proposal_already_persisted(proposal):
            return WriteResult(
                outcome=WriteOutcome.REINFORCE_SKIPPED,
                operation="ignore",
                memory_id=existing.id,
                state=existing.lifecycle_state,
                reason="重复请求（幂等键已存在），跳过强化",
            )

        # 检查 source_event 是否已被计算过（防重复强化）
        if existing.validity_state != "valid" or not ForgetVisibilityService.filter_memory_ids(self._db, [existing.id]):
            return WriteResult(outcome=WriteOutcome.FAILED, reason="decision_target_stale")
        new_event_ids = set(proposal.source_event_ids or [])
        if new_event_ids:
            existing_event_ids = {
                e.source_event_id for e in
                self._db.query(MemoryEvidence).filter(
                    MemoryEvidence.memory_id == existing.id,
                    MemoryEvidence.source_event_id.in_(list(new_event_ids)),
                ).all()
            }
            new_count = len(new_event_ids - existing_event_ids)
            if new_count == 0:
                # 所有 source_event 已存在 → 跳过强化
                self._persist_proposal(
                    proposal, gate_decision,
                    final_op="ignore", final_memory_id=existing.id,
                )
                return WriteResult(
                    outcome=WriteOutcome.REINFORCE_SKIPPED,
                    operation="ignore",
                    memory_id=existing.id,
                    state=existing.lifecycle_state,
                    reason="所有 source_event 均已计入，不重复强化",
                )
        else:
            new_count = 1

        # 基于独立 evidence 数量更新置信度
        trust_mult = 0.1 if proposal.trust_level == TrustLevel.TRUSTED.value else 0.05
        existing.confidence = min(1.0, (existing.confidence or 0.5) + trust_mult * new_count)
        existing.reinforce_count = (existing.reinforce_count or 0) + new_count
        existing.last_reinforced_at = datetime.now(timezone.utc)
        existing.observed_at = datetime.now(timezone.utc)
        existing.record_version += 1
        existing.updated_at = datetime.now(timezone.utc)

        self._merge_reinforce_keywords(proposal, existing)
        self._write_evidence_batch(existing.id, proposal.evidence, proposal.source_event_ids)
        self._persist_proposal(
            proposal, gate_decision,
            final_op="reinforce", final_memory_id=existing.id,
        )
        self._log_event(thread_id, proposal, "memory.reinforced", existing.id)
        self._enqueue_projection(existing, "memory.reinforced")

        return WriteResult(
            outcome=WriteOutcome.WRITTEN,
            operation="reinforce",
            memory_id=existing.id,
            state=LifecycleState.ACTIVE.value,
        )

    def _merge_reinforce_keywords(
        self, proposal: MemoryProposal, existing: MemoryRecord,
    ) -> None:
        """合并检索关键词：reinforce 走轻量更新，新关键词并入而非覆盖旧值。"""
        if proposal.keywords:
            merged_keywords = set(existing.keywords or [])
            merged_keywords.update(proposal.keywords)
            existing.keywords = sorted(merged_keywords)

    def _replay_completed_write(self, proposal: MemoryProposal) -> WriteResult | None:
        """Request identity survives Forget: never turn a hidden replay into a new write."""
        if not proposal.idempotency_key:
            return None
        prior = self._db.query(MemoryProposalModel).filter(
            MemoryProposalModel.idempotency_key == proposal.idempotency_key,
        ).first()
        if prior is None or prior.final_operation not in {
            "create", "reinforce", "supersede", "revise", "merge", "promote", "ignore",
        }:
            return None
        visible_id = prior.final_memory_id or ""
        record = self._store.get_by_id(visible_id) if visible_id else None
        return WriteResult(outcome=WriteOutcome.REINFORCE_SKIPPED, operation="ignore",
                           memory_id=record.id if record is not None else "",
                           state=record.lifecycle_state if record is not None else "",
                           reason="request_already_processed")

    def _proposal_already_persisted(self, proposal: MemoryProposal) -> bool:
        """同 idempotency_key 的 proposal 是否已持久化（重复请求判定）。"""
        ikey = proposal.idempotency_key
        if not ikey:
            return False
        return self._db.query(MemoryProposalModel).filter(
            MemoryProposalModel.idempotency_key == ikey
        ).first() is not None

    def _execute_supersede_or_revise(
        self,
        proposal: MemoryProposal,
        resolution: ResolutionResult,
        gate_decision: GateDecision,
        thread_id: str,
    ) -> WriteResult:
        """Supersede or revise: create new record, mark old as superseded, write lineage.

        Gate 判定为 candidate（低置信）的提案不允许顶掉现有 active 记忆：
        降级为 create-as-candidate（不动旧记录）。
        """
        old: MemoryRecord | None = resolution.existing_record
        if old is None:
            return WriteResult(
                outcome=WriteOutcome.FAILED,
                reason="没有可 supersede 或 revise 的现有记忆",
            )

        if not ForgetVisibilityService.filter_memory_ids(self._db, [old.id]):
            return WriteResult(outcome=WriteOutcome.FAILED, reason="decision_target_stale")

        if gate_decision.decision == "candidate":
            # 低置信提案不得 supersede 高置信 active 记忆：仅新建 candidate。
            record: MemoryRecord = self._store.create_record(
                proposal=proposal,
                lifecycle_state=LifecycleState.CANDIDATE.value,
                validity_state=ValidityState.VALID.value,
            )
            self._write_evidence_batch(record.id, proposal.evidence, proposal.source_event_ids)
            self._persist_proposal(
                proposal, gate_decision,
                final_op="create", final_memory_id=record.id,
            )
            self._log_event(thread_id, proposal, "memory.created", record.id)
            self._enqueue_projection(record, "memory.created")
            return WriteResult(
                outcome=WriteOutcome.WRITTEN,
                operation="create",
                memory_id=record.id,
                state=LifecycleState.CANDIDATE.value,
                reason=(
                    f"低置信提案不执行 {resolution.operation}，"
                    "降级为 candidate 新建，保留原 active 记忆"
                ),
            )

        # Mark old validity as superseded, keep lifecycle as-is
        old.validity_state = ValidityState.SUPERSEDED.value
        old.record_version += 1
        old.updated_at = datetime.now(timezone.utc)

        # Create new
        new_record: MemoryRecord = self._store.create_record(
            proposal=proposal,
            lifecycle_state=LifecycleState.ACTIVE.value,
            validity_state=ValidityState.VALID.value,
            supersedes=old.id,
            revision_of=old.id if resolution.operation == "revise" else None,
            revision_num=(old.revision_num or 1) + 1,
        )

        # Bidirectional link
        old.superseded_by = new_record.id

        # Lineage
        self._db.add(MemoryLineage(
            predecessor_id=old.id,
            successor_id=new_record.id,
            operation=resolution.operation,
            reason=resolution.reason,
        ))

        self._write_evidence_batch(new_record.id, proposal.evidence, proposal.source_event_ids)
        self._persist_proposal(
            proposal, gate_decision,
            final_op=resolution.operation, final_memory_id=new_record.id,
        )
        self._log_event(thread_id, proposal, "memory.superseded", new_record.id)
        # 新记录作为 active 记忆写入向量库（upsert，不删除）
        self._enqueue_projection(new_record, "memory.created")
        # 旧记录已失效，从向量库移除其旧向量（delete only）
        self._enqueue_projection(old, "memory.superseded")

        return WriteResult(
            outcome=WriteOutcome.WRITTEN,
            operation=resolution.operation,
            memory_id=new_record.id,
            state=LifecycleState.ACTIVE.value,
            superseded_ids=[old.id],
        )

    def _execute_merge(
        self,
        proposal: MemoryProposal,
        resolution: ResolutionResult,
        gate_decision: GateDecision,
        thread_id: str,
    ) -> WriteResult:
        """Merge multiple existing records into one new record."""
        old_ids: list[str] = [r.id for r in resolution.existing_records]
        if set(ForgetVisibilityService.filter_memory_ids(self._db, old_ids)) != set(old_ids):
            return WriteResult(outcome=WriteOutcome.FAILED, reason="merge_source_blocked")
        inherited = {
            ref.source_id for ref in self._db.query(ContentProvenanceRef).filter(
                ContentProvenanceRef.owner_type == "memory_record",
                ContentProvenanceRef.owner_id.in_(old_ids),
                ContentProvenanceRef.source_type == "event",
            ).all()
        }
        proposal.source_event_ids = list(dict.fromkeys([*proposal.source_event_ids, *sorted(inherited)]))
        from aiive.memory.graph_types import GraphFact
        from aiive.memory.memory_types import Sensitivity

        facts = {(f.subject, f.predicate, f.object) for f in proposal.graph_facts}
        sensitivity = [level.value for level in Sensitivity]
        for old in resolution.existing_records:
            if sensitivity.index(old.sensitivity) > sensitivity.index(proposal.sensitivity):
                proposal.sensitivity = old.sensitivity
            proposal.keywords = list(dict.fromkeys([*proposal.keywords, *(old.keywords or [])]))
            for raw in old.graph_facts or []:
                fact = GraphFact.model_validate(raw)
                key = (fact.subject, fact.predicate, fact.object)
                if key not in facts:
                    proposal.graph_facts.append(fact)
                    facts.add(key)
            old.validity_state = ValidityState.SUPERSEDED.value
            old.record_version += 1
            old.updated_at = datetime.now(timezone.utc)

        new_record: MemoryRecord = self._store.create_record(
            proposal=proposal,
            lifecycle_state=LifecycleState.ACTIVE.value,
            validity_state=ValidityState.VALID.value,
        )

        new_record.pinned = any(old.pinned for old in resolution.existing_records)
        # Update bidirectional links
        for old in resolution.existing_records:
            old.superseded_by = new_record.id
            self._db.add(MemoryLineage(
                predecessor_id=old.id,
                successor_id=new_record.id,
                operation=LineageOperation.MERGE.value,
                reason=resolution.reason,
            ))

        self._write_evidence_batch(new_record.id, proposal.evidence, proposal.source_event_ids)
        self._persist_proposal(
            proposal, gate_decision,
            final_op="merge", final_memory_id=new_record.id,
        )
        self._log_event(thread_id, proposal, "memory.merged", new_record.id)
        self._enqueue_projection(new_record, "memory.merged")
        for old in resolution.existing_records:
            self._enqueue_projection(old, "memory.merged")

        return WriteResult(
            outcome=WriteOutcome.WRITTEN,
            operation="merge",
            memory_id=new_record.id,
            state=LifecycleState.ACTIVE.value,
            superseded_ids=old_ids,
        )

    # ------------------------------------------------------------------
    # Persistence helpers
    # ------------------------------------------------------------------

    def _persist_proposal(
        self,
        proposal: MemoryProposal,
        gate_decision: GateDecision,
        final_op: str,
        final_memory_id: str = "",
    ) -> None:
        """Persist a MemoryProposal to the memory_proposals table.

        Checks idempotency_key before insert to safely handle retries
        and batch deduplication without raising UniqueViolation.
        """
        ikey: str = proposal.idempotency_key
        if ikey:
            existing = self._db.query(MemoryProposalModel).filter(
                MemoryProposalModel.idempotency_key == ikey
            ).first()
            if existing is not None:
                logger.debug(
                    "Proposal idempotency_key already exists, skipping: %s", ikey
                )
                return

        mp = MemoryProposalModel(
            proposal_id=proposal.proposal_id,
            source_event_ids=proposal.source_event_ids,
            memory_type=proposal.memory_type,
            canonical_key=proposal.canonical_key,
            scope_type=proposal.scope_type,
            scope_id=proposal.scope_id,
            content=proposal.content,
            structured_value=proposal.structured_value,
            evidence=[e.model_dump() for e in proposal.evidence],
            trust_level=proposal.trust_level,
            sensitivity=proposal.sensitivity,
            confidence=proposal.confidence,
            importance=proposal.importance,
            stability=proposal.stability,
            stability_score=proposal.stability_score,
            proposed_operation=proposal.proposed_operation,
            gate_decision=gate_decision.decision,
            gate_reason=gate_decision.reason,
            blocked_reason=gate_decision.blocked_reason,
            final_operation=final_op,
            final_memory_id=final_memory_id or None,
            requires_confirmation=gate_decision.requires_confirmation,
            extractor_name=proposal.extractor_name,
            extractor_version=proposal.extractor_version,
            idempotency_key=proposal.idempotency_key,
            raw_payload=proposal.raw_payload,
            normalized_payload=proposal.normalized_payload,
            # Phase 2: execution mode + retention + durability
            execution_mode=proposal.execution_mode,
            retention_policy=proposal.retention_policy,
            valid_to=proposal.valid_to,
            durable=proposal.durable,
            source_turn_id=proposal.source_turn_id or None,
            source_turn_record_id=proposal.source_turn_record_id or None,
        )
        # 防御层：极端并发/重试下唯一约束仍可能冲突，用保存点隔离单次插入。
        # 冲突时回滚到保存点、确认后跳过，绝不污染整条事务（PendingRollbackError）。
        try:
            with self._db.begin_nested():
                self._db.add(mp)
                self._db.flush()
        except IntegrityError:
            # SAVEPOINT 回滚已自动 expunge 保存点内新增对象；仅当对象仍在
            # session 中才显式 expunge，避免 InvalidRequestError。
            if mp in self._db:
                self._db.expunge(mp)
            if ikey:
                recheck = self._db.query(MemoryProposalModel).filter(
                    MemoryProposalModel.idempotency_key == ikey
                ).first()
                if recheck is not None:
                    logger.warning(
                        "幂等键冲突，跳过重复 proposal: %s", ikey
                    )
                    return
            logger.exception("Proposal 幂等键冲突但记录缺失，需排查: %s", ikey)
            raise

    def _write_evidence_batch(
        self, memory_id: str, evidence: list[EvidenceItem],
        source_event_ids: list[str] | None = None,
    ) -> None:
        """Write evidence items and durable Memory → Event provenance refs.

        ContentProvenanceRef 持久化「MemoryRecord ← Event」来源关系。
        MemoryEvidence 会在 Forget purge 阶段被物理删除，但 ProvenanceRef
        必须存活，供读取侧可见性屏蔽、防重抽与 Summary 重建长期反查。
        与 MemoryEvidence 同事务写入；按唯一约束去重，保证幂等。
        """
        src_event_ids = set(source_event_ids or []) | {
            ev.source_event_id for ev in evidence if ev.source_event_id
        }
        if src_event_ids:
            existing = {
                row[0] for row in self._db.query(ContentProvenanceRef.source_id).filter(
                    ContentProvenanceRef.owner_type == "memory_record",
                    ContentProvenanceRef.owner_id == memory_id,
                    ContentProvenanceRef.source_type == "event",
                    ContentProvenanceRef.source_id.in_(src_event_ids),
                ).all()
            }
            for eid in src_event_ids - existing:
                self._db.add(ContentProvenanceRef(
                    owner_type="memory_record",
                    owner_id=memory_id,
                    source_type="event",
                    source_id=eid,
                ))
        for ev in evidence:
            self._db.add(MemoryEvidence(
                memory_id=memory_id,
                source_event_id=ev.source_event_id,
                source_type=ev.source_type,
                trust_level=ev.trust_level,
                relation=ev.relation,
                content_span=ev.content_span,
            ))

    def _log_event(
        self, thread_id: str, proposal: MemoryProposal,
        event_type: str, memory_id: str,
    ) -> None:
        """记录一条记忆生命周期事件。

        委托共享 `MemoryMutationExecutor.log_event`：事件写入在 SAVEPOINT 内单独
        flush 并隔离，失败仅丢弃事件本身，不污染外层维护事务。
        """
        if not thread_id:
            return
        self._executor.log_event(
            trace_id=proposal.proposal_id,
            event_type=event_type,
            memory_id=memory_id,
            payload={
                "memory_id": memory_id,
                "canonical_key": proposal.canonical_key,
                "memory_type": proposal.memory_type,
                "operation": event_type,
            },
            thread_id=thread_id,
        )

    def _enqueue_projection(
        self,
        record: MemoryRecord,
        event_type: str,
    ) -> None:
        """Enqueue async projection outbox jobs.

        委托到共享的 `MemoryMutationExecutor.enqueue_projection`（唯一投影入队入口），
        与生命周期维护路径复用同一套投影语义，避免出现两份逻辑（L 节）。
        """
        self._executor.enqueue_projection(record, event_type)

    # ------------------------------------------------------------------
    # Advisory lock helpers
    # ------------------------------------------------------------------

    # -- Forget 并发控制锁（共享/排他） --------------------------------

    def _acquire_shared_write_lock(self) -> None:
        """写入路径：获取全局 Forget 共享事务锁（实现在 concurrency 模块）。

        必须在任何「读取 Shield / 写记忆」之前调用，并由当前事务一直持有到
        COMMIT/ROLLBACK。多个写入共享锁互不阻塞；Forget Phase A 的排他锁
        会与所有在途写入互斥。
        """
        acquire_forget_shared_lock(self._db)

    @staticmethod
    def _compute_lock_id(
        canonical_key: str, scope_type: str, scope_id: str | None
    ) -> int:
        """Compute a deterministic pg_advisory_lock key."""
        raw = f"{canonical_key}|{scope_type}|{scope_id or ''}"
        # Take first 8 bytes of sha256 → signed 64-bit integer
        digest = hashlib.sha256(raw.encode()).digest()[:8]
        return struct.unpack("q", digest)[0]  # type: ignore[no-any-return]

    def _acquire_lock(self, lock_id: int) -> None:
        """Acquire pg_advisory_xact_lock (released at transaction end).

        On non-PostgreSQL backends (SQLite tests): advisory lock is silently
        skipped (no-op). On PostgreSQL, failures propagate — silently swallowing
        a lock failure would break the concurrency guarantee.
        """
        try:
            bind = self._db.get_bind()
            dialect_name = bind.dialect.name
        except Exception:
            dialect_name = ""
        if dialect_name != "postgresql":
            logger.debug("Advisory lock skipped (non-PostgreSQL backend: %s)", dialect_name or "unknown")
            return
        self._db.execute(
            __import__("sqlalchemy").text("SELECT pg_advisory_xact_lock(:id)"),
            {"id": lock_id},
        )

    def _release_lock(self, _lock_id: int) -> None:
        """pg_advisory_xact_lock is auto-released at transaction end.
        This is a no-op kept for API symmetry."""
        pass
