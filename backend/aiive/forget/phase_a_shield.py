"""普通遗忘同步清除长期记忆。涉及历史删除时执行 Phase A 立即屏蔽事务。

职责:
  单次短事务内完成:
    1. 创建 ForgetOperation
    2. 冻结 ForgetSelectorManifest
    3. 物化 ForgetShield（选择器级 + 实体级）
    4. 写入 ForgetTombstone
    5. 目标 MemoryRecord → forgotten
    6. CoreMemoryBlock 删除
    7. RetrievalIndexEntry tombstone
    8. enqueue Cascade OutboxJob + ForgetStageRun

  只有 Phase A 成功，工具才返回 "forget accepted and shielded"。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from itertools import batched
from typing import Any

from sqlalchemy import bindparam, cast, null, text as sa_text, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from aiive.db.forget_models import (
    ContentProvenanceRef,
    ForgetOperation,
    ForgetSelectorManifest,
    ForgetShield,
    ForgetStageRun,
    ForgetTarget,
    ForgetTombstone,
)
from aiive.db.models import (
    CoreMemoryBlock,
    MemoryEvidence,
    MemoryRecord,
    MemoryVectorProjection,
    OutboxJob,
    RetrievalIndexEntry,
    RetrievalIndexToken,
)
from aiive.forget.concurrency import acquire_forget_exclusive_lock
from aiive.forget.fingerprint import compute_value_fingerprint
from aiive.forget.selector_normalizer import (
    MAX_INLINE_SHIELD_TARGETS,
    compute_normalized_shield_key,
    compute_selector_hash,
    normalize_selector,
)

logger = logging.getLogger(__name__)

# 受保护的 external_world writing 工具（非删除性，仅屏蔽）
_SHIELD_FORGET_OPERATION_KEY_PREFIX = "forget:"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _new_id() -> str:
    return str(uuid.uuid4())


def _parse_dt(value: Any) -> datetime | None:
    """把 selector_payload 中的 ISO 字符串还原为 datetime（DateTime 列需要）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, TypeError):
            return None
    return None


# ═══════════════════════════════════════════════════════════════════
# Phase A 主入口
# ═══════════════════════════════════════════════════════════════════


