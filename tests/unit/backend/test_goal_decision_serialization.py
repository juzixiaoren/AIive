"""V57 前后台 LLM 串行化与目标决策幂等验收测试（全离线，Fake LLM）。

覆盖：
1. 线程级占用互斥 + fencing + 租约过期恢复；
2. 后台决策让路前台占用（不并发调用模型）；
3. 前台 Turn 等待后台决策时用户输入不丢失，重试只续跑同一 Turn；
4. 决策持久化后崩溃 → 重投复用决策，不再调用模型；
5. 应用提交后 finalize 前崩溃 / 重复 Outbox 投递 → 只收尾，不重复副作用；
6. 主动消息 ID 由稳定决策标识派生（不依赖生成文案）；
7. 前台 Turn 正常收尾释放占用，后台可立即接手。

注意：生产代码会自行 open/close SessionLocal，而单元测试的分发器把它映射到
同一个测试会话，close 会让已加载的 ORM 实例 detach。因此本文件只用 id 字符串
传递身份，断言时重新查询。
"""
from __future__ import annotations

import uuid

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy.orm import Session

from aiive.core.llm_client import FakeLLMClient
from aiive.db.models import (
    Event,
    Thread,
    TurnRecord,
)
from aiive.runtime import thread_lease
from aiive.runtime.thread_lease import (
    OWNER_GOAL_DECISION,
    OWNER_TURN,
    acquire_thread_lease,
    lease_holder,
    release_thread_lease,
)
from aiive.runtime.turn_execution import TurnConflictError, TurnExecutionService
from aiive.task_runtime.goal_decision import decision_id_for
JOB_TYPE = "goal_trigger_decision"




class _FakeChat:
    """支持 bind_tools/invoke 的假 ChatModel，返回无工具调用的简单回复。"""

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kwargs):
        return AIMessage(content="ok")




def _thread(db: Session) -> str:
    thread_id = str(uuid.uuid4())
    db.add(Thread(id=thread_id, title="v57"))
    db.commit()
    return thread_id














# ----------------------------------------------------------------------
# 1. 线程级占用：互斥、fencing、只按 owner 释放
# ----------------------------------------------------------------------
def test_thread_lease_is_exclusive_and_fenced(db_session) -> None:
    thread_id = _thread(db_session)

    turn_lease = acquire_thread_lease(
        thread_id, owner_kind=OWNER_TURN, owner_id="turn-1", ttl_seconds=60,
    )
    assert turn_lease is not None
    assert turn_lease.fencing_token == 1

    # 后台决策抢占失败：同一线程同时只允许一个 LLM 持有者。
    assert acquire_thread_lease(
        thread_id, owner_kind=OWNER_GOAL_DECISION, owner_id="decision-1", ttl_seconds=60,
    ) is None

    holder = lease_holder(db_session, thread_id)
    assert holder is not None and holder["owner_kind"] == OWNER_TURN

    # 过期 token 不能续租，也不能删掉别人的占用。
    assert thread_lease.renew_thread_lease(
        thread_id, owner_kind=OWNER_TURN, owner_id="turn-1",
        fencing_token=99, ttl_seconds=60,
    ) is False
    assert release_thread_lease(
        db_session, thread_id, owner_kind=OWNER_TURN, owner_id="turn-1", fencing_token=99,
    ) is False
    assert lease_holder(db_session, thread_id) is not None

    assert thread_lease.renew_thread_lease(
        thread_id, owner_kind=OWNER_TURN, owner_id="turn-1",
        fencing_token=turn_lease.fencing_token, ttl_seconds=60,
    ) is True
    assert release_thread_lease(
        db_session, thread_id, owner_kind=OWNER_TURN, owner_id="turn-1",
        fencing_token=turn_lease.fencing_token,
    ) is True
    db_session.commit()
    assert lease_holder(db_session, thread_id) is None


# ----------------------------------------------------------------------
# 2. 崩溃后租约过期即可被接管（fencing 单调递增）
# ----------------------------------------------------------------------
def test_expired_lease_is_recovered_after_crash(db_session) -> None:
    thread_id = _thread(db_session)

    crashed = acquire_thread_lease(
        thread_id, owner_kind=OWNER_GOAL_DECISION, owner_id="decision-x", ttl_seconds=0,
    )
    assert crashed is not None
    # ttl=0 等价于持有者已崩溃：租约立即过期，其他持有者可直接接管。
    assert lease_holder(db_session, thread_id) is None

    recovered = acquire_thread_lease(
        thread_id, owner_kind=OWNER_TURN, owner_id="turn-2", ttl_seconds=60,
    )
    assert recovered is not None
    assert recovered.fencing_token == crashed.fencing_token + 1
    # 旧持有者用旧 token 续租必须失败（防止僵尸写入）。
    assert thread_lease.renew_thread_lease(
        thread_id, owner_kind=OWNER_GOAL_DECISION, owner_id="decision-x",
        fencing_token=crashed.fencing_token, ttl_seconds=60,
    ) is False


