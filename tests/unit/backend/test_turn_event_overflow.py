"""事件收件箱溢出淘汰（全离线）。

覆盖：50 条 pending 溢出后淘汰最老事件并记录可识别原因、无可淘汰时新事件仍能
拒绝且不改动已有行。
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from aiive.db.models import Thread, TurnEventInbox, TurnRecord
from aiive.runtime.turn_events import (
    DECISION_EVICTED_OVERFLOW,
    MAX_PENDING_PER_THREAD,
    OPEN_STATUSES,
    enqueue_turn_event,
    inbox_state,
)
from sqlalchemy.orm import Session

# ---------------------------------------------------------------------------
# 基础设施
# ---------------------------------------------------------------------------


def _thread(db: Session) -> Thread:
    thread = Thread(id=str(uuid.uuid4()), title="turn event overflow")
    db.add(thread)
    db.flush()
    return thread


def _running_turn(db: Session, thread: Thread) -> TurnRecord:
    turn = TurnRecord(
        thread_id=thread.id,
        turn_id=str(uuid.uuid4()),
        turn_sequence=1,
        status="running",
        execution_id="exec-overflow",
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=5),
        request_fingerprint="fp",
        source="user",
    )
    db.add(turn)
    db.commit()
    return turn


def _enqueue(
    db: Session, thread: Thread, *, key: str, index: int, priority: int = 50,
) -> TurnEventInbox:
    row = enqueue_turn_event(
        db,
        thread_id=thread.id,
        event_type="goal_trigger_fired",
        source="goal_trigger",
        dedupe_key=key,
        priority=priority,
        payload={"reason": f"event-{index}"},
    )
    assert row is not None
    # 显式错开创建时间，使“最老事件”在测试中确定。
    row.created_at = datetime(2026, 10, 28, 12, 0, 0, tzinfo=UTC) + timedelta(seconds=index)
    db.flush()
    return row


def _fill_and_overflow(db: Session, thread: Thread, *, keys: list[str]) -> str:
    """填满收件箱并再入队一条，返回被淘汰事件的 dedupe_key。"""
    rows = [_enqueue(db, thread, key=key, index=index) for index, key in enumerate(keys)]
    db.commit()
    oldest_key = rows[0].dedupe_key
    _enqueue(db, thread, key="evt-overflow-new", index=len(keys))
    db.commit()
    return oldest_key


# 溢出淘汰与可识别原因
# ---------------------------------------------------------------------------


def test_overflow_evicts_oldest_pending_with_reason(db_session: Session) -> None:
    thread = _thread(db_session)
    _running_turn(db_session, thread)
    keys = [f"evt-{index:02d}" for index in range(MAX_PENDING_PER_THREAD)]
    oldest_key = _fill_and_overflow(db_session, thread, keys=keys)

    db_session.expire_all()
    evicted = db_session.query(TurnEventInbox).filter(
        TurnEventInbox.dedupe_key == oldest_key,
    ).one()
    assert evicted.status == "expired"
    assert evicted.decision == DECISION_EVICTED_OVERFLOW

    open_rows = db_session.query(TurnEventInbox).filter(
        TurnEventInbox.thread_id == thread.id,
        TurnEventInbox.status.in_(OPEN_STATUSES),
    ).count()
    assert open_rows == MAX_PENDING_PER_THREAD
    assert inbox_state(db_session, "evt-overflow-new") == "pending"


def test_nothing_evictable_rejects_new_event_without_touching_rows(db_session: Session) -> None:
    thread = _thread(db_session)
    _running_turn(db_session, thread)
    for index in range(MAX_PENDING_PER_THREAD):
        _enqueue(db_session, thread, key=f"evt-{index:02d}", index=index)
    db_session.commit()
    # 全部转成 injected：没有 pending 可淘汰。
    db_session.query(TurnEventInbox).filter(
        TurnEventInbox.thread_id == thread.id,
    ).update({TurnEventInbox.status: "injected"})
    db_session.commit()

    rejected = enqueue_turn_event(
        db_session,
        thread_id=thread.id,
        event_type="goal_trigger_fired",
        source="goal_trigger",
        dedupe_key="evt-rejected",
        payload={"reason": "overflow"},
    )
    db_session.commit()

    assert rejected is None
    assert inbox_state(db_session, "evt-rejected") == ""
    assert db_session.query(TurnEventInbox).filter(
        TurnEventInbox.thread_id == thread.id,
        TurnEventInbox.status == "injected",
    ).count() == MAX_PENDING_PER_THREAD
