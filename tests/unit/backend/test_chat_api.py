"""测试聊天 API 和 AgentGraph 的请求-响应流程。"""
import uuid

import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch, MagicMock

from langchain_core.messages import AIMessage

from aiive.db.base import get_db
from aiive.db.models import Thread
from aiive.main import create_app
from aiive.runtime.agent_graph import AgentGraph


class FailingLLM:
    """模拟 LangChain 调用阶段发生模型超时。"""

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kwargs):
        raise TimeoutError("upstream secret timeout")


class DeterministicLLM:
    """返回预设 AIMessage 的 Mock ChatOpenAI。"""

    def __init__(self, content: str = "Hello, user!", **kwargs):
        self._content = content
        self._call_count = 0

    def bind_tools(self, tools):
        """bind_tools 返回 self 以保证链式调用正常工作。"""
        return self

    def invoke(self, messages, **kwargs):
        self._call_count += 1
        return AIMessage(content=self._content)


def _mock_ensure_committed_thread(db_session, thread_id=None):
    """Mock ThreadBootstrapService.ensure_committed_thread，使用测试 session。"""
    if thread_id:
        existing = db_session.get(Thread, thread_id)
        if existing:
            return thread_id
        thread = Thread(id=thread_id)
        db_session.add(thread)
        db_session.flush()
        return thread_id
    new_id = str(uuid.uuid4())
    thread = Thread(id=new_id)
    db_session.add(thread)
    db_session.flush()
    return new_id


class TestAgentGraph:
    """通过真实 TurnExecutionService（含 ContextAssembler + _execute_graph）验证请求-响应。"""

    @staticmethod
    def _run(message, thread_id=None):
        from tests.support import FakeLLMClient
        from aiive.runtime.turn_execution import TurnExecutionService

        return TurnExecutionService(llm_client=FakeLLMClient()).execute_turn(
            message, thread_id=thread_id,
        )

    def test_returns_reply_and_thread_id(self, db_session, monkeypatch):
        """execute_turn 应返回 reply、thread_id 和 trace_id。"""
        mock_llm = DeterministicLLM(content="Hello, user!")

        monkeypatch.setattr(
            "aiive.runtime.agent_graph.AgentGraph._build_langchain_llm",
            lambda self: mock_llm,
        )
        monkeypatch.setattr(
            "aiive.runtime.thread_bootstrap.ThreadBootstrapService.ensure_committed_thread",
            staticmethod(lambda tid=None: _mock_ensure_committed_thread(db_session, tid)),
        )

        result = self._run(message="Hi")
        assert result["reply"] == "Hello, user!"
        assert result["thread_id"]
        assert result["trace_id"]

    def test_accepts_custom_thread_id(self, db_session, monkeypatch):
        """应接受并使用自定义 thread_id。"""
        thread = Thread(id="thread-42")
        db_session.add(thread)
        db_session.flush()

        mock_llm = DeterministicLLM(content="OK")
        monkeypatch.setattr(
            "aiive.runtime.agent_graph.AgentGraph._build_langchain_llm",
            lambda self: mock_llm,
        )
        monkeypatch.setattr(
            "aiive.runtime.thread_bootstrap.ThreadBootstrapService.ensure_committed_thread",
            staticmethod(lambda tid=None: _mock_ensure_committed_thread(db_session, tid)),
        )

        result = self._run(message="Hi", thread_id="thread-42")
        assert result["thread_id"] == "thread-42"

    def test_reuses_current_thread_when_not_provided(self, db_session, monkeypatch):
        """V63 单会话契约：未提供 thread_id 时复用服务器唯一当前 Thread。"""
        mock_llm = DeterministicLLM(content="OK")
        monkeypatch.setattr(
            "aiive.runtime.agent_graph.AgentGraph._build_langchain_llm",
            lambda self: mock_llm,
        )
        monkeypatch.setattr(
            "aiive.runtime.thread_bootstrap.ThreadBootstrapService.ensure_committed_thread",
            staticmethod(lambda tid=None: _mock_ensure_committed_thread(db_session, tid)),
        )

        r1 = self._run(message="A")
        r2 = self._run(message="B")
        assert r1["thread_id"] == r2["thread_id"]
        assert r1["thread_id"]
        assert db_session.query(Thread).filter(Thread.id == r1["thread_id"]).count() == 1

    def test_continues_existing_thread(self, db_session, monkeypatch):
        """提供 thread_id 时应继续同一线程。"""
        mock_llm = DeterministicLLM(content="Reply")
        monkeypatch.setattr(
            "aiive.runtime.agent_graph.AgentGraph._build_langchain_llm",
            lambda self: mock_llm,
        )
        monkeypatch.setattr(
            "aiive.runtime.thread_bootstrap.ThreadBootstrapService.ensure_committed_thread",
            staticmethod(lambda tid=None: _mock_ensure_committed_thread(db_session, tid)),
        )

        r1 = self._run(message="First")
        r2 = self._run(message="Second", thread_id=r1["thread_id"])
        assert r2["thread_id"] == r1["thread_id"]
        assert r2["reply"] == "Reply"