def execute_phase_a_shield(
    session: Session,
    *,
    mode: str,
    memory_ids: list[str] | None = None,
    turn_ids: list[str] | None = None,
    event_ids: list[str] | None = None,
    thread_id: str | None = None,
    canonical_key: str | None = None,
    scope_type: str | None = None,
    scope_id: str | None = None,
    time_from: datetime | None = None,
    time_to: datetime | None = None,
    all_user_data: bool = False,
    reason: str = "",
    requested_by: str = "",
    operation_key: str | None = None,
) -> dict[str, Any]:
    """执行 Phase A 立即屏蔽事务。

    必须在调用方的 session 事务边界内调用；不单独管理事务。

    并发控制：本函数是 Phase A 唯一的排他锁入口。在计算 cutoff、创建
    Operation / Shield / Tombstone 之前获取全局 Forget 排他事务锁，锁由当前
    事务持有到 COMMIT / ROLLBACK。所有调用方（REST API → handle_forget、
    Agent Forget Tool、MemoryWriteService.forget、内部直接调用）都经由此处，
    不存在绕过锁协议的路径。

    Returns:
        { "operation_id": str, "operation_key": str, "status": "shielded",
          "shielded_at": str, "target_count": int }
    """

    # 0. 执行授权交接：同线程若仍持有 Outbox 共享执行授权，必须先释放，
    #    否则「持共享锁再排队等排他锁」会永久自锁（Agent Task / ConflictReply /
    #    Forget Tool 都可能在执行授权内嵌套调用本函数）。
    #    释放只影响锁，不影响本 session 的事务；Phase A 提交后由调用方
    #    resume_execution_authorization() 重新获取。
    from aiive.worker.outbox_execution_auth import release_execution_authorization

    release_execution_authorization()

    # 1. 统一排他锁入口：先与所有在途 MemoryWrite 互斥，再计算 cutoff。
    #    等待锁期间提交的写入必然早于 cutoff，不会被本次遗忘遗漏。
    acquire_forget_exclusive_lock(session)

    now = _utcnow()
    op_id = _new_id()
    op_key = operation_key or f"{_SHIELD_FORGET_OPERATION_KEY_PREFIX}{op_id}"

    # 1. 规范化 selector
    selector_payload = normalize_selector(
        mode=mode,
        memory_ids=memory_ids,
        turn_ids=turn_ids,
        event_ids=event_ids,
        thread_id=thread_id,
        canonical_key=canonical_key,
        scope_type=scope_type,
        scope_id=scope_id,
        time_from=time_from,
        time_to=time_to,
        all_user_data=all_user_data,
    )
    selector_hash = compute_selector_hash(selector_payload)
    cutoff = now  # 只处理早于当前时刻的数据

    # 2. 创建 ForgetOperation
    operation = ForgetOperation(
        id=op_id,
        operation_key=op_key,
        mode=mode,
        selector_type=selector_payload["selector_type"],
        selector_hash=selector_hash,
        status="shielded",
        requested_by=requested_by,
        reason_code=reason[:64] if reason else None,
        target_count=0,
        shielded_at=now,
    )
    session.add(operation)
    session.flush()

    # 文件是长期记忆的投影，两种路径都在事务提交后刷新。
    from aiive.config import settings
    if settings.aiive_memory_file_projection_enabled:
        session.add(OutboxJob(
            operation_id=f"forget:{op_id}:file_projection",
            job_type="memory_markdown_project",
            status="pending",
            payload={"schema_version": 1, "forget_operation_id": op_id},
            trace_id=op_id,
            max_retries=3,
        ))

    if mode == "memory_only":
        operation.target_count = _forget_memories(session, op_id, selector_payload, now)
        operation.status = "verified"
        operation.verified_at = operation.purged_at = now
        session.flush()
        return {
            "operation_id": op_id, "operation_key": op_key, "status": operation.status,
            "shielded_at": now.isoformat(), "target_count": operation.target_count,
        }

    # 3. 冻结 ForgetSelectorManifest
    manifest = ForgetSelectorManifest(
        id=_new_id(),
        forget_operation_id=op_id,
        selector_type=selector_payload["selector_type"],
        selector_payload=selector_payload,
        selector_payload_hash=selector_hash,
        cutoff_created_at=cutoff,
        frozen_at=now,
    )
    session.add(manifest)

    # 4. 物化选择器级 Shield
    _materialize_selector_shields(
        session, op_id, selector_payload, cutoff, now,
    )

    # 5. 实体级 Shield（仅 bounded explicit IDs）
    _materialize_entity_shields(
        session, op_id, selector_payload, now,
    )

    # 6. Tombstone（仅 bounded explicit IDs / memory）
    target_count = _write_tombstones_and_forget_memories(
        session, op_id, memory_ids, turn_ids, event_ids, now,
    )

    # 6b. 有界显式 memory_ids：Phase A 立即屏蔽其来源 Event。
    #     宽选择器 / 超限 ID 不在此枚举（避免 Phase A 无界扫描），改由读取侧
    #     经「选择器 Shield + Memory → Event Provenance」即时判定（见
    #     ForgetVisibilityService._source_memory_blocked_event_ids）。
    if memory_ids and len(memory_ids) <= MAX_INLINE_SHIELD_TARGETS:
        _shield_source_events_for_memory_ids(session, op_id, memory_ids, now)

    # 7. 仅 bounded explicit Memory IDs 冻结 Target
    if memory_ids and len(memory_ids) <= MAX_INLINE_SHIELD_TARGETS:
        _freeze_initial_targets(session, op_id, memory_ids, now)

    # 8. CoreMemoryBlock 删除（直接删相关 block）
    _delete_core_memory_blocks(session, memory_ids)

    # 9. RetrievalIndexEntry tombstone（仅 bounded memory_ids）
    if memory_ids:
        _tombstone_retrieval_entries(session, memory_ids, now)

    # 11. enqueue Cascade OutboxJob + ForgetStageRun
    cascade_op_id = f"forget:{op_id}:cascade"
    cascade_job = OutboxJob(
        operation_id=cascade_op_id,
        job_type="forget_cascade",
        status="pending",
        payload={
            "forget_operation_id": op_id,
            "operation_key": op_key,
            "mode": mode,
        },
        max_retries=3,
    )
    session.add(cascade_job)
    session.flush()  # 获取 cascade_job.id

    stage_run = ForgetStageRun(
        id=_new_id(),
        forget_operation_id=op_id,
        stage="cascade",
        outbox_job_id=cascade_job.id,
        status="pending",
    )
    session.add(stage_run)

    # 11. 更新 operation target_count
    operation.target_count = target_count

    return {
        "operation_id": op_id,
        "operation_key": op_key,
        "status": "shielded",
        "shielded_at": now.isoformat(),
        "target_count": target_count,
    }


