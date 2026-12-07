"""测试基础设施：SQLite 测试会话分发器（供 conftest 与测试模块共用）。

背景：生产模块大多以 ``from aiive.db.base import SessionLocal`` 做模块级绑定，
monkeypatch 无法撤销这种 from-import 绑定。因此在 conftest 加载时（先于任何
aiive 业务模块 import）安装一个稳定的分发函数：运行期查当前测试会话，无测试
会话时回退真实 SessionLocal。
- 另提供 FakeLLMClient 测试替身，供需要固定 LLM 响应的用例复用。

分层使用约定：
- 单元/流程测试：经 autouse fixture 把按用例隔离的 SQLite 会话注册进来
  （见 tests/unit/conftest.py）。该注册是零成本的（不建库、不建表），
  纯逻辑测试不会因 autouse 而付出数据库初始化开销；
  真正需要数据库的用例显式请求 ``db_session`` 才会建库。
- 本地集成测试：不注册，天然使用进程级共享库（Handler 内部新开会话也能读到
  同一物理库，这是集成 fixture 的设计前提）。
"""
from __future__ import annotations

import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import aiive.db.base as _db_base
from aiive.core.llm_client import LLMClient, LLMResponse
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from aiive.worker.outbox_dto import ClaimedJob

_real_session_local = _db_base.SessionLocal
_current_test_session: Session | None = None


def _dispatching_session_local() -> Session:
    if _current_test_session is not None:
        return _current_test_session
    return _real_session_local()


def install_session_dispatcher() -> None:
    """将 SessionLocal 指向分发函数，并修正已导入 aiive 模块的旧绑定。"""
    _db_base.SessionLocal = _dispatching_session_local
    for mod_name, mod in list(sys.modules.items()):
        if mod_name.startswith("aiive.") and mod is not None:
            if getattr(mod, "SessionLocal", None) is _real_session_local:
                mod.SessionLocal = _dispatching_session_local


def current_test_session() -> Session | None:
    """返回当前用例注册的测试会话（未注册时为 None）。"""
    return _current_test_session


def set_current_test_session(session: Session | None) -> None:
    """注册/注销当前测试会话（仅单元与流程测试使用）。"""
    global _current_test_session
    _current_test_session = session


def isolate_object_store(monkeypatch, root: Path) -> Path:
    """Redirect object paths and their deletion registry for the same test."""
    from aiive.storage import object_store
    from aiive.tools import safe_delete

    monkeypatch.setattr(object_store, "ROOT", root)
    monkeypatch.setattr(safe_delete, "_default_registry", safe_delete._build_default_registry())
    return root


# 控制调用的简写：finish -> task_finish 等。
WORKER_CONTROL_SHORTCUTS = frozenset({
    "finish", "ask_user", "watch", "search_capabilities", "describe_capability", "search_skills",
    "load_skill", "unload_skill", "update_plan", "update_handoff", "request_workspace",
    "find_sources", "read_history", "read_handoff_message",
})


def worker_call(name: str, args: dict | None = None, *, call_id: str | None = None) -> dict:
    """一条原生工具调用；控制调用可用简写（finish、ask_user 等）。"""
    import uuid

    full_name = f"task_{name}" if name in WORKER_CONTROL_SHORTCUTS else name
    return {"id": call_id or f"call_{uuid.uuid4().hex[:12]}", "name": full_name, "args": dict(args or {})}


