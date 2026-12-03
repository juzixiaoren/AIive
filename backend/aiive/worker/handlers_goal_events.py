"""Deliver committed domain events to matching durable watches."""
from __future__ import annotations

import logging

from aiive.db.base import SessionLocal
from aiive.task_runtime.goal_events import event_from_job_payload
from aiive.task_runtime.watchers import WatcherService
from aiive.worker.outbox_dto import ClaimedJob, HandlerOutcome, HandlerResult
from aiive.worker.outbox_payload_contract import is_redacted_payload
from aiive.worker.job_source_guard import guard_job_sources_visible
from aiive.worker.outbox_execution_auth import with_execution_authorization

logger = logging.getLogger(__name__)


@with_execution_authorization
def handle_goal_event_dispatch(claimed: ClaimedJob) -> HandlerResult:
    fresh_claimed, guard = guard_job_sources_visible(claimed, SessionLocal)
    if guard is not None:
        return guard
    assert fresh_claimed is not None
    claimed = fresh_claimed
    if is_redacted_payload(claimed.payload):
        return HandlerResult(HandlerOutcome.COMPLETED, "forget_content_redacted")
    event = event_from_job_payload(dict(claimed.payload or {}))
    if event is None:
        return HandlerResult(
            HandlerOutcome.NON_RETRYABLE,
            "goal_event_dispatch 载荷不完整或事件类型未知",
            terminal_reason="invalid_goal_event_payload",
        )

    db = SessionLocal()
    try:
        fired = WatcherService(db).deliver_event(event)
        db.commit()
    except Exception:
        # 未提交的写入由 finally 的 close() 回滚；显式 rollback 会连带回滚
        # 调用方（含测试夹具）尚未提交的事务，这里只负责记录并交给 Outbox 重试。
        logger.exception(
            "目标事件匹配异常: event=%s source=%s", event.event_type, event.source,
        )
        return HandlerResult(HandlerOutcome.RETRYABLE_ERROR, "goal_event_dispatch_failed")
    finally:
        db.close()

    return HandlerResult(HandlerOutcome.COMPLETED, f"goal_event_matched:{fired}")