# ═══════════════════════════════════════════════════════════════════
# 子步骤
# ═══════════════════════════════════════════════════════════════════


def _materialize_selector_shields(
    session: Session,
    operation_id: str,
    selector_payload: dict[str, Any],
    cutoff: datetime,
    now: datetime,
) -> None:
    """物化选择器级 Shield（不枚举 Target）。"""
    selector_type = selector_payload["selector_type"]

    if selector_type in ("all_user_data",):
        shield = ForgetShield(
            id=_new_id(),
            forget_operation_id=operation_id,
            selector_type=selector_type,
            all_user_data=True,
            cutoff_created_at=cutoff,
            status="active",
            normalized_shield_key=compute_normalized_shield_key(
                operation_id, selector_type,
                cutoff_created_at=cutoff,
            ),
            created_at=now,
        )
        session.add(shield)
        return

    if selector_type == "thread" and selector_payload.get("thread_id"):
        shield = ForgetShield(
            id=_new_id(),
            forget_operation_id=operation_id,
            selector_type=selector_type,
            thread_id=selector_payload["thread_id"],
            cutoff_created_at=cutoff,
            status="active",
            normalized_shield_key=compute_normalized_shield_key(
                operation_id, selector_type,
                thread_id=selector_payload["thread_id"],
                cutoff_created_at=cutoff,
            ),
            created_at=now,
        )
        session.add(shield)
        return

    if selector_type == "time_range":
        shield = ForgetShield(
            id=_new_id(),
            forget_operation_id=operation_id,
            selector_type=selector_type,
            time_from=_parse_dt(selector_payload.get("time_from")),
            time_to=_parse_dt(selector_payload.get("time_to")),
            cutoff_created_at=cutoff,
            status="active",
            normalized_shield_key=compute_normalized_shield_key(
                operation_id, selector_type,
                cutoff_created_at=cutoff,
            ),
            created_at=now,
        )
        session.add(shield)
        return

    if selector_type == "scope" and selector_payload.get("scope_type"):
        shield = ForgetShield(
            id=_new_id(),
            forget_operation_id=operation_id,
            selector_type=selector_type,
            scope_type=selector_payload["scope_type"],
            scope_id=selector_payload.get("scope_id"),
            cutoff_created_at=cutoff,
            status="active",
            normalized_shield_key=compute_normalized_shield_key(
                operation_id, selector_type,
                scope_type=selector_payload["scope_type"],
                scope_id=selector_payload.get("scope_id"),
                cutoff_created_at=cutoff,
            ),
            created_at=now,
        )
        session.add(shield)
        return

    if selector_type == "canonical_key" and selector_payload.get("canonical_key"):
        shield = ForgetShield(
            id=_new_id(),
            forget_operation_id=operation_id,
            selector_type=selector_type,
            canonical_key=selector_payload["canonical_key"],
            cutoff_created_at=cutoff,
            status="active",
            normalized_shield_key=compute_normalized_shield_key(
                operation_id, selector_type,
                cutoff_created_at=cutoff,
            ),
            created_at=now,
        )
        session.add(shield)
        return

    # memory_ids / turn_ids / event_ids：无论是否超过内联上限，均由
    # _materialize_entity_shields 写实体级 Shield（超限时同事务分批写入），
    # 保证 Phase A「已屏蔽」承诺对每个显式 ID 均可匹配。
    # 此处不再写无任何可匹配字段的选择器级 Shield（该 Shield 永不命中）。
    return