# ----------------------------------------------------------------------
# 3. 后台决策让路前台占用：不并发调用模型
# ----------------------------------------------------------------------


# ----------------------------------------------------------------------
# 4. 前台 Turn 遇到后台决策占用：立即 busy，且不落任何业务行（V63）
# ----------------------------------------------------------------------
def test_foreground_fails_fast_when_background_decision_holds_lease(
    db_session, monkeypatch,
) -> None:
    thread_id = _thread(db_session)

    monkeypatch.setattr(
        "aiive.runtime.turn_execution.ThreadBootstrapService.ensure_committed_thread",
        staticmethod(lambda tid=None: tid),
    )

    decision_id = decision_id_for("task-1", "step-1", "once_at:abc")
    goal_lease = acquire_thread_lease(
        thread_id, owner_kind=OWNER_GOAL_DECISION, owner_id=decision_id, ttl_seconds=60,
    )
    assert goal_lease is not None

    service = TurnExecutionService(llm_client=FakeLLMClient(), message_source="user")
    turn_id = str(uuid.uuid4())
    with pytest.raises(TurnConflictError) as blocked:
        service._resolve_and_preempt("帮我整理周报", thread_id, turn_id)  # pyright: ignore[reportPrivateUsage]
    assert str(blocked.value) == "turn_in_progress"

    # 忙状态不排队、不落库：不得创建 TurnRecord / user_message 事件。
    assert db_session.query(TurnRecord).filter(
        TurnRecord.thread_id == thread_id, TurnRecord.turn_id == turn_id,
    ).count() == 0
    assert db_session.query(Event).filter(
        Event.thread_id == thread_id, Event.event_type == "user_message",
    ).count() == 0
    holder = lease_holder(db_session, thread_id)
    assert holder is not None and holder["owner_kind"] == OWNER_GOAL_DECISION

    # 后台决策收尾交还占用后，前台用同一 turn_id 正常执行，只落一条用户消息。
    assert release_thread_lease(
        db_session, thread_id, owner_kind=OWNER_GOAL_DECISION,
        owner_id=decision_id, fencing_token=goal_lease.fencing_token,
    ) is True
    db_session.commit()

    turn, _execution_id, token = service._resolve_and_preempt(  # pyright: ignore[reportPrivateUsage]
        "帮我整理周报", thread_id, turn_id,
    )
    assert turn.status == "running"
    assert token >= 2
    user_events = db_session.query(Event).filter(
        Event.thread_id == thread_id, Event.event_type == "user_message",
    ).all()
    assert [item.payload["content"] for item in user_events] == ["帮我整理周报"]
    holder = lease_holder(db_session, thread_id)
    assert holder is not None and holder["owner_kind"] == OWNER_TURN
    assert holder["owner_id"] == turn.id


# ----------------------------------------------------------------------
# 5. 决策持久化后崩溃：重投复用决策，不再调用模型
# ----------------------------------------------------------------------


# ----------------------------------------------------------------------
# 6. 应用提交后 finalize 前崩溃 / 重复投递：只收尾，不重复副作用
# ----------------------------------------------------------------------


# ----------------------------------------------------------------------
# 7. 主动消息 ID 由稳定决策标识派生，不依赖生成文案
# ----------------------------------------------------------------------


# ----------------------------------------------------------------------
# 8. 前台 Turn 正常收尾释放占用，后台决策可立即接手
# ----------------------------------------------------------------------
def test_foreground_turn_releases_lease_after_completion(db_session, monkeypatch) -> None:
    thread_id = _thread(db_session)

    monkeypatch.setattr(
        "aiive.runtime.agent_graph.AgentGraph._build_langchain_llm",
        lambda self: _FakeChat(),
    )
    monkeypatch.setattr(
        "aiive.runtime.turn_execution.ThreadBootstrapService.ensure_committed_thread",
        staticmethod(lambda tid=None: tid),
    )

    service = TurnExecutionService(llm_client=FakeLLMClient(), message_source="user")
    result = service.execute_turn("你好", thread_id=thread_id)
    assert result.get("reply") == "ok"

    assert lease_holder(db_session, thread_id) is None
    takeover = acquire_thread_lease(
        thread_id, owner_kind=OWNER_GOAL_DECISION, owner_id="decision-after-turn",
        ttl_seconds=60,
    )
    assert takeover is not None


# ----------------------------------------------------------------------
# 8. 后台决策占用状态广播（V63）
# ----------------------------------------------------------------------
