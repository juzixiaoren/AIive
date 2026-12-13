"""Persistence and goal events for externally supplied repair records."""
from __future__ import annotations

import logging
from typing import Any
from uuid import uuid4

from sqlalchemy.orm import Session

from aiive.db.models import PatchOperation, SelfDevRequest

logger = logging.getLogger(__name__)


def persist_repair_run(db: Session, record: dict[str, Any]) -> SelfDevRequest:
    """把修复运行记录落库（复用 SelfDevRequest / PatchOperation）。

    ``plan["repair"]`` 保存完整执行链；``PatchOperation`` 只保存最终补丁的操作摘要，
    不保存文件内容（内容已在候选槽位中，避免数据库膨胀）。
    """
    request = SelfDevRequest(
        trace_id=str(record.get("trace_id") or uuid4()),
        goal=str(record.get("goal") or ""),
        status=str(record.get("status") or "unknown"),
        plan={"repair": record},
    )
    db.add(request)
    db.flush()

    operations = record.get("final_operations")
    if isinstance(operations, list):
        for operation in operations:
            if not isinstance(operation, dict):
                continue
            db.add(PatchOperation(
                request_id=request.id,
                operation=str(operation.get("operation") or "add_file"),
                target_file=str(operation.get("target_file") or ""),
                reason=str(operation.get("reason") or ""),
                risk_notes=str(operation.get("risk_notes") or ""),
                requires_schema_change=bool(
                    operation.get("requires_schema_change")
                ),
                safe_delete_scope=operation.get("safe_delete_scope"),
                not_allowed_yet=bool(operation.get("not_allowed_yet")),
            ))

    record["request_id"] = request.id
    _publish_repair_event(db, record, request)
    db.commit()
    return request


def _publish_repair_event(db: Session, record: dict[str, Any], request: SelfDevRequest) -> None:
    """把修复结果作为真实运行事件投递给长期目标（失败不影响落库）。"""
    try:
        from aiive.task_runtime.goal_events import (
            SELFDEV_REPAIR_COMPLETED,
            SELFDEV_REPAIR_FAILED,
            publish_goal_event,
        )

        event_type = SELFDEV_REPAIR_COMPLETED if record.get("ok") else SELFDEV_REPAIR_FAILED
        publish_goal_event(
            db,
            event_type=event_type,
            event_id=str(record.get("run_id") or request.id),
            source="selfdev",
            payload={
                "run_id": record.get("run_id"),
                "request_id": request.id,
                "status": record.get("status"),
                "goal": str(record.get("goal") or "")[:200],
                "failure_reason": record.get("failure_reason"),
            },
        )
    except Exception:  # noqa: BLE001 - 事件投递失败不阻断修复记录落库
        logger.warning("自进化修复事件投递失败: request_id=%s", request.id, exc_info=True)