def _materialize_entity_shields(
    session: Session,
    operation_id: str,
    selector_payload: dict[str, Any],
    now: datetime,
) -> None:
    """为 bounded explicit IDs 写实体级 Shield。

    memory_ids / turn_ids / event_ids 选择器均写实体级 Shield；超过
    MAX_INLINE_SHIELD_TARGETS 时同样逐条写入（同事务分批），保证 Phase A
    的立即屏蔽承诺（此前超限时 Shield 不携带任何可匹配字段 → 承诺落空）。
    canonical_key / thread / time_range / scope / all_user_data 不写实体级。
    """
    selector_type = selector_payload["selector_type"]
    if selector_type not in ("memory_ids", "turn_ids", "event_ids"):
        return
    if selector_type == "memory_ids":
        for mid in selector_payload.get("memory_ids", []):
            shield = ForgetShield(
                id=_new_id(),
                forget_operation_id=operation_id,
                selector_type=selector_type,
                target_type="memory_record",
                target_id=mid,
                cutoff_created_at=now,
                status="active",
                normalized_shield_key=compute_normalized_shield_key(
                    operation_id, selector_type,
                    target_type="memory_record", target_id=mid,
                ),
                created_at=now,
            )
            session.add(shield)
    elif selector_type == "turn_ids":
        for tid in selector_payload.get("turn_ids", []):
            shield = ForgetShield(
                id=_new_id(),
                forget_operation_id=operation_id,
                selector_type=selector_type,
                target_type="turn_record",
                target_id=tid,
                cutoff_created_at=now,
                status="active",
                normalized_shield_key=compute_normalized_shield_key(
                    operation_id, selector_type,
                    target_type="turn_record", target_id=tid,
                ),
                created_at=now,
            )
            session.add(shield)
    elif selector_type == "event_ids":
        for eid in selector_payload.get("event_ids", []):
            shield = ForgetShield(
                id=_new_id(),
                forget_operation_id=operation_id,
                selector_type=selector_type,
                target_type="event",
                target_id=eid,
                cutoff_created_at=now,
                status="active",
                normalized_shield_key=compute_normalized_shield_key(
                    operation_id, selector_type,
                    target_type="event", target_id=eid,
                ),
                created_at=now,
            )
            session.add(shield)


