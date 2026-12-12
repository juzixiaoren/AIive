"""Phase 1: ToolResultNormalizer 单元测试。

覆盖：
- 内联（小结果，不引用化、不落库）
- 有界引用化（大结果 → Artifact 持久化，content 替换为引用）
- 唯一约束 (turn_record_id, tool_call_id) 冲突时复用既有 ref（幂等）
- 持久化失败时仅返回有界错误预览，绝不传完整大结果
"""
import json
import uuid

import pytest

from aiive.db.models import Artifact
from aiive.runtime.token_models import TokenCount
from aiive.runtime.tool_normalizer import ToolResultNormalizer


class _FakeTokenCounter:
    """可控制估算 token 数的假计数器。"""

    def __init__(self, tokens: int):
        self.tokens = tokens

    def count_messages(self, model, messages, tools=None):
        return TokenCount(
            estimated_tokens=self.tokens,
            safety_margin_tokens=0,
            source="fake",
            confidence="high",
            model=model,
        )


def _normalizer(db_session, tokens: int = 5000) -> ToolResultNormalizer:
    return ToolResultNormalizer(_FakeTokenCounter(tokens), "fake-model")


def test_inline_small_result_not_referenced(db_session):
    """小结果：is_reference=False，内容原样返回，不创建 Artifact。"""
    norm = _normalizer(db_session, tokens=10)
    view = norm.normalize("短结果", "t1", "trace-1", turn_record_id="tr1", tool_call_id="c1")
    assert view.is_reference is False
    assert view.inline == "短结果"
    assert view.to_tool_message_content() == "短结果"
    assert db_session.query(Artifact).count() == 0


def test_large_result_creates_artifact(db_session):
    """大结果：引用化并持久化 Artifact，ToolMessage 可见引用且含稳定 ref。"""
    norm = _normalizer(db_session, tokens=5000)
    big = "X" * 100000
    view = norm.normalize(big, "t1", "trace-1", turn_record_id="tr1", tool_call_id="c1")
    assert view.is_reference is True
    content = view.to_tool_message_content()
    assert "artifact_ref" in content

    arts = db_session.query(Artifact).filter(Artifact.thread_id == "t1").all()
    assert len(arts) == 1
    assert arts[0].tool_call_id == "c1"
    assert arts[0].turn_record_id == "tr1"
    assert arts[0].ref in content
    assert arts[0].content == big  # 原始大结果已落库


def test_idempotent_reuse_on_duplicate(db_session, monkeypatch):
    """唯一约束冲突时复用既有 Artifact.ref，不重复创建。

    生产里每次 normalize 都开独立新会话；此处用同一引擎上的独立会话模拟，
    避免 conftest 共享单会话在 commit/rollback 交错后查询不到已提交行。
    """
    import aiive.runtime.tool_normalizer as tn
    from sqlalchemy.orm import Session as _SA_Session

    engine = db_session.get_bind().engine

    def _fresh_session():
        return _SA_Session(bind=engine)

    monkeypatch.setattr(tn, "SessionLocal", _fresh_session)
    norm = _normalizer(db_session, tokens=5000)
    v1 = norm.normalize("内容A", "t1", "trace", turn_record_id="tr1", tool_call_id="dup")
    v2 = norm.normalize("内容B-不同", "t1", "trace", turn_record_id="tr1", tool_call_id="dup")
    assert v1.reference["artifact_ref"] == v2.reference["artifact_ref"]
    assert v1.reference["content_hash"] == v2.reference["content_hash"]
    # 仍只持久化一条 Artifact
    assert db_session.query(Artifact).filter(Artifact.thread_id == "t1").count() == 1


def test_main_agent_can_recover_middle_of_visible_tool_output(db_session):
    from aiive.context.run_context import RunContext
    from aiive.db.models import Event, Thread, TurnRecord
    from aiive.forget.phase_a_shield import execute_phase_a_shield
    from aiive.runtime.turn_tool_surface import build_turn_tool_registry
    from aiive.tools.langchain_adapter import build_langchain_tools

    thread_id, other_id, turn_id, event_id = (str(uuid.uuid4()) for _ in range(4))
    db_session.add_all([Thread(id=thread_id), Thread(id=other_id)])
    db_session.flush()
    db_session.add(Event(id=event_id, thread_id=thread_id, turn_id=turn_id,
                         event_type="user_message", trace_id="trace", payload={"content": "check"}))
    turn = TurnRecord(thread_id=thread_id, turn_id=turn_id, request_event_id=event_id)
    db_session.add(turn)
    db_session.commit()
    context = RunContext(thread_id=thread_id, turn_record_id=turn.id, trace_id="trace")
    original = "开头" * 1000 + "middle-id" + "结尾" * 1000
    norm = _normalizer(db_session)
    view = norm.normalize(original, thread_id, "trace", turn_record_id=turn.id, tool_call_id="c1")
    assert "middle-id" not in view.reference["summary"] and "read_tool_result" in view.reference["instruction"]
    args = {"artifact_ref": view.reference["artifact_ref"]}
    registry = build_turn_tool_registry()
    tool = build_langchain_tools(registry, context, ["read_tool_result"])[0]
    error = json.loads(tool.invoke({"artifact_id": args["artifact_ref"]}))
    assert error["retryable"] and error["instruction"] and error["issues"]
    pieces = []
    offset = 0
    while offset is not None:
        page = json.loads(tool.invoke({**args, "offset": offset}))
        pieces.append(page["content"])
        offset = page["next_offset"]
        assert len(pieces) <= 3
    assert "".join(pieces) == original
    foreign = build_langchain_tools(
        registry, RunContext(thread_id=other_id, trace_id="other"), ["read_tool_result"],
    )[0]
    assert json.loads(foreign.invoke(args))["ok"] is False
    execute_phase_a_shield(db_session, mode="history_only", event_ids=[event_id], requested_by=str(uuid.uuid4()))
    db_session.commit()
    assert json.loads(tool.invoke(args))["ok"] is False


def test_persistence_failure_bounded_preview(db_session, monkeypatch):
    """Artifact 持久化失败时，仅返回有界错误预览，绝不传完整大结果。"""
    import aiive.runtime.tool_normalizer as tn

    class _BoomSession:
        def add(self, obj):
            pass

        def commit(self):
            raise RuntimeError("boom")

        def query(self, *args, **kwargs):
            raise RuntimeError("boom")

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(tn, "SessionLocal", lambda: _BoomSession())
    norm = _normalizer(db_session, tokens=5000)
    view = norm.normalize("big", "t1", "trace", turn_record_id="tr1", tool_call_id="c1")
    assert view.is_reference is True
    assert view.reference.get("error") == "persistence_failure"
    assert "artifact_ref" in view.reference