class ScriptedWorkerAgent:
    """按脚本返回模型响应的 Worker 替身（原生工具调用协议）。

    每个脚本步骤对应一次 Assistant 消息：``worker_call(...)`` 是单次调用，
    ``[worker_call(...), ...]`` 是同批多次调用，``AIMessage`` 原样返回（无调用即纯文本）。
    ``contexts`` 记录每次调用时模型看到的完整消息，供断言对话内容。
    """

    def __init__(self, *steps, report: str | None = None) -> None:
        self.steps = list(steps)
        self.report_text = report
        self.contexts: list[list[object]] = []
        self.tools: list[list[dict]] = []
        self.report_outcomes: list[dict] = []

    def decide(self, task, tools, *, execution=None, available=None):
        from langchain_core.messages import AIMessage

        from aiive.task_runtime.agent_executor import AgentDecision
        from aiive.task_runtime.context_engine import ContextEngine
        from aiive.task_runtime.usage import change_model_calls, record_tokens

        assert self.steps, "脚本已用完：模型又被调用了一次"
        step = self.steps.pop(0)
        self.tools.append(tools)
        change_model_calls(task, 1)
        self.contexts.append(ContextEngine(_object_session(task)).build(
            task, execution=execution, available=available,
        )[0])
        if hasattr(step, "tool_calls"):
            message = step
        else:
            calls = step if isinstance(step, (list, tuple)) else [step]
            message = AIMessage(
                content="", id=f"ai_{len(self.contexts)}",
                tool_calls=[dict(call) for call in calls],
            )
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        record_tokens(task, usage)
        _object_session(task).commit()
        return AgentDecision(
            message=message, model="fake-task-model", token_usage=usage,
            prompt_refs=["task_runtime.worker_system@test"], input_snapshot={"task_id": task.id},
        )

    def generate_report(self, task, outcome, *, renew) -> tuple[str, dict, bool]:
        from aiive.task_runtime.usage import change_model_calls, record_tokens

        self.report_outcomes.append(dict(outcome))
        if not renew():
            return self.report_text or str(outcome.get("summary") or ""), {}, True
        change_model_calls(task, 1)
        usage = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
        record_tokens(task, usage)
        _object_session(task).commit()
        return self.report_text or str(outcome.get("summary") or "任务报告正文。"), usage, False


def _object_session(obj) -> object:
    from sqlalchemy import inspect as sa_inspect

    return sa_inspect(obj).session


def persist_running_job(
    db: Session,
    *,
    job_type: str,
    payload: dict,
    trace_id: str | None = None,
    job_id: str | None = None,
    worker_id: str = "test",
    operation_id: str | None = None,
    max_retries: int = 3,
    lease_seconds: int = 300,
):
    """以 running 状态持久化一条 OutboxJob 并返回对应的 ClaimedJob。

    生产 Worker 的 claim fencing 要求 Job 行存在、status=running、claim_token /
    locked_by 严格匹配且 lease 有效，因此直接调用 Handler 的用例必须落一条真
    实 Job，不能只构造内存 ClaimedJob。
    """
    import uuid as _uuid
    from datetime import datetime, timedelta, timezone

    from aiive.db.models import OutboxJob
    from aiive.worker.outbox_dto import ClaimedJob

    job = OutboxJob(
        id=job_id or str(_uuid.uuid4()),
        operation_id=operation_id or f"test:{_uuid.uuid4()}",
        job_type=job_type,
        status="running",
        payload=dict(payload),
        trace_id=trace_id,
        claim_token=str(_uuid.uuid4()),
        locked_by=worker_id,
        lease_expires_at=datetime.now(timezone.utc) + timedelta(seconds=lease_seconds),
        max_retries=max_retries,
    )
    db.add(job)
    db.commit()
    return ClaimedJob(
        id=job.id,
        job_type=job_type,
        payload=dict(payload),
        trace_id=trace_id,
        retry_count=0,
        max_retries=max_retries,
        claim_token=job.claim_token,
        schema_version=1,
        worker_id=worker_id,
    )


def claim_existing_job(
    db: Session, job_id: str, *, worker_id: str = "test", lease_seconds: int = 300,
) -> tuple[str, str]:
    """把已存在的 OutboxJob 置为 running 并返回 (claim_token, worker_id)。"""
    import uuid as _uuid
    from datetime import datetime, timedelta, timezone

    from aiive.db.models import OutboxJob

    job = db.query(OutboxJob).filter(OutboxJob.id == job_id).first()
    assert job is not None, f"OutboxJob 不存在: {job_id}"
    job.status = "running"
    job.claim_token = job.claim_token or str(_uuid.uuid4())
    job.locked_by = worker_id
    job.lease_expires_at = datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
    db.commit()
    return job.claim_token, worker_id


def ensure_running_claim(
    claimed: "ClaimedJob", *, lease_seconds: int = 300, db: Session | None = None,
):
    """在测试库把该 ClaimedJob 对应的 OutboxJob 置为 running（claim fencing 前置）。

    直接调用 Handler 的用例必须满足生产 claim 契约：行存在、status=running、
    claim_token / locked_by 严格匹配、lease 未过期。
    """
    from datetime import datetime, timedelta, timezone

    from aiive.db.models import OutboxJob

    session = db or _current_test_session
    if session is None:
        return claimed
    db = session
    row = db.query(OutboxJob).filter(OutboxJob.id == claimed.id).first()
    if row is None:
        row = OutboxJob(
            id=claimed.id,
            operation_id=f"test:{claimed.id}",
            job_type=claimed.job_type,
            status="running",
            payload=dict(claimed.payload or {}),
            trace_id=claimed.trace_id,
            max_retries=claimed.max_retries,
        )
        db.add(row)
    row.status = "running"
    row.claim_token = claimed.claim_token or "test-claim"
    row.locked_by = claimed.worker_id or "test"
    row.lease_expires_at = datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
    db.commit()
    return claimed