def _write_tombstones_and_forget_memories(
    session: Session,
    operation_id: str,
    memory_ids: list[str] | None,
    turn_ids: list[str] | None,
    event_ids: list[str] | None,
    now: datetime,
) -> int:
    """写入 Tombstone 并将目标 MemoryRecord 置为 forgotten。

    仅对 bounded explicit IDs 处理；宽选择器的 Tombstone 由 Cascade Batch 补充。
    """
    target_count = 0


    # Memory Tombstones
    if memory_ids and len(memory_ids) <= MAX_INLINE_SHIELD_TARGETS:
        records = {r.id: r for r in session.query(
            MemoryRecord.id, MemoryRecord.canonical_key, MemoryRecord.content,
        ).filter(MemoryRecord.id.in_(memory_ids))}
        for mid in memory_ids:
            # 计算内容指纹（HMAC-SHA256）：用于 reingestion 时按 canonical_key+value_fingerprint 拦截
            value_fingerprint = None
            fingerprint_key_version = None
            rec = records.get(mid)
            if rec is not None:
                try:
                    value_fingerprint, fingerprint_key_version = compute_value_fingerprint(
                        f"{rec.canonical_key}|{rec.content or ''}"
                    )
                except Exception:
                    logger.warning("计算 memory %s 内容指纹失败，跳过指纹写入", mid)
            tombstone = ForgetTombstone(
                id=_new_id(),
                forget_operation_id=operation_id,
                target_type="memory_record",
                target_id=mid,
                canonical_key=rec.canonical_key if rec else None,
                value_fingerprint=value_fingerprint,
                fingerprint_key_version=fingerprint_key_version,
                block_visibility=True,
                block_reingestion=True,
                content_purged=False,
                allow_audit_read=False,
                reason_code="forget",
                created_at=now,
            )
            session.add(tombstone)
            target_count += 1

        # 置 MemoryRecord.lifecycle_state = forgotten
        session.execute(
            update(MemoryRecord).where(MemoryRecord.id.in_(memory_ids))
            .values(lifecycle_state="forgotten", updated_at=now)
            .execution_options(synchronize_session="fetch")
        )
        session.query(MemoryVectorProjection).filter(
            MemoryVectorProjection.memory_id.in_(memory_ids)
        ).delete(synchronize_session=False)

    # Event Tombstones
    if event_ids and len(event_ids) <= MAX_INLINE_SHIELD_TARGETS:
        for eid in event_ids:
            tombstone = ForgetTombstone(
                id=_new_id(),
                forget_operation_id=operation_id,
                target_type="event",
                target_id=eid,
                block_visibility=True,
                block_reingestion=True,
                content_purged=False,
                allow_audit_read=False,
                reason_code="forget",
                source_event_id=eid,
                created_at=now,
            )
            session.add(tombstone)
            target_count += 1

    # Turn Tombstones
    if turn_ids and len(turn_ids) <= MAX_INLINE_SHIELD_TARGETS:
        for tid in turn_ids:
            tombstone = ForgetTombstone(
                id=_new_id(),
                forget_operation_id=operation_id,
                target_type="turn_record",
                target_id=tid,
                block_visibility=True,
                block_reingestion=True,
                content_purged=False,
                allow_audit_read=False,
                reason_code="forget",
                source_turn_record_id=tid,
                created_at=now,
            )
            session.add(tombstone)
            target_count += 1

    return target_count


def _shield_source_events_for_memory_ids(
    session: Session,
    operation_id: str,
    memory_ids: list[str],
    now: datetime,
) -> None:
    """有界显式 memory_ids：Phase A 立即屏蔽其来源 Event。

    来源关系取 ContentProvenanceRef（持久，Evidence 删除后仍存活），并兼容
    MemoryEvidence（回填迁移前的存量数据）。仅写实体级 Shield 作为临时即时
    屏蔽层；长期屏蔽由 Cascade 阶段持久化的 source Event Tombstone 承担，
    Shield 在 verify 成功后 retire。

    仅对 bounded explicit memory_ids 调用，不对宽选择器 / 超限 ID 在 Phase A
    无界枚举全部记录。
    """
    src_event_ids: set[str] = set()
    for row in session.query(ContentProvenanceRef.source_id).filter(
        ContentProvenanceRef.owner_type == "memory_record",
        ContentProvenanceRef.source_type == "event",
        ContentProvenanceRef.owner_id.in_(memory_ids),
    ).all():
        if row[0]:
            src_event_ids.add(row[0])
    for row in session.query(MemoryEvidence.source_event_id).filter(
        MemoryEvidence.memory_id.in_(memory_ids),
        MemoryEvidence.source_event_id.isnot(None),
    ).all():
        eid = row[0]
        if eid:
            src_event_ids.add(eid)

    for eid in sorted(src_event_ids):
        session.add(ForgetShield(
            id=_new_id(),
            forget_operation_id=operation_id,
            selector_type="memory_ids",
            target_type="event",
            target_id=eid,
            cutoff_created_at=now,
            status="active",
            normalized_shield_key=compute_normalized_shield_key(
                operation_id, "memory_ids",
                target_type="event", target_id=eid,
            ),
            created_at=now,
        ))


