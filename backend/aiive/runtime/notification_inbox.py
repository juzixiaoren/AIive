"""Database queries shared by notification inbox consumers."""
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from aiive.db.models import Event

# 通知事件状态，仅用于通知读模型筛选。
PENDING_STATUSES = ["pending", "alerting"]
# 已执行状态：已确认、已取消
DONE_STATUSES = ["confirmed", "cancelled", "snoozed"]

NOTIFICATION_EVENT_TYPES = ["notification_created", "reminder_created"]


def _not_dismissed_criterion():
    """SQL 侧「未被 dismissed」条件。

    payload 为 JSON 列；SQLAlchemy 的 JSON 路径操作在两种方言下均可下推：
    - PostgreSQL: CAST(payload ->> 'dismissed' AS BOOLEAN)（缺失键 → SQL NULL）
    - SQLite:     JSON_EXTRACT(payload, '$."dismissed"')（缺失键 → SQL NULL）
    注意 IS NULL 判断必须作用在 as_boolean() 的 CAST 结果上：直接对 JSON
    索引表达式 .is_(None) 在部分方言会按「JSON null 字面量」比较而非 SQL NULL，
    导致缺失键的行被漏掉。此处「键缺失(IS NULL) 或 显式为 false」视为未删除，
    与旧内存过滤 `not payload.get("dismissed")` 语义一致（写入侧只会写布尔值）。
    """
    dismissed = Event.payload["dismissed"].as_boolean()
    return or_(
        dismissed.is_(None),
        dismissed == False,  # noqa: E712
    )


def _status_criterion(statuses: list[str]):
    """SQL 侧 payload.status ∈ statuses 条件（兼容 PostgreSQL 与 SQLite）。"""
    return Event.payload["status"].as_string().in_(statuses)


def _visible_notifications(db: Session, category: str = "all", event_type: str | None = None):
    query = db.query(Event).filter(
        Event.event_type.in_(NOTIFICATION_EVENT_TYPES), _not_dismissed_criterion(),
    )
    if event_type:
        query = query.filter(Event.event_type == event_type)
    if category == "pending":
        query = query.filter(_status_criterion(PENDING_STATUSES))
    elif category == "failed":
        query = query.filter(Event.event_type == "reminder_created", _status_criterion(["failed"]))
    elif category == "done":
        query = query.filter(_status_criterion(DONE_STATUSES))
    return query


def recent_notifications(db: Session, *, limit: int, category: str = "all", event_type: str | None = None):
    return _visible_notifications(db, category, event_type).order_by(
        Event.created_at.desc(), Event.id.desc(),
    ).limit(limit).all()


def count_pending_notifications(db: Session) -> int:
    return _visible_notifications(db, "pending").with_entities(func.count(Event.id)).scalar() or 0