class TestChatAPI:
    """测试 /api/chat 端点的请求处理和校验。"""

    @pytest.fixture
    def client(self, db_session, monkeypatch):
        """创建测试用的 HTTP 客户端，注入 mock LLM 和 DB。"""
        from sqlalchemy.orm import sessionmaker as _sm
        from aiive.db import base

        mock_llm = DeterministicLLM(content="API reply")
        monkeypatch.setattr(
            "aiive.runtime.agent_graph.AgentGraph._build_langchain_llm",
            lambda self: mock_llm,
        )
        monkeypatch.setattr(
            "aiive.runtime.thread_bootstrap.ThreadBootstrapService.ensure_committed_thread",
            staticmethod(lambda tid=None: _mock_ensure_committed_thread(db_session, tid)),
        )
        # invoke_chat 内用 from aiive.db.base import SessionLocal 创建独立会话；
        # 替换为 SQLite 工厂，避免连 PostgreSQL。
        test_factory = _sm(bind=db_session.get_bind())
        monkeypatch.setattr(base, "SessionLocal", test_factory)

        app = create_app()
        app.dependency_overrides[get_db] = lambda: db_session
        return TestClient(app)

    def test_post_chat_returns_reply(self, client):
        """POST /api/chat 应返回 reply、thread_id 和 trace_id。"""
        response = client.post("/api/chat", json={"message": "Hello"})
        assert response.status_code == 200
        data = response.json()
        assert data["reply"] == "API reply"
        assert data["thread_id"]
        assert data["trace_id"]
        assert data["action_cards"] == []
        assert data["pending_operations"] == []

    @pytest.mark.parametrize("code", [
        "turn_in_progress", "stale_thread_id", "turn_cancelled",
        "turn_interrupted", "idempotency_key_mismatch", "other_conflict",
    ])
    def test_post_chat_turn_conflict_contract(self, client, monkeypatch, code):
        """同步 HTTP detail 与流式 SSE error 的冲突契约一致。"""
        import json

        from aiive.runtime.turn_execution import TurnConflictError

        def fail_execute(self, **_kwargs):
            raise TurnConflictError(code)

        async def fail_stream(self, **_kwargs):
            raise TurnConflictError(code)
            yield  # async generator，异常由流式路由转换

        monkeypatch.setattr(
            "aiive.api.routes_chat.TurnExecutionService.execute_turn", fail_execute,
        )
        monkeypatch.setattr(
            "aiive.api.routes_chat.TurnExecutionService.execute_turn_stream", fail_stream,
        )
        status = 202 if code == "turn_in_progress" else 409
        response = client.post("/api/chat", json={"message": "Hello"})
        assert response.status_code == status
        detail = response.json()["detail"]
        assert detail == {
            "code": code, "message": code, "status": status,
            "retryable": code == "turn_in_progress",
            "trace_id": None, "retry_after_seconds": None,
        }

        stream = client.post("/api/chat/stream", json={"message": "Hello"})
        assert stream.status_code == 200
        event = json.loads(next(
            line.removeprefix("data: ") for line in stream.text.splitlines()
            if line.startswith("data: ")
        ))
        for field in ("code", "status", "retryable"):
            assert event[field] == detail[field]

    def test_post_chat_accepts_custom_thread_id(self, client, db_session):
        """POST /api/chat 接受等于服务器当前 Thread 的显式 thread_id（V63）。"""
        from aiive.db.models import ConversationState, Thread

        db_session.add(Thread(id="my-thread"))
        db_session.flush()
        db_session.add(ConversationState(id="default", current_thread_id="my-thread"))
        db_session.commit()

        response = client.post(
            "/api/chat",
            json={"message": "Hello", "thread_id": "my-thread"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["thread_id"] == "my-thread"

    def test_post_chat_stream_emits_started_before_done(self, client, monkeypatch):
        """流式接口应先发送已提交 Turn 的恢复锚点。"""
        async def fake_execute_turn_stream(self, **_kwargs):
            yield {
                "type": "started",
                "thread_id": "stream-thread",
                "turn_id": "stream-turn",
                "trace_id": "stream-trace",
            }
            yield {
                "type": "done",
                "reply": "流式回复",
                "event_id": "stream-event",
                "thread_id": "stream-thread",
                "trace_id": "stream-trace",
                "action_cards": [],
                "pending_operations": [],
                "tool_calls": [],
                "tool_results": [],
                "parse_errors": [],
            }

        monkeypatch.setattr(
            "aiive.api.routes_chat.TurnExecutionService.execute_turn_stream",
            fake_execute_turn_stream,
        )

        with client.stream("POST", "/api/chat/stream", json={"message": "Hello"}) as response:
            body = "".join(response.iter_text())

        assert response.status_code == 200
        assert body.index("event: started") < body.index("event: done")
        assert '"thread_id": "stream-thread"' in body
        assert '"trace_id": "stream-trace"' in body

    def test_post_chat_context_budget_error_is_structured(self, client, monkeypatch):
        """同步预算超限应返回 413 和统一诊断字段。"""
        monkeypatch.setattr(
            "aiive.api.routes_chat.TurnExecutionService.execute_turn",
            lambda self, **_kwargs: {
                "reply": "",
                "error": "context_budget_exceeded",
                "message": "上下文超过模型安全预算",
                "retryable": False,
                "safe_tokens": 120,
                "context_window": 100,
                "hard_input_limit": 90,
                "partition_reports": [{"name": "recent_messages"}],
                "_status": 413,
            },
        )

        response = client.post("/api/chat", json={"message": "Hello"})

        assert response.status_code == 413
        detail = response.json()["detail"]
        assert detail["code"] == "context_budget_exceeded"
        assert detail["status"] == 413
        assert detail["hard_input_limit"] == 90
        assert detail["partition_reports"] == [{"name": "recent_messages"}]

    @pytest.mark.parametrize("invalid_status", [None, True, [], "not-a-status", 399, 600])
    def test_post_chat_invalid_runtime_status_falls_back_to_500(
        self, client, monkeypatch, invalid_status,
    ):
        """运行时返回的不可信状态值不能让错误处理自身崩溃或产生非法 HTTP 状态。"""
        monkeypatch.setattr(
            "aiive.api.routes_chat.TurnExecutionService.execute_turn",
            lambda self, **_kwargs: {
                "reply": "",
                "error": "runtime_failure",
                "message": "runtime failure",
                "_status": invalid_status,
            },
        )

        response = client.post("/api/chat", json={"message": "Hello"})

        assert response.status_code == 500
        assert response.json()["detail"]["status"] == 500

    def test_post_chat_stream_context_budget_error_is_structured(self, client, monkeypatch):
        """SSE 预算超限保持 HTTP 200，但事件业务状态必须为 413。"""
        async def fake_execute_turn_stream(self, **_kwargs):
            yield {
                "type": "error",
                "error": "context_budget_exceeded",
                "message": "上下文超过模型安全预算",
                "retryable": False,
                "trace_id": "budget-trace",
                "_status": 413,
                "safe_tokens": 120,
                "context_window": 100,
                "hard_input_limit": 90,
                "partition_reports": [{"name": "recent_messages"}],
            }

        monkeypatch.setattr(
            "aiive.api.routes_chat.TurnExecutionService.execute_turn_stream",
            fake_execute_turn_stream,
        )

        with client.stream("POST", "/api/chat/stream", json={"message": "Hello"}) as response:
            body = "".join(response.iter_text())

        assert response.status_code == 200
        assert "event: error" in body
        assert '"status": 413' in body
        assert '"hard_input_limit": 90' in body
        assert '"trace_id": "budget-trace"' in body

    def test_post_chat_empty_message_rejected(self, client):
        """空消息应被拒绝（422）。"""
        response = client.post("/api/chat", json={"message": ""})
        assert response.status_code == 422

    def test_post_chat_missing_message_rejected(self, client):
        """缺少 message 字段应被拒绝（422）。"""
        response = client.post("/api/chat", json={})
        assert response.status_code == 422

    def test_post_chat_returns_structured_llm_timeout(self, client, monkeypatch, caplog):
        """LangChain 超时应返回可重试且带 trace_id 的结构化错误。"""
        monkeypatch.setattr(
            "aiive.runtime.agent_graph.AgentGraph._build_langchain_llm",
            lambda self: FailingLLM(),
        )

        response = client.post("/api/chat", json={"message": "Hello"})

        assert response.status_code == 504
        detail = response.json()["detail"]
        assert detail["code"] == "llm_timeout"
        assert detail["retryable"] is True
        assert detail["trace_id"]
        assert "secret" not in detail["message"]
        assert detail["trace_id"][:8] in detail["message"]
        assert "chat_failure" in caplog.text and "stream=False stage=model" in caplog.text
        assert "TimeoutError" in caplog.text and "upstream secret" not in caplog.text

    def test_stream_reports_graph_failure_without_private_context(self, client, monkeypatch, caplog):
        import json

        def broken(*args, **kwargs):
            raise ValueError("private context sentinel")

        monkeypatch.setattr("aiive.runtime.agent_graph._tool_calls_paired", broken)
        response = client.post("/api/chat/stream", json={"message": "Hello"})
        lines = response.text.splitlines()
        payload = json.loads(lines[lines.index("event: error") + 1].removeprefix("data: "))
        assert payload["code"] == "agent_execution_failed"
        assert payload["status"] == 500 and not payload["retryable"]
        assert payload["trace_id"][:8] in payload["message"]
        assert "stream=True stage=graph" in caplog.text
        assert "ValueError" in caplog.text and "broken:" in caplog.text
        assert "private context sentinel" not in caplog.text + response.text