def _freeze_initial_targets(
    session: Session,
    operation_id: str,
    memory_ids: list[str],
    now: datetime,
) -> None:
    """仅对 bounded explicit Memory IDs 冻结初始 Target（Phase B 不再重新发现）。"""
    for mid in memory_ids:
        target = ForgetTarget(
            id=_new_id(),
            forget_operation_id=operation_id,
            target_type="memory_record",
            target_id=mid,
            batch_no=0,
            frozen_at=now,
        )
        session.add(target)


def _delete_core_memory_blocks(
    session: Session,
    memory_ids: list[str] | None,
) -> None:
    """删除/剥离关联的 CoreMemoryBlock，防止被忘内容经 Core Memory 泄漏。

    仅 bounded explicit memory_ids 在 Phase A 精确处理；宽选择器（memory_ids 为
    None）由 Cascade 阶段细粒度处理。被忘 memory 从 block.source_memory_ids 移除；
    若 block 不再引用任何 memory，则整块删除。
    """
    if not memory_ids:
        return
    dialect = session.get_bind().dialect.name
    for mid in memory_ids:
        # source_memory_ids 是 JSON 列；PostgreSQL 的 json 类型不支持 @> 包含
        # 运算，需先 cast 成 jsonb。直接用 .contains() 会退化成 LIKE 报
        # 「operator does not exist: json ~~ text」。
        # SQLite 等其他方言无 JSONB 类型：先 LIKE 预筛，再 Python 精确过滤。
        if dialect == "postgresql":
            blocks = (
                session.query(CoreMemoryBlock)
                .filter(cast(CoreMemoryBlock.source_memory_ids, JSONB).contains([mid]))
                .all()
            )
        else:
            from sqlalchemy import String as _SAString
            candidates = (
                session.query(CoreMemoryBlock)
                .filter(cast(CoreMemoryBlock.source_memory_ids, _SAString).like(f"%{mid}%"))
                .all()
            )
            blocks = [b for b in candidates if mid in (b.source_memory_ids or [])]
        for block in blocks:
            remaining = [m for m in (block.source_memory_ids or []) if m != mid]
            if not remaining:
                session.delete(block)
            else:
                block.source_memory_ids = remaining
                block.projection_version = (block.projection_version or 1) + 1
                block.updated_at = _utcnow()

def _tombstone_retrieval_entries(
    session: Session,
    memory_ids: list[str],
    _now: datetime,
) -> None:
    """将关联的 RetrievalIndexEntry 清正文 + 删 token。

    仅 bounded memory_ids 时执行；宽选择器由 Cascade Batch 处理。
    """
    if not memory_ids:
        return
    entries = (
        session.query(RetrievalIndexEntry)
        .filter(
            RetrievalIndexEntry.source_type == "memory_record",
            RetrievalIndexEntry.source_id.in_(memory_ids),
        )
        .all()
    )
    for entry in entries:
        entry.extra_metadata = {}
        entry.search_text = ""
        entry.snippet = ""
        entry.title = "[forgotten]"
        entry.is_searchable = False
    if entries:
        session.query(RetrievalIndexToken).filter(
            RetrievalIndexToken.entry_id.in_([entry.id for entry in entries])
        ).delete(synchronize_session=False)


