"""Task Action 的数据库资源锁与前台 GUI lease。"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, tuple_
from sqlalchemy.orm import Session

from aiive.db.models import AgentAction, AgentRun, TaskResourceLock


IN_FLIGHT = frozenset({"dispatched", "running"})


@dataclass(frozen=True)
class LockGrant:
    token: str
    resource_keys: tuple[str, ...]


class ResourceBusyError(RuntimeError):
    def __init__(self, resource_key: str):
        super().__init__(f"resource_busy:{resource_key}")
        self.resource_key: str = resource_key


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class ResourceLockService:
    def acquire(
        self,
        db: Session,
        *,
        task_id: str,
        action_id: str,
        resource_keys: list[str],
        lease_seconds: int = 180,
    ) -> LockGrant:
        now = datetime.now(timezone.utc)
        token = str(uuid.uuid4())
        keys = tuple(sorted(set(resource_keys)))
        # 固定顺序获取，避免两个 Action 以相反顺序锁多个路径而死锁。
        for key in keys:
            current = db.query(TaskResourceLock).filter(
                TaskResourceLock.resource_key == key,
            ).with_for_update().one_or_none()
            if current is not None and (current.task_id != task_id or current.action_id != action_id):
                status = db.query(AgentAction.status).filter_by(id=current.action_id).scalar()
                if _aware(current.lease_expires_at) > now or status in IN_FLIGHT or status == "unknown":
                    raise ResourceBusyError(key)
            if current is None:
                current = TaskResourceLock(
                    resource_key=key,
                    task_id=task_id,
                    action_id=action_id,
                    lease_token=token,
                    lease_expires_at=now + timedelta(seconds=lease_seconds),
                )
                db.add(current)
            else:
                current.task_id = task_id
                current.action_id = action_id
                current.lease_token = token
                current.lease_expires_at = now + timedelta(seconds=lease_seconds)
            db.flush()
        return LockGrant(token=token, resource_keys=keys)

    def release(self, db: Session, grant: LockGrant) -> int:
        if not grant.resource_keys:
            return 0
        return db.query(TaskResourceLock).filter(
            TaskResourceLock.resource_key.in_(grant.resource_keys),
            TaskResourceLock.lease_token == grant.token,
        ).delete(synchronize_session=False)

    def renew(self, db: Session, grant: LockGrant, *, lease_seconds: int = 180) -> int:
        if not grant.resource_keys:
            return 0
        return db.query(TaskResourceLock).filter(
            TaskResourceLock.resource_key.in_(grant.resource_keys),
            TaskResourceLock.lease_token == grant.token,
        ).update({
            TaskResourceLock.lease_expires_at: datetime.now(timezone.utc) + timedelta(seconds=lease_seconds),
        }, synchronize_session=False)

    def release_action(self, db: Session, *, task_id: str, action_id: str) -> int:
        """对账确认 Action 终态后提前释放其遗留租约。"""
        return db.query(TaskResourceLock).filter(
            TaskResourceLock.task_id == task_id,
            TaskResourceLock.action_id == action_id,
        ).delete(synchronize_session=False)

    def expire(self, db: Session) -> int:
        """释放租约已过期且可安全释放的锁；不能释放的保持占用并提醒对账。

        不能仅因锁租约超时就释放：原动作可能仍在执行（例如 Desktop 节点上的动作）。
        只有动作已结算，或确认本地未知动作的执行租约已经失效时才释放。
        正常返回未知结果的 Run 无过期租约记录，仍需人工对账。
        """
        from aiive.task_runtime.repository import TaskRepository

        now = datetime.now(timezone.utc)
        rows = (
            db.query(
                TaskResourceLock, AgentAction.status, AgentAction.target_node_id, AgentRun.lease_expires_at,
            )
            .join(AgentAction, AgentAction.id == TaskResourceLock.action_id)
            .outerjoin(AgentRun, AgentRun.id == func.coalesce(AgentAction.execution_run_id, AgentAction.run_id))
            .filter(TaskResourceLock.lease_expires_at <= now)
            .all()
        )
        releasable: list[tuple[str, str]] = []
        repo = TaskRepository(db)
        for lock, status, node_id, run_lease in rows:
            if status in IN_FLIGHT:
                continue
            if status == "unknown":
                execution_ended = run_lease is not None and _aware(run_lease) <= now
                resource_digest = hashlib.sha256(lock.resource_key.encode("utf-8")).hexdigest()[:32]
                repo.append_event(
                    lock.task_id, "resource_lock_awaiting_reconciliation",
                    {"action_id": lock.action_id, "resource_key": lock.resource_key},
                    visibility="conversation",
                    dedupe_key=f"resource_lock_awaiting_reconciliation:{lock.action_id}:{resource_digest}",
                )
                if not execution_ended or node_id is not None:
                    continue
            releasable.append((lock.resource_key, lock.lease_token))
        if not releasable:
            return 0
        return db.query(TaskResourceLock).filter(
            tuple_(TaskResourceLock.resource_key, TaskResourceLock.lease_token).in_(releasable),
            TaskResourceLock.lease_expires_at <= now,
        ).delete(synchronize_session=False)