def attach_memory_event_source(db, record):
    """Explicit valid provenance for legacy memory fixtures (never autouse).

    Orphan/quarantine tests deliberately do not call this helper. The Event is
    a real ORM row with the memory's original time, so cutoff tests stay real.
    """
    import uuid
    from aiive.db.models import Thread, Event
    from aiive.db.forget_models import ContentProvenanceRef

    db.flush()
    event_id = record.source_event_id or str(uuid.uuid4())
    event = db.get(Event, event_id)
    if event is None:
        thread = Thread(id=str(uuid.uuid4()), title="memory fixture source")
        db.add(thread)
        db.flush()
        event = Event(id=event_id, trace_id=str(uuid.uuid4()), thread_id=thread.id,
                      event_type="user_message", payload={"text": record.content},
                      created_at=record.created_at)
        db.add(event)
    db.add(ContentProvenanceRef(owner_type="memory_record", owner_id=record.id,
                               source_type="event", source_id=event_id))
    db.flush()
    return event


def create_memory_source_event(db, thread_id=None, text="source fixture"):
    import uuid
    from aiive.db.models import Thread, Event

    thread_id = thread_id or str(uuid.uuid4())
    if db.get(Thread, thread_id) is None:
        db.add(Thread(id=thread_id, title="source fixture"))
        db.flush()
    event = Event(id=str(uuid.uuid4()), trace_id=str(uuid.uuid4()), thread_id=thread_id,
                  event_type="user_message", payload={"text": text})
    db.add(event)
    db.flush()
    return event


class FakeLLMClient(LLMClient):
    """测试用假 LLM 客户端，不做真实 API 调用，返回预设的固定内容。

    用于单元测试和集成测试，避免依赖外部 LLM 服务。每次调用 chat() 会记录调用历史，
    便于测试断言。
    """
    def __init__(
        self,
        fixed_content: str = "Hello from FakeLLM",
        fixed_model: str = "fake-model",
        fixed_usage: dict[str, int] | None = None,
        latency_ms: float = 10.0,
    ):
        """初始化假 LLM 客户端。

        参数:
            fixed_content: 每次调用返回的固定文本内容
            fixed_model: 模拟的模型名称
            fixed_usage: 模拟的 token 用量
            latency_ms: 模拟的调用延迟（毫秒）
        """
        super().__init__(
            base_url="http://fake",
            api_key="fake-key",
            default_model=fixed_model,
            timeout_seconds=1,
        )
        self._fixed_content: str = fixed_content
        self._fixed_model: str = fixed_model
        self._fixed_usage: dict[str, int] = fixed_usage or {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
        }
        self._latency_ms: float = latency_ms
        self._call_history: list[dict[str, Any]] = []

    @override
    def chat(
        self,
        messages: Sequence[dict[str, Any]],
        model: str | None = None,
        temperature: float | None = None,
        timeout: int | None = None,
        trace_id: str | None = None,
        json_mode: bool = False,
    ) -> LLMResponse:
        """模拟同步聊天完成，记录调用历史并返回固定的预设内容。

        参数:
            messages: 对话消息列表
            model: 模型名称
            temperature: 温度参数
            timeout: 超时时间
            trace_id: 追踪 ID

        返回值:
            LLMResponse: 包含预设内容和元信息的响应对象
        """
        if trace_id is None:
            trace_id = str(uuid.uuid4())

        self._call_history.append({
            "messages": list(messages),
            "model": model,
            "temperature": temperature,
            "trace_id": trace_id,
            "json_mode": json_mode,
        })

        return LLMResponse(
            content=self._fixed_content,
            model=model or self._fixed_model,
            latency_ms=self._latency_ms,
            usage=dict(self._fixed_usage),
            raw_preview='{"choices":[{"message":{"content":"' + self._fixed_content + '"}}]}',
            trace_id=trace_id,
            finish_reason="stop",
        )