def clear_memory_content(db: Session, memory_ids: list[str], now: datetime) -> None:
    """清除记忆本体及其直接向量、图谱投影。"""
    ids_bind = bindparam("ids", expanding=True)
    db.execute(
        update(MemoryRecord).where(MemoryRecord.id.in_(memory_ids))
        .values(content="[forgotten]", structured_value=null(), graph_facts=null(),
                lifecycle_state="forgotten", updated_at=now)
        .execution_options(synchronize_session="fetch")
    )
    db.query(MemoryVectorProjection).filter(
        MemoryVectorProjection.memory_id.in_(memory_ids)
    ).delete(synchronize_session=False)
    # --- 时序知识图谱：关系行必须物理删除（隐私承诺），实体锚点随后清理 ---
    graph_entity_ids = [
        row[0] for row in db.execute(sa_text(
            "SELECT DISTINCT subject_entity_id FROM graph_relations "
            + "WHERE source_memory_id IN :ids "
            + "UNION SELECT DISTINCT object_entity_id FROM graph_relations "
            + "WHERE source_memory_id IN :ids"
        ).bindparams(ids_bind), {"ids": memory_ids}).all()
    ]
    db.execute(sa_text(
        "DELETE FROM graph_relations WHERE source_memory_id IN :ids"
    ).bindparams(ids_bind), {"ids": memory_ids})
    for entity_id in graph_entity_ids:
        still_used = db.execute(sa_text(
            "SELECT 1 FROM graph_relations WHERE subject_entity_id = :eid "
            + "OR object_entity_id = :eid LIMIT 1"
        ), {"eid": entity_id}).first()
        if still_used is None:
            db.execute(sa_text("DELETE FROM graph_entities WHERE id = :eid"), {"eid": entity_id})


def _forget_memories(
    db: Session, operation_id: str, selector: dict[str, Any], now: datetime,
) -> int:
    """普通遗忘在同一事务完成。保留来源 ID 防止重抽，不屏蔽来源。"""
    from aiive.forget.content_scope import select_json_array_members

    query = db.query(MemoryRecord.id, MemoryRecord.source_event_id).filter(
        MemoryRecord.lifecycle_state != "forgotten",
    )
    if selector["selector_type"] == "canonical_key":
        query = query.filter(MemoryRecord.canonical_key == selector["canonical_key"])
    elif selector["selector_type"] == "scope":
        query = query.filter(MemoryRecord.scope_type == selector["scope_type"],
                             MemoryRecord.scope_id == selector["scope_id"])
    else:
        query = query.filter(MemoryRecord.id.in_(selector["memory_ids"]))

    targets = {mid: eid for mid, eid in query.all()}
    for batch in batched(targets, MAX_INLINE_SHIELD_TARGETS):
        ids = list(batch)
        # 兼容早期仅在 evidence 或记录本身保存来源的记忆。
        sources = {(mid, targets[mid]) for mid in ids if targets[mid]}
        sources.update((mid, eid) for mid, eid in db.query(
            MemoryEvidence.memory_id, MemoryEvidence.source_event_id,
        ).filter(MemoryEvidence.memory_id.in_(ids)) if eid)
        ref = ContentProvenanceRef
        existing = set(db.query(ref.owner_id, ref.source_id).filter(
            ref.owner_type == "memory_record", ref.owner_id.in_(ids), ref.source_type == "event",
        ))
        db.add_all(ref(owner_type="memory_record", owner_id=mid, source_type="event", source_id=eid)
                   for mid, eid in sources - existing)
        db.add_all(ForgetTombstone(
            forget_operation_id=operation_id, target_type="memory_record", target_id=mid,
            block_visibility=True, block_reingestion=True, content_purged=True,
            purged_at=now, reason_code="forget", created_at=now,
        ) for mid in ids)
        clear_memory_content(db, ids, now)
        db.query(MemoryEvidence).filter(MemoryEvidence.memory_id.in_(ids)).delete(synchronize_session=False)
        # 混合块的正文仍可能含旧偏好，失效整个缓存块，其他记忆本体保留。
        blocks = select_json_array_members(db, "core_memory_blocks", "id", "source_memory_ids", ids)
        if blocks:
            db.query(CoreMemoryBlock).filter(CoreMemoryBlock.id.in_(blocks)).delete(synchronize_session="fetch")
        _tombstone_retrieval_entries(db, ids, now)
    return len(targets)
