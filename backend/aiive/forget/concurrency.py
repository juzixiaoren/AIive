"""PostgreSQL 遗忘事务的两种互斥范围。

FORGET_LOCK_KEY 保护短事务。写入和可见性检查持有共享锁至事务结束，
遗忘先取排他锁再确定 cutoff，保证在途记忆写入不会遗漏。
EXECUTION_LOCK_KEY 保护跨事务的 Worker 执行，仅删除历史时需要排他。

历史删除必须先等在途执行结束，再锁短事务。若两者共用同一把锁，
排队的删除会挡住 Worker 在另一连接上提交进度，双方将永久等待。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

#: 全局 Forget 锁命名空间（"AIVE"），与 Memory Key 的 bigint 锁空间隔离。
FORGET_LOCK_NAMESPACE = 0x41495645
FORGET_LOCK_KEY = 1
EXECUTION_LOCK_KEY = 2

#: Session.info 中的隔离级别校验标记（同一 Session 只校验一次）。
_READ_COMMITTED_FLAG = "aiive_forget_read_committed_checked"


def _dialect_name(session: Session) -> str:
    """返回 Session 绑定的方言名；探测失败按非 PostgreSQL 处理。"""
    try:
        bind: Any = session.get_bind()
        return str(bind.dialect.name)
    except Exception:  # noqa: BLE001 - 探测失败只影响锁是否 no-op
        return ""


def ensure_read_committed(session: Session) -> None:
    """校验协议前提：PostgreSQL 事务必须处于 READ COMMITTED。

    非 PostgreSQL 后端直接返回（advisory lock 为 no-op，仅用于逻辑测试）。
    """
    if _dialect_name(session) != "postgresql":
        return
    info = session.info
    if info.get(_READ_COMMITTED_FLAG):
        return
    isolation = session.execute(text("SELECT current_setting('transaction_isolation')")).scalar()
    if str(isolation or "").strip().lower() != "read committed":
        raise RuntimeError(
            f"Forget/MemoryWrite 并发协议要求 READ COMMITTED，当前为 {isolation!r}，无法保证看到新提交的 Shield"
        )
    info[_READ_COMMITTED_FLAG] = True


def acquire_forget_shared_lock(session: Session) -> None:
    """写入路径：获取全局 Forget 共享事务锁。

    必须在任何「读取 Shield / 写记忆」之前调用，并由当前事务一直持有到
    COMMIT / ROLLBACK。多个写入的共享锁互不阻塞；Forget Phase A 的排他锁
    会与所有在途写入互斥。
    """
    if _dialect_name(session) != "postgresql":
        return
    ensure_read_committed(session)
    session.execute(
        text("SELECT pg_advisory_xact_lock_shared(:ns, :key)"),
        {"ns": FORGET_LOCK_NAMESPACE, "key": FORGET_LOCK_KEY},
    )


def acquire_forget_exclusive_lock(session: Session, *, affects_history: bool = False) -> None:
    """Lock execution first when deleting history, then serialize with database writes."""
    if _dialect_name(session) != "postgresql":
        return
    ensure_read_committed(session)
    keys = (EXECUTION_LOCK_KEY, FORGET_LOCK_KEY) if affects_history else (FORGET_LOCK_KEY,)
    for key in keys:
        session.execute(
            text("SELECT pg_advisory_xact_lock(:ns, :key)"),
            {"ns": FORGET_LOCK_NAMESPACE, "key": key},
        )


def forget_revision(session: Session) -> int:
    """History visibility revision shared by chat, workers and history readers.

    Editing long-term memory affects future recall only. Its tool receipt and
    the current conversation must remain usable, including between model calls.
    """
    from sqlalchemy import func
    from aiive.db.forget_models import ForgetOperation
    ensure_read_committed(session)
    return int(session.query(func.count(ForgetOperation.id)).filter(
        ForgetOperation.mode.in_(("history_only", "everywhere")),
    ).scalar() or 0)
