"""
TurnExecutionService：统一的 Turn 生命周期管理 (Phase 1).

Phase 1: 使用 ContextAssembler 保证有界上下文。
"""
from __future__ import annotations

import asyncio
import hashlib
import json as _json
import logging
import threading
import uuid as _uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, load_only
from sqlalchemy import func

from aiive.core.llm_client import LLMClient, LLMClientError, default_llm_client
from aiive.db.base import SessionLocal
from aiive.db.models import (
    ApprovalRequest,
    ContextSnapshot,
    Epoch,
    Event,
    LLMCall,
    OutboxJob,
    Segment,
    Thread,
    TurnRecord,
)
from aiive.memory.extraction_policy import MessageSource, MemorySignalAction
from aiive.memory.recall_config import RecallConfig
from aiive.runtime.action_cards import ChatResponse
from aiive.runtime.agent_graph import (
    AgentGraph,
    AgentGraphResult,
    GraphExecutionInterrupted,
    ToolRecord,
    TurnCancelled,
    flatten_tool_result,
)
from aiive.runtime.context_assembler import (
    AssembledContext,
    ContextAssembler,
    ContextBudgetExceededError,
)
from aiive.runtime.context_budget import ContextBudget
from aiive.runtime.epoch_manager import EpochManager
from aiive.runtime.execution_context import TurnExecutionContext
from aiive.config import settings
from aiive.core.assistant_protocol import PROVIDER_METADATA
from aiive.runtime.thread_state import ThreadState
from aiive.runtime.thread_bootstrap import ThreadBootstrapService
from aiive.runtime.conversation_state import (
    broadcast_execution_status,
    get_current_thread_id,
)
from aiive.runtime.thread_lease import (
    OWNER_TURN,
    TURN_LEASE_SECONDS,
    acquire_thread_lease,
    release_thread_lease,
    renew_thread_lease,
)
from aiive.runtime.token_counter import LiteLLMTokenCounter
from aiive.runtime.token_models import ModelProfile, TokenSafetyConfig
from aiive.runtime.tool_normalizer import ToolResultNormalizer
from aiive.runtime.turn_events import claimed_task_terminal_events, finish_task_terminal_events, mark_turn_handled
from aiive.runtime.working_state import WorkingStateService

from functools import lru_cache

LEASE_DURATION = timedelta(seconds=300)
HEARTBEAT_INTERVAL = 60


def _compute_request_fingerprint(message: str, thread_id: str | None) -> str:
    canonical = _json.dumps({
        "message": message,
        "thread_id": thread_id or "",
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


def _turn_conflict_error_payload(message: str) -> dict[str, Any]:
    """把 Turn 冲突转换为 SSE error payload（status/retryable 与 HTTP 契约一致）。

    turn_in_progress 是「忙，可稍后重试」：202 + retryable；
    stale_thread_id 及其他冲突是客户端状态过期：409 且不可盲目重试。
    """
    busy = message == "turn_in_progress"
    return {
        "type": "error",
        "error": message,
        "message": message,
        "retryable": busy,
        "trace_id": None,
        "_status": 202 if busy else 409,
    }


def _as_aware(value: datetime) -> datetime:
    """SQLite 读回的时间可能无时区；统一补 UTC 后再比较。"""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _next_turn_sequence(db: Session, thread_id: str) -> int:
    """在 Thread 行锁保护下计算下一个递增 turn_sequence。

    返回 (当前最大 turn_sequence 或 0) + 1，作为新 Turn 的不可变序号。
    """
    max_seq = db.query(func.max(TurnRecord.turn_sequence)).filter(
        TurnRecord.thread_id == thread_id,
    ).scalar()
    return (max_seq or 0) + 1


class TurnConflictError(Exception):
    """Turn idempotency conflict."""


class FencingViolationError(Exception):
    """Turn fencing/lease violation."""


# ============================================================================
# TurnHeartbeat
# ============================================================================


class TurnHeartbeat:
    def __init__(
        self, turn_record_id: str, execution_id: str,
        thread_id: str | None = None, fencing_token: int | None = None,
    ):
        self._turn_record_id: str = turn_record_id
        self._execution_id: str = execution_id
        # 线程级占用凭证：与 TurnRecord 租约同时续期，丢失即视为执行权被接管。
        self._thread_id: str | None = thread_id
        self._fencing_token: int | None = fencing_token
        self._stop_event: threading.Event = threading.Event()
        self._lease_lost: threading.Event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started: bool = False

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="turn-heartbeat")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=3)

    @property
    def lease_lost(self) -> bool:
        return self._lease_lost.is_set()

    def _loop(self) -> None:
        while not self._stop_event.wait(HEARTBEAT_INTERVAL):
            db: Session | None = None
            try:
                db = SessionLocal()
                now = datetime.now(timezone.utc)
                affected = db.query(TurnRecord).filter(
                    TurnRecord.id == self._turn_record_id,
                    TurnRecord.execution_id == self._execution_id,
                    TurnRecord.status == "running",
                ).update({
                    TurnRecord.lease_expires_at: now + LEASE_DURATION,
                    TurnRecord.last_heartbeat_at: now,
                    TurnRecord.updated_at: now,
                }, synchronize_session=False)
                db.commit()
                if affected == 0:
                    self._lease_lost.set()
                elif (
                    self._thread_id
                    and self._fencing_token is not None
                    # 线程级占用必须同步续租：否则长 Turn 会让占用先过期，
                    # 后台决策在 Turn 仍在调用模型时抢到占用，重新打开并发窗口。
                    and not renew_thread_lease(
                        self._thread_id,
                        owner_kind=OWNER_TURN,
                        owner_id=self._turn_record_id,
                        fencing_token=self._fencing_token,
                        ttl_seconds=TURN_LEASE_SECONDS,
                    )
                ):
                    self._lease_lost.set()
            except Exception:
                logger.exception("Heartbeat error")
            finally:
                if db is not None:
                    db.close()


# ============================================================================
# ContextBundle (pure data)
# ============================================================================


@dataclass
class ContextBundle:
    """跨数据库会话传递的纯数据上下文。"""

    assembled_ctx: AssembledContext


# ============================================================================
# TurnExecutionService
# ============================================================================


# 无状态共享组件缓存（卡点 4 方案 B）：
#   token_counter / budget / profile / safety / normalizer 均为纯计算、
#   不持有 per-request 状态，可跨请求复用，避免每次请求重建。
#   按 model 名缓存以支持不同模型。WorkingStateService / EpochManager
#   仍每请求新建（见 __init__）。
@lru_cache(maxsize=8)
def _shared_budget() -> ContextBudget:
    return ContextBudget.default()


_SHARED_SAFETY: TokenSafetyConfig = TokenSafetyConfig()


@lru_cache(maxsize=8)
def _shared_profile(model: str) -> ModelProfile:
    return ModelProfile.from_config("deepseek", model)


@lru_cache(maxsize=8)
def _shared_token_counter(model: str) -> LiteLLMTokenCounter:
    return LiteLLMTokenCounter(_SHARED_SAFETY, _shared_profile(model))


@lru_cache(maxsize=8)
def _shared_normalizer(model: str) -> ToolResultNormalizer:
    return ToolResultNormalizer(_shared_token_counter(model), _shared_profile(model).full_name)


def _lock_finalize_rows(db: Session, turn: TurnRecord, execution_id: str) -> TurnRecord | None:
    """Serialize snapshot rotation and cancellation without blocking Worker foreign keys."""
    # Match thread admission order. PostgreSQL FOR NO KEY UPDATE still excludes
    # competing writers, but permits KEY SHARE on both Worker parent references.
    db.query(Thread.id).filter(Thread.id == turn.thread_id).with_for_update(key_share=True).one()
    return db.query(TurnRecord).options(
        load_only(TurnRecord.cancel_requested_at, TurnRecord.lease_expires_at),
    ).filter(
        TurnRecord.id == turn.id,
        TurnRecord.thread_id == turn.thread_id,
        TurnRecord.execution_id == execution_id,
        TurnRecord.status == "running",
    ).populate_existing().with_for_update(key_share=True).one_or_none()


class TurnExecutionService:
    """Unified Turn lifecycle (Phase 1: bounded context)."""

    def __init__(
        self,
        llm_client: LLMClient | None = None,
        message_source: str | MessageSource = MessageSource.USER,
        attachment_ids: list[str] | None = None,
        device_timezone: str | None = None,
        *,
        task_terminal_wakeup: bool = False,
    ):
        self._attachment_ids: list[str] = list(attachment_ids or [])
        from aiive.core.scheduling_time import user_timezone
        self._user_timezone: str | None = user_timezone(device_timezone)
        self._llm_client: LLMClient = llm_client or default_llm_client()
        self._message_source: MessageSource = (
            message_source
            if isinstance(message_source, MessageSource)
            else MessageSource(message_source)
        )
        if task_terminal_wakeup and self._message_source is not MessageSource.RUNTIME_EVENT:
            raise ValueError("task_terminal_wakeup_requires_runtime_event")
        self._task_terminal_wakeup: bool = task_terminal_wakeup
        model = self._llm_client.default_model
        self._profile: ModelProfile = _shared_profile(model)
        self._safety: TokenSafetyConfig = _SHARED_SAFETY
        self._token_counter: LiteLLMTokenCounter = _shared_token_counter(model)
        self._budget: ContextBudget = _shared_budget()
        self._normalizer: ToolResultNormalizer = _shared_normalizer(model)
        self._epoch_mgr: EpochManager = EpochManager()
        self._ws_service: WorkingStateService = WorkingStateService()

    # =====================================================================
    # Public API
    # =====================================================================

    def execute_turn(
        self, message: str, thread_id: str | None = None,
        turn_id: str | None = None,
    ) -> dict[str, Any]:
        return self._execute_turn_impl(message, thread_id, turn_id)

    async def execute_turn_stream(
        self, message: str, thread_id: str | None = None,
        turn_id: str | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """流式执行 Turn：逐 token / tool_call / tool_result 产出 SSE 事件。

        使用 LangGraph astream_events(v2) 实现 token 级真正流式传输，
        替代伪流式（sync 跑完再一次性 yield done）。
        """
        # ── Phase 1: 抢占与上下文加载 ──
        # 这些是同步阻塞调用（行锁、多次 DB 会话、上下文组装与 token 计数）。
        # 若直接跑在事件循环线程上，会冻结整个 ASGI 事件循环（含 WS 通知通道），
        # 导致并发请求被串行化。用 asyncio.to_thread 丢到线程池执行，立即让出
        # 事件循环。每段内部各自新建并关闭 DB 会话，会话生命周期不跨线程，
        # 满足 SQLAlchemy Session 的线程约束。
        try:
            turn, execution_id, lease_token = await asyncio.to_thread(
                self._resolve_and_preempt, message, thread_id, turn_id,
            )
        except TurnConflictError as e:
            err_msg = str(e)
            if err_msg == "turn_cached":
                # 与同步路径行为一致：重放已完成 Turn 的缓存回复而非报错。
                cached = await asyncio.to_thread(
                    self._load_cached_response, thread_id, turn_id,
                )
                if cached is not None:
                    yield {"type": "done", **cached}
                else:
                    yield {"type": "error", "error": "turn_cached_no_payload"}
                return
            yield _turn_conflict_error_payload(err_msg)
            return

        heartbeat = TurnHeartbeat(
            turn.id, execution_id, thread_id=turn.thread_id, fencing_token=lease_token,
        )
        heartbeat.start()
        trace_id = str(_uuid.uuid4())
        exec_ctx = TurnExecutionContext(
            message_source=self._message_source,
            thread_id=turn.thread_id,
            turn_id=turn.turn_id,
            turn_record_id=turn.id,
            execution_id=execution_id,
            trace_id=trace_id,
            request_event_id=turn.request_event_id,
        )
        try:
            yield {
                "type": "started",
                "thread_id": turn.thread_id,
                "turn_id": turn.turn_id,
                "turn_record_id": turn.id,
                "trace_id": trace_id,
            }
        except (asyncio.CancelledError, GeneratorExit):
            heartbeat.stop()
            self._mark_turn_interrupted_safely(turn.id, execution_id, "stream_cancelled_after_started")
            logger.warning(
                "started 后流式 Turn 已取消: turn_id=%s execution_id=%s thread_id=%s",
                turn.turn_id, execution_id, turn.thread_id,
            )
            raise

        def _recover_orphaned() -> None:
            recovery_db = SessionLocal()
            try:
                self._ws_service.recover_orphaned_tools(recovery_db, turn.thread_id)
                recovery_db.commit()
            finally:
                recovery_db.close()

        try:
            await asyncio.to_thread(_recover_orphaned)
        except (asyncio.CancelledError, GeneratorExit):
            heartbeat.stop()
            self._mark_turn_interrupted_safely(turn.id, execution_id, "orphan_recovery_cancelled")
            raise
        except Exception:
            heartbeat.stop()
            self._mark_turn_interrupted_safely(turn.id, execution_id, "orphan_recovery_failed")
            logger.exception("流式 Turn 孤立工具恢复失败: thread_id=%s", turn.thread_id)
            yield {"type": "error", "error": "internal_error", "trace_id": trace_id}
            return

        try:
            ctx_bundle = await asyncio.to_thread(self._load_context, message, turn, exec_ctx)
        except (asyncio.CancelledError, GeneratorExit):
            heartbeat.stop()
            self._mark_turn_interrupted_safely(turn.id, execution_id, "context_loading_cancelled")
            raise
        except ContextBudgetExceededError as e:
            heartbeat.stop()
            self._mark_turn_interrupted_safely(turn.id, execution_id, "context_budget_exceeded")
            yield {
                "type": "error",
                "error": "context_budget_exceeded",
                "message": "上下文超过模型安全预算",
                "retryable": False,
                "trace_id": trace_id,
                "_status": 413,
                "safe_tokens": e.safe_tokens,
                "context_window": e.context_window,
                "hard_input_limit": e.hard_input_limit,
                "partition_reports": [report.__dict__ for report in e.partition_reports],
                "draft_recoverable": True,
            }
            return
        except HTTPException as error:
            heartbeat.stop()
            self._mark_turn_interrupted_safely(turn.id, execution_id, "attachment_unavailable")
            yield {"type": "error", "error": "attachment_unavailable", "message": str(error.detail), "_status": error.status_code, "draft_recoverable": True}
            return
        except Exception:
            heartbeat.stop()
            self._mark_turn_interrupted_safely(turn.id, execution_id, "context_loading_failed")
            logger.exception("流式 Turn 上下文加载失败: thread_id=%s", turn.thread_id)
            yield {"type": "error", "error": "context_loading_failed", "message": "上下文组装失败，本轮尚未执行，可拆分文件后重新上传", "trace_id": trace_id, "draft_recoverable": True}
            return

        # 取消可能在上游（上下文加载）期间到达：进入图执行前先收口。
        if await asyncio.to_thread(self._is_cancel_requested, turn.id):
            heartbeat.stop()
            if self._finalize_cancelled_turn(turn, execution_id, trace_id, []):
                yield {
                    "type": "cancelled",
                    "thread_id": turn.thread_id,
                    "turn_id": turn.turn_id,
                    "turn_record_id": turn.id,
                    "reason": "user_interrupt",
                }
            return

        # ── Phase 2: 流式图执行 ──
        graph_db = SessionLocal()
        try:
            graph = AgentGraph(self._llm_client, graph_db, user_timezone=self._user_timezone)
            ag_result: AgentGraphResult | None = None

            async for event in graph._execute_graph_stream(  # pyright: ignore[reportPrivateUsage]
                message=message, exec_ctx=exec_ctx, ctx_bundle=ctx_bundle,
                cancel_check=lambda: self._is_cancel_requested(turn.id),
            ):
                if event.get("type") == "__graph_result__":
                    ag_result = event["result"]
                else:
                    yield event
        except TurnCancelled as cancelled:
            heartbeat.stop()
            try:
                finalized = self._finalize_cancelled_turn(
                    turn, execution_id, cancelled.trace_id, cancelled.tool_records,
                )
            except Exception:
                logger.exception("取消收口失败: turn_record_id=%s", turn.id)
                yield {"type": "error", "error": "internal_error", "trace_id": trace_id}
                return
            if finalized:
                yield {
                    "type": "cancelled",
                    "thread_id": turn.thread_id,
                    "turn_id": turn.turn_id,
                    "turn_record_id": turn.id,
                    "reason": "user_interrupt",
                }
            return
        except (asyncio.CancelledError, GeneratorExit):
            heartbeat.stop()
            self._mark_turn_interrupted_safely(turn.id, execution_id, "graph_execution_cancelled")
            raise
        except GraphExecutionInterrupted as interrupted:
            heartbeat.stop()
            try:
                self._persist_interrupted_tool_facts(
                    turn, execution_id, interrupted.trace_id, interrupted.tool_records,
                )
            except FencingViolationError:
                yield {"type": "error", "error": "lease_lost", "trace_id": trace_id}
                return
            except Exception:
                yield {"type": "error", "error": "internal_error", "trace_id": trace_id}
                return
            error = interrupted.error
            if isinstance(error, LLMClientError):
                yield {"type": "error", "error": error.code, "message": str(error),
                       "retryable": error.retryable, "trace_id": error.trace_id,
                       "retry_after_seconds": error.retry_after_seconds,
                       "_status": error.status_code or 503,
                       "partial_tool_records": len(interrupted.tool_records)}
            else:
                yield {"type": "error", "error": "internal_error", "trace_id": trace_id,
                       "partial_tool_records": len(interrupted.tool_records)}
            return
        except LLMClientError as error:
            heartbeat.stop()
            self._mark_turn_interrupted_safely(turn.id, execution_id, "llm_client_failed")
            yield {"type": "error", "error": error.code, "message": str(error),
                   "retryable": error.retryable, "trace_id": error.trace_id,
                   "retry_after_seconds": error.retry_after_seconds,
                   "_status": error.status_code or 503}
            return
        except Exception:
            heartbeat.stop()
            self._mark_turn_interrupted_safely(turn.id, execution_id, "graph_execution_failed")
            logger.exception("流式 Turn 图执行失败: thread_id=%s trace_id=%s", turn.thread_id, trace_id)
            yield {"type": "error", "error": "internal_error", "trace_id": trace_id}
            return
        finally:
            graph_db.close()

        if ag_result is None:
            heartbeat.stop()
            self._mark_turn_interrupted_safely(turn.id, execution_id, "graph_result_missing")
            logger.error("流式 Turn 未获得图结果: thread_id=%s trace_id=%s", turn.thread_id, trace_id)
            yield {"type": "error", "error": "internal_error", "trace_id": trace_id}
            return

        # LLM 返回空回复且未执行任何工具 → 异常空响应（仍走统一 finalize 路径，
        # 保证 heartbeat 泄漏防护与取消处理一致）。
        empty_llm_response = False
        if not ag_result.reply and not ag_result.tool_records:
            logger.error(
                "[TurnExecution] LLM 空响应（无回复且无工具调用）: "
                + "trace_id=%s thread_id=%s message=%s",
                ag_result.trace_id, turn.thread_id, message[:100],
            )
            ag_result.reply = "抱歉，模型返回了空响应。请重试或检查 API 配置。"
            empty_llm_response = True

        # ── Phase 3: Finalize + 记忆提取 Outbox ──
        try:
            assembled_ctx = None
            if not empty_llm_response and ctx_bundle:
                assembled_ctx = ctx_bundle.assembled_ctx
            # _finalize_turn 是同步 DB 事务，避免阻塞事件循环
            response = await asyncio.to_thread(
                self._finalize_turn, turn, execution_id, ag_result, heartbeat, assembled_ctx,
            )
        except TurnCancelled as cancelled:
            heartbeat.stop()
            finalized = self._finalize_cancelled_turn(
                turn, execution_id, cancelled.trace_id, cancelled.tool_records,
            )
            if finalized:
                yield {
                    "type": "cancelled",
                    "thread_id": turn.thread_id,
                    "turn_id": turn.turn_id,
                    "turn_record_id": turn.id,
                    "reason": "user_interrupt",
                }
            return
        except FencingViolationError:
            heartbeat.stop()
            yield {"type": "error", "error": "lease_lost"}
            return
        except (asyncio.CancelledError, GeneratorExit):
            heartbeat.stop()
            self._mark_turn_interrupted_safely(turn.id, execution_id, "stream_cancelled")
            logger.warning(
                "流式 Turn 已取消: turn_id=%s execution_id=%s thread_id=%s",
                turn.turn_id, execution_id, turn.thread_id,
            )
            raise
        except Exception:
            heartbeat.stop()
            self._mark_turn_interrupted_safely(turn.id, execution_id, "finalize_failed")
            raise
        finally:
            heartbeat.stop()

        if empty_llm_response:
            response["error"] = "empty_llm_response"
        yield {"type": "done", **response}

    # =====================================================================
    # Phase 1: Resolve, preempt, attribute epoch/segment
    # =====================================================================

    def _resolve_and_preempt(
        self, message: str, thread_id: str | None, turn_id: str | None,
    ) -> tuple[TurnRecord, str, int]:
        """取得线程占用并把 Turn 置为 running；忙则立刻失败且不落任何业务行。

        顺序（关键）：幂等检查（只读）→ 用预生成 TurnRecord ID 抢占线程租约
        → 持久化 TurnRecord + user_message Event → 原子置 running。前台请求
        不等待其他 Turn：拿不到占用直接返回 busy，输入不排队、不入库。
        """
        turn_id = turn_id or str(_uuid.uuid4())
        # 普通用户消息只能进入 ConversationState 指向的唯一 Thread。
        # 校验必须先于租约/TurnRecord/Event：显式传入的旧 thread_id 一律拒绝，
        # 不能通过 ensure_committed_thread 把它“合法化”后继续执行。
        if self._message_source is MessageSource.USER:
            conv_db = SessionLocal()
            try:
                current_tid = get_current_thread_id(conv_db)
            finally:
                conv_db.close()
            if thread_id and thread_id != current_tid:
                raise TurnConflictError("stale_thread_id")
            thread_id = current_tid
        # 内部来源（system_command / runtime_event）保持原有行为：缺省时由
        # ensure_committed_thread 负责创建，且不受唯一 Thread 约束。
        if len(self._attachment_ids) > settings.aiive_attachment_max_count or len(set(self._attachment_ids)) != len(self._attachment_ids):
            from fastapi import HTTPException
            raise HTTPException(400, "附件数量超限或重复")
        committed_tid = ThreadBootstrapService.ensure_committed_thread(thread_id)
        # 指纹必须用解析后的线程计算：同一 turn_id 在不同入口（缺省/显式
        # thread_id）重试时才能命中幂等，不会误判为 idempotency_key_mismatch。
        fingerprint = _compute_request_fingerprint(message, committed_tid)
        if self._attachment_ids:
            fingerprint = hashlib.sha256((fingerprint + _json.dumps(sorted(self._attachment_ids))).encode()).hexdigest()[:16]
        execution_id = str(_uuid.uuid4())
        # 预生成主键：租约 owner_id 必须先于任何持久化确定下来，才能保证
        # “占用成功 → 写 Turn/消息”之间没有第三条路径插入。
        turn_record_id = str(_uuid.uuid4())

        # ── 幂等检查（只读；未取得占用前不产生任何业务行） ──
        db = SessionLocal()
        try:
            existing = db.query(TurnRecord).filter(
                TurnRecord.thread_id == committed_tid,
                TurnRecord.turn_id == turn_id,
            ).first()
            if existing is not None:
                if existing.status == "completed":
                    if existing.request_fingerprint != fingerprint:
                        raise TurnConflictError("idempotency_key_mismatch")
                    raise TurnConflictError("turn_cached")
                if existing.status == "cancelled":
                    # 被取消的输入已从历史中丢弃，同一 turn_id 不复活执行。
                    raise TurnConflictError("turn_cancelled")
                if existing.status == "running":
                    if (
                        existing.lease_expires_at is not None
                        and _as_aware(existing.lease_expires_at) > datetime.now(timezone.utc)
                    ):
                        raise TurnConflictError("turn_in_progress")
                    self._mark_interrupted(db, existing.id, existing.execution_id or "")
                    db.commit()
                    raise TurnConflictError("turn_interrupted")
                if existing.status == "interrupted_unknown":
                    raise TurnConflictError("turn_interrupted")
                if existing.status == "not_started":
                    if existing.request_fingerprint != fingerprint:
                        raise TurnConflictError("idempotency_key_mismatch")
                    turn_record_id = existing.id
        finally:
            db.close()

        # ── 线程级占用：立即尝试（wait_seconds=0），不等待任何其他 Turn ──
        lease = acquire_thread_lease(
            committed_tid,
            owner_kind=OWNER_TURN,
            owner_id=turn_record_id,
            ttl_seconds=TURN_LEASE_SECONDS,
        )
        if lease is None:
            raise TurnConflictError("turn_in_progress")

        try:
            turn_record_id = self._persist_started_turn(
                committed_tid, turn_id, fingerprint, turn_record_id, message,
            )
        except BaseException:
            # 占用已取得但持久化失败：必须交还，否则后台决策被阻塞到租约过期。
            self._release_lease_quietly(committed_tid, turn_record_id)
            raise

        # ── Atomic preemption ──
        db2 = SessionLocal()
        try:
            now = datetime.now(timezone.utc)
            affected = db2.query(TurnRecord).filter(
                TurnRecord.id == turn_record_id,
                TurnRecord.status == "not_started",
            ).update({
                TurnRecord.status: "running",
                TurnRecord.execution_id: execution_id,
                TurnRecord.lease_expires_at: now + LEASE_DURATION,
                TurnRecord.updated_at: now,
            }, synchronize_session=False)
            db2.commit()
            if affected != 1:
                turn = db2.get(TurnRecord, turn_record_id)
                if turn and turn.status == "completed":
                    if turn.request_fingerprint != fingerprint:
                        raise TurnConflictError("idempotency_key_mismatch")
                    raise TurnConflictError("turn_cached")
                raise TurnConflictError("preemption_failed")
        finally:
            db2.close()

        # Reload
        db3 = SessionLocal()
        try:
            turn = db3.get(TurnRecord, turn_record_id)
            if turn is None or turn.status != "running":
                raise TurnConflictError("preemption_failed")
            result = TurnRecord(
                id=turn.id, thread_id=turn.thread_id, turn_id=turn.turn_id,
                turn_sequence=turn.turn_sequence, status=turn.status,
                execution_id=turn.execution_id, request_event_id=turn.request_event_id,
                request_fingerprint=turn.request_fingerprint,
                epoch_id=turn.epoch_id, segment_id=turn.segment_id,
                source=turn.source,
            )
        finally:
            db3.close()

        broadcast_execution_status(committed_tid)
        return result, execution_id, lease.fencing_token

    def _persist_started_turn(
        self,
        thread_id: str,
        turn_id: str,
        fingerprint: str,
        turn_record_id: str,
        message: str,
    ) -> str:
        """在已持有租约的前提下持久化 TurnRecord 与 user_message 事件。

        只处理 not_started（新建或崩溃遗留），其余状态一律视为冲突；
        任何异常都向上抛出，由调用方交还租约。
        """
        db = SessionLocal()
        try:
            # Lock Thread row for epoch/segment serialization
            locked_thread = db.query(Thread).with_for_update().filter(Thread.id == thread_id).one()
            # 记录线程活动时间：Idle Scanner / epoch_manager 依赖该字段判定空闲。
            locked_thread.last_activity_at = datetime.now(timezone.utc)

            existing = db.query(TurnRecord).filter(
                TurnRecord.thread_id == thread_id,
                TurnRecord.turn_id == turn_id,
            ).first()
            if existing is not None:
                if existing.status != "not_started":
                    raise TurnConflictError("preemption_failed")
                # 崩溃遗留的未启动 Turn：续跑同一行，不重复写用户消息。
                existing.attempt_no = (existing.attempt_no or 1) + 1
                db.commit()
                return existing.id

            try:
                next_seq = _next_turn_sequence(db, thread_id)
                epoch, segment = self._epoch_mgr.ensure_epoch_and_segment(
                    db, thread_id, next_seq,
                )
            except IntegrityError:
                # 并发方已创建 epoch/segment：回滚后在新事务中重读；若仍缺失则重试。
                db.rollback()
                db.close()
                db = SessionLocal()
                locked_thread = db.query(Thread).with_for_update().filter(Thread.id == thread_id).one()
                locked_thread.last_activity_at = datetime.now(timezone.utc)
                next_seq = _next_turn_sequence(db, thread_id)
                epoch = db.query(Epoch).filter(Epoch.thread_id == thread_id, Epoch.status == "active").first()
                segment = None
                if epoch is not None:
                    segment = db.query(Segment).filter(Segment.epoch_id == epoch.id, Segment.status == "open").first()
                if epoch is None or segment is None:
                    epoch, segment = self._epoch_mgr.ensure_epoch_and_segment(
                        db, thread_id, next_seq,
                    )

            turn = TurnRecord(
                id=turn_record_id,
                thread_id=thread_id,
                turn_id=turn_id,
                turn_sequence=next_seq,
                status="not_started",
                attempt_no=1,
                request_fingerprint=fingerprint,
                epoch_id=epoch.id if epoch else None,
                segment_id=segment.id if segment else None,
                # 显式记录消息来源，避免取默认 'user' 后与 user_message 事件的
                # message_source 不一致（runtime_event 提醒被误判为普通用户消息）。
                source=self._message_source.value,
            )
            event = Event(
                id=str(_uuid.uuid4()), thread_id=thread_id, turn_id=turn_id,
                turn_event_index=0, trace_id="", event_type="user_message",
                payload={
                    "content": message,
                    "message_source": self._message_source.value,
                },
            )
            db.add(turn)
            db.add(event)
            db.flush()
            turn.request_event_id = event.id
            if self._attachment_ids:
                from aiive.runtime.attachments import bind
                bind(db, self._attachment_ids, turn, event.id)
                event.payload = {**event.payload, "attachment_ids": self._attachment_ids}
            # 记忆冲突待确认：若该 Thread 有未决冲突，把本轮用户消息作为
            # "对澄清问题的回复"入队后台解析（与用户消息事件同事务提交）。
            # 取消收口时必须一并撤销这些任务（见 _finalize_cancelled_turn）。
            if self._message_source is MessageSource.USER:
                try:
                    from aiive.memory.conflict_confirmation import MemoryConflictService

                    MemoryConflictService.enqueue_reply_jobs(
                        db,
                        thread_id=thread_id,
                        user_message=message,
                        turn_id=turn_id,
                        turn_record_id=turn.id,
                        source_event_ids=[event.id],
                    )
                except Exception:
                    logger.exception("记忆冲突回复入队失败（不影响本轮对话）")
            db.commit()
            return turn.id
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _release_lease_quietly(thread_id: str, turn_record_id: str) -> None:
        """持久化失败/异常路径交还租约；失败只记录，不掩盖原始异常。"""
        db = SessionLocal()
        try:
            release_thread_lease(
                db, thread_id, owner_kind=OWNER_TURN, owner_id=turn_record_id,
            )
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("交还线程占用失败: thread_id=%s turn=%s", thread_id, turn_record_id)
        finally:
            db.close()

    def _load_cached_response(
        self, thread_id: str | None, turn_id: str | None,
    ) -> dict[str, Any] | None:
        """加载已完成 Turn 的缓存响应载荷（幂等重放）。"""
        db = SessionLocal()
        try:
            # 缺省 thread_id 同样解析到唯一当前对话，绝不隐式新建 Thread。
            resolved_tid = thread_id or get_current_thread_id(db)
            existing = db.query(TurnRecord).filter(
                TurnRecord.thread_id == ThreadBootstrapService.ensure_committed_thread(resolved_tid),
                TurnRecord.turn_id == (turn_id or ""),
            ).first()
            if existing is not None and existing.response_payload:
                return existing.response_payload
            return None
        finally:
            db.close()

    def _mark_interrupted(
        self, db: Session, turn_record_id: str, execution_id: str,
    ) -> None:
        query = db.query(TurnRecord).filter(
            TurnRecord.id == turn_record_id,
            TurnRecord.status == "running",
        )
        if execution_id:
            # 遗留行可能没有 execution_id：此时只按主键 + running 收口。
            query = query.filter(TurnRecord.execution_id == execution_id)
        row = query.one_or_none()
        if row is None:
            return
        now = datetime.now(timezone.utc)
        if row.cancel_requested_at is not None:
            # 中断（断流/进程异常）时若已有中止请求，按 cancelled 收口：
            # 用户消息同样必须从历史与后续上下文中丢弃。
            row.status = "cancelled"
            self._scrub_request_event(db, row)
            self._cancel_pending_conflict_jobs(db, row.turn_id, now)
        else:
            row.status = "interrupted_unknown"
        row.lease_expires_at = None
        row.last_heartbeat_at = None
        row.updated_at = now
        # 中断即交还线程级占用：后台目标决策不必等到租约自然过期。
        release_thread_lease(
            db, row.thread_id, owner_kind=OWNER_TURN, owner_id=row.id,
        )

    @staticmethod
    def _scrub_request_event(db: Session, turn: TurnRecord) -> None:
        """清除被取消轮次的用户消息正文（保留行与 ID 供审计/外键引用）。"""
        if not turn.request_event_id:
            return
        event = db.get(Event, turn.request_event_id)
        if event is None:
            return
        payload = dict(event.payload or {})
        payload.update({"content": "", "redacted": True, "cancelled": True})
        event.payload = payload

    @staticmethod
    def _cancel_pending_conflict_jobs(db: Session, turn_id: str, now: datetime) -> None:
        """撤销本轮提前入队的记忆冲突回复任务，避免取消的输入继续写记忆。"""
        from aiive.memory.conflict_confirmation import JOB_CONFLICT_REPLY

        db.query(OutboxJob).filter(
            OutboxJob.job_type == JOB_CONFLICT_REPLY,
            OutboxJob.status.in_(("pending", "running")),
            OutboxJob.operation_id.like(f"conflict_reply:%:{turn_id}"),
        ).update({
            OutboxJob.status: "cancelled",
            OutboxJob.terminal_reason: "turn_cancelled",
            OutboxJob.terminal_at: now,
            OutboxJob.updated_at: now,
        }, synchronize_session=False)

    def _mark_turn_interrupted_safely(
        self, turn_record_id: str, execution_id: str, stage: str,
    ) -> None:
        """在独立事务中标记中断，并保留失败日志。"""
        db: Session | None = None
        try:
            db = SessionLocal()
            self._mark_interrupted(db, turn_record_id, execution_id)
            db.commit()
        except Exception:
            if db is not None:
                db.rollback()
            logger.exception(
                "标记流式 Turn 中断失败: turn_record_id=%s execution_id=%s stage=%s",
                turn_record_id, execution_id, stage,
            )
            return
        finally:
            if db is not None:
                db.close()
        thread_id = self._turn_thread_id(turn_record_id)
        if thread_id:
            broadcast_execution_status(thread_id)

    @staticmethod
    def _is_cancel_requested(turn_record_id: str) -> bool:
        """读取持久化取消信号；查询失败按未取消处理（不打断正常生成）。"""
        db = SessionLocal()
        try:
            value = db.query(TurnRecord.cancel_requested_at).filter(
                TurnRecord.id == turn_record_id,
            ).scalar()
            return value is not None
        except Exception:
            logger.exception("读取取消信号失败: turn=%s", turn_record_id)
            return False
        finally:
            db.close()

    @staticmethod
    def _turn_thread_id(turn_record_id: str) -> str | None:
        db = SessionLocal()
        try:
            return db.query(TurnRecord.thread_id).filter(
                TurnRecord.id == turn_record_id,
            ).scalar()
        except Exception:
            logger.exception("查询 Turn 线程失败: turn=%s", turn_record_id)
            return None
        finally:
            db.close()

    @staticmethod
    def _write_tool_batch_events(
        db: Session, turn: TurnRecord, trace_id: str, index: int, records: list[ToolRecord],
        *, interrupted: bool = False, cancelled: bool = False,
    ) -> int:
        batches: dict[int, list[ToolRecord]] = {}
        for record in records:
            batches.setdefault(record.batch_index, []).append(record)

        for batch_index, batch in sorted(batches.items()):
            batch.sort(key=lambda record: record.batch_position)
            carrier = next((record for record in batch if record.provider_metadata), batch[0])
            for phase in ("tool_call", "tool_result"):
                for position, record in enumerate(batch):
                    payload: dict[str, Any] = {
                        "name": record.name, "tool_call_id": record.tool_call_id, "batch_index": batch_index,
                        "batch_position": record.batch_position,
                    }
                    if record.protocol_only or record.status in ("blocked", "pending_approval"):
                        payload["protocol_only"] = True
                        payload["protocol_status"] = record.status
                    if interrupted:
                        payload["interrupted"] = True
                    if cancelled:
                        payload["cancelled"] = True
                    if phase == "tool_call":
                        payload["params"] = record.params
                        if record.read_only is not None:
                            payload["read_only"] = record.read_only
                        if position == 0:
                            if carrier.provider_metadata:
                                payload[PROVIDER_METADATA] = carrier.provider_metadata
                            if carrier.assistant_content:
                                payload["assistant_content"] = carrier.assistant_content
                    else:
                        payload.update(result=record.result, status=record.status)
                        if record.observation:
                            payload["tool_observation"] = record.observation
                    db.add(Event(
                        id=str(_uuid.uuid4()), trace_id=trace_id, thread_id=turn.thread_id,
                        turn_id=turn.turn_id, event_type=phase, turn_event_index=index, payload=payload,
                        created_at=record.called_at if phase == "tool_call" else record.resulted_at,
                    ))
                    index += 1
        return index

    def _persist_interrupted_tool_facts(
        self,
        turn: TurnRecord,
        execution_id: str,
        trace_id: str,
        tool_records: list[ToolRecord],
    ) -> None:
        """原子保存流式中断前完成的工具事实，并将 Turn 标记为中断。"""
        thread_id = turn.thread_id
        db = SessionLocal()
        try:
            affected = db.query(TurnRecord).filter(
                TurnRecord.id == turn.id,
                TurnRecord.execution_id == execution_id,
                TurnRecord.status == "running",
            ).update({
                TurnRecord.status: "interrupted_unknown",
                TurnRecord.updated_at: datetime.now(timezone.utc),
            }, synchronize_session=False)
            if affected != 1:
                raise FencingViolationError("中断工具事实持久化时执行租约已失效")
            release_thread_lease(
                db, turn.thread_id, owner_kind=OWNER_TURN, owner_id=turn.id,
            )

            max_index = db.query(func.max(Event.turn_event_index)).filter(
                Event.thread_id == thread_id, Event.turn_id == turn.turn_id,
            ).scalar()
            self._write_tool_batch_events(
                db, turn, trace_id, int(max_index or 0) + 1, tool_records, interrupted=True,
            )
            db.commit()
        except Exception:
            db.rollback()
            logger.exception(
                "持久化流式中断工具事实失败: turn_record_id=%s execution_id=%s",
                turn.id, execution_id,
            )
            raise
        finally:
            db.close()
        broadcast_execution_status(thread_id)


    def _finalize_cancelled_turn(
        self,
        turn: TurnRecord,
        execution_id: str,
        trace_id: str,
        tool_records: list[ToolRecord],
    ) -> bool:
        """取消收口：标记 cancelled、丢弃用户消息、保留工具事实、原子释放占用。

        不做正常 _finalize_turn 的任何事：不写 llm_response/chat_ended、
        不轮转快照、不入队记忆抽取。返回 False 表示 Turn 已不在 running
        （已正常完成或已被其他路径收口），调用方不得覆盖既有结果。
        """
        thread_id = turn.thread_id
        turn_id = turn.turn_id
        db = SessionLocal()
        try:
            now = datetime.now(timezone.utc)
            affected = db.query(TurnRecord).filter(
                TurnRecord.id == turn.id,
                TurnRecord.execution_id == execution_id,
                TurnRecord.status == "running",
            ).update({
                TurnRecord.status: "cancelled",
                TurnRecord.lease_expires_at: None,
                TurnRecord.last_heartbeat_at: None,
                TurnRecord.updated_at: now,
            }, synchronize_session=False)
            if affected != 1:
                db.rollback()
                logger.info(
                    "取消收口跳过（Turn 已不在 running）: turn_record_id=%s exec=%s",
                    turn.id, execution_id,
                )
                return False

            # 中断前已完成的工具调用是真实副作用凭证，如实保留，不伪装回滚。
            max_index = db.query(func.max(Event.turn_event_index)).filter(
                Event.thread_id == thread_id,
                Event.turn_id == turn_id,
            ).scalar()
            idx = int(max_index or 0) + 1
            self._write_tool_batch_events(
                db, turn, trace_id, idx, tool_records, interrupted=True, cancelled=True,
            )

            row = db.get(TurnRecord, turn.id)
            if row is not None:
                self._scrub_request_event(db, row)
                self._cancel_pending_conflict_jobs(db, row.turn_id, now)

            # 取消完成后才原子释放锁：请求到达时不提前释放，避免新 Turn 在
            # Agent 尚未真正停止时插入。
            release_thread_lease(
                db, thread_id, owner_kind=OWNER_TURN, owner_id=turn.id,
            )
            db.commit()
        except Exception:
            db.rollback()
            logger.exception(
                "取消 Turn 收口失败: turn_record_id=%s execution_id=%s",
                turn.id, execution_id,
            )
            raise
        finally:
            db.close()

        broadcast_execution_status(thread_id)
        return True

    # =====================================================================
    # Phase 5: Finalize (with snapshot rotation)
    # =====================================================================

    def _mark_segment_pending_seal(self, db: Session, turn: TurnRecord, now: datetime) -> None:
        """Only finalized history from this segment can trigger token sealing."""
        if not turn.segment_id:
            return
        cfg = RecallConfig()
        count = db.query(TurnRecord).filter(TurnRecord.segment_id == turn.segment_id).count()
        _, stats = ThreadState(db).load_recent_messages_bounded(
            db=db, thread_id=turn.thread_id, token_budget=None,
            token_counter=self._token_counter, model=self._profile.full_name,
            normalizer=self._normalizer, segment_id=turn.segment_id,
        )
        threshold = min(settings.aiive_segment_seal_token_threshold, self._budget.hard_input_limit * 0.5)
        if count >= cfg.max_segment_turn_records or stats.estimated_tokens >= threshold:
            db.query(Segment).filter(
                Segment.id == turn.segment_id, Segment.status == "open",
                Segment.pending_seal_at.is_(None),
            ).update({Segment.pending_seal_at: now, Segment.sealed_by_turn: turn.turn_sequence},
                     synchronize_session=False)

    def _finalize_turn(
        self, turn: TurnRecord, execution_id: str,
        ag_result: AgentGraphResult, heartbeat: TurnHeartbeat,
        assembled_ctx: AssembledContext | None = None,
        assistant_event_id: str | None = None,
        *,
        task_terminal_wakeup: bool = False,
    ) -> dict[str, Any]:
        if heartbeat.lease_lost:
            raise FencingViolationError("lease lost")

        # commit 会 expire ORM 属性；广播发生在会话关闭之后，必须先固化标量。
        thread_id = turn.thread_id

        # 同步抽取路径会提前生成 assistant 回复事件的真实 Event.id 并传入，
        # 以保证记忆 provenance 与 finalize 持久化事件一致；其余路径在此生成。
        if not assistant_event_id:
            assistant_event_id = str(_uuid.uuid4())

        db = SessionLocal()
        try:
            from aiive.forget.concurrency import acquire_forget_shared_lock
            acquire_forget_shared_lock(db)
            # 取消与完成收口的竞态：取消信号已落库就必须走取消路径，
            # 不能把本轮标成 completed 或产生记忆抽取任务。
            locked_turn = _lock_finalize_rows(db, turn, execution_id)
            if locked_turn is None:
                raise FencingViolationError("fencing violation")
            if locked_turn.cancel_requested_at is not None:
                raise TurnCancelled(
                    trace_id=ag_result.trace_id,
                    partial_reply=ag_result.reply,
                    tool_records=[*ag_result.tool_records, *ag_result.protocol_tool_records],
                )

            now = datetime.now(timezone.utc)
            task_events = claimed_task_terminal_events(db, turn.id)
            if (task_terminal_wakeup or task_events) and (
                locked_turn.lease_expires_at is None or _as_aware(locked_turn.lease_expires_at) <= now
            ):
                raise FencingViolationError("task terminal turn lease expired")
            db.query(Thread).filter(Thread.id == turn.thread_id).update(
                {Thread.last_activity_at: now}, synchronize_session=False,
            )
            event_decisions = {
                str(item.get("event_id") or ""): str(item.get("decision") or "")
                for item in ag_result.event_decisions
            }
            if not finish_task_terminal_events(
                db, task_events, event_decisions, has_reply=bool(ag_result.reply.strip()),
                wakeup=task_terminal_wakeup,
            ):
                ag_result.reply = ""
            publish_reply = not task_terminal_wakeup or bool(ag_result.reply.strip())
            response_dict = ChatResponse(
                reply=ag_result.reply,
                event_id=assistant_event_id,
                thread_id=turn.thread_id,
                trace_id=ag_result.trace_id,
                action_cards=ag_result.action_cards,
                pending_operations=ag_result.pending_operations,
                tool_calls=[
                    {"tool_call_id": r.tool_call_id, "batch_index": r.batch_index, "order_index": r.order_index,
                     "name": r.name, "params": r.params, "status": r.status}
                    for r in ag_result.tool_records
                ],
                tool_results=[
                    {"tool_call_id": r.tool_call_id, "batch_index": r.batch_index, "order_index": r.order_index,
                     "name": r.name, "params": r.params, "result": flatten_tool_result(r.result), "status": r.status}
                    for r in ag_result.tool_records if r.status in ("completed", "failed", "execution_unknown")
                ],
                parse_errors=[],
            ).model_dump(mode="json", exclude_none=True)
            if not publish_reply:
                response_dict.pop("event_id")

            affected = db.query(TurnRecord).filter(
                TurnRecord.id == turn.id,
                TurnRecord.execution_id == execution_id,
                TurnRecord.status == "running",
            ).update({
                TurnRecord.status: "completed",
                TurnRecord.response_payload: response_dict,
                TurnRecord.lease_expires_at: None,
                TurnRecord.last_heartbeat_at: None,
                TurnRecord.updated_at: now,
            }, synchronize_session=False)
            db.flush()
            if affected != 1:
                db.rollback()
                raise FencingViolationError("fencing violation")

            # Append after proactive messages that may already be part of this turn.
            max_index = db.query(func.max(Event.turn_event_index)).filter(
                Event.thread_id == turn.thread_id,
                Event.turn_id == turn.turn_id,
            ).scalar()
            records = [
                record for record in ag_result.tool_records
                if record.provider_metadata or record.status not in ("pending_approval", "blocked")
            ]
            idx = self._write_tool_batch_events(
                db, turn, ag_result.trace_id, int(max_index or 0) + 1,
                [*records, *ag_result.protocol_tool_records],
            )
            if publish_reply or ag_result.provider_metadata.get("provider") == "deepseek":
                payload = {
                    "content": ag_result.reply if publish_reply else "",
                    "action_cards": response_dict["action_cards"],
                    "pending_operations": response_dict["pending_operations"],
                }
                if ag_result.provider_metadata:
                    payload[PROVIDER_METADATA] = ag_result.provider_metadata
                if not publish_reply:
                    payload["protocol_only"] = True
                db.add(Event(id=assistant_event_id, trace_id=ag_result.trace_id, thread_id=turn.thread_id,
                             event_type="llm_response", turn_id=turn.turn_id, turn_event_index=idx,
                             payload=payload))
                idx += 1

            for approval in ag_result.pending_approvals:
                approval_id = str(approval.get("approval_id", "") or "")
                tool_call_id = str(approval.get("id", "") or "")
                tool_name = str(approval.get("name", "") or "")
                tool_args = approval.get("args", {}) if isinstance(approval.get("args"), dict) else {}
                if not approval_id or not tool_call_id or not tool_name:
                    raise ValueError("待审批工具缺少稳定标识")
                db.add(ApprovalRequest(
                    id=approval_id,
                    thread_id=turn.thread_id,
                    turn_record_id=turn.id,
                    turn_id=turn.turn_id,
                    trace_id=ag_result.trace_id,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    tool_args=tool_args,
                    tool_args_hash=str(approval.get("tool_args_hash", "") or ""),
                    descriptor_hash=str(approval.get("descriptor_hash", "") or ""),
                    risk_snapshot=approval.get("risk_snapshot", {}) if isinstance(approval.get("risk_snapshot"), dict) else {},
                    status="pending",
                ))
                self._ws_service.add_pending_approval(
                    db, turn.thread_id, approval_id, f"confirm:{tool_name}",
                )

            # 审批中工具计入 pending_approvals 数量
            pending_count = sum(1 for r in ag_result.tool_records if r.status == "pending_approval")
            db.add(Event(id=str(_uuid.uuid4()), trace_id=ag_result.trace_id, thread_id=turn.thread_id,
                         event_type="chat_ended", turn_id=turn.turn_id, turn_event_index=idx,
                         payload={"tool_calls": len(ag_result.tool_records), "tool_succeeded": sum(1 for r in ag_result.tool_records if r.status == "completed"), "tool_failed": sum(1 for r in ag_result.tool_records if r.status == "failed"), "pending_approvals": pending_count, "parse_errors": 0, "llm_usage": ag_result.llm_usage.as_dict()}))

            db.flush()
            self._mark_segment_pending_seal(db, turn, now)

            # ContextSnapshot with Phase 1 rotation
            snapshot_id = self._rotate_snapshot(db, turn, ag_result, assembled_ctx)
            if turn.source == "user" and publish_reply:
                from aiive.experience.capture import enqueue_capture

                enqueue_capture(
                    db, turn=turn, trace_id=ag_result.trace_id, snapshot_id=snapshot_id,
                    uses=ag_result.context_snapshot.selection_trace.get("experience_uses", []),
                )

            # Phase 1: write token estimation record for observability (§7.7)
            if assembled_ctx is not None:
                tc = assembled_ctx.total_token_count
                db.add(LLMCall(
                    id=str(_uuid.uuid4()),
                    trace_id=ag_result.trace_id,
                    thread_id=turn.thread_id,
                    model=self._profile.full_name,
                    latency_ms=0,
                    input_preview=(ag_result.user_message or "")[:200],
                    output_preview=ag_result.reply[:200] if ag_result.reply else None,
                    estimated_prompt_tokens=tc.estimated_tokens,
                    safe_prompt_tokens=tc.safe_tokens,
                    actual_prompt_tokens=(
                        ag_result.llm_usage.input_tokens
                        if ag_result.llm_usage.calls_reported
                        else None
                    ),
                    actual_completion_tokens=(
                        ag_result.llm_usage.output_tokens
                        if ag_result.llm_usage.calls_reported
                        else None
                    ),
                    token_source=tc.source,
                ))

            # 自动记忆抽取统一走 Outbox，与 Turn/Event 在同一事务提交。
            memory_action = ag_result.memory_signal.action
            if memory_action in (
                MemorySignalAction.EXTRACT_ASYNC.value,
                MemorySignalAction.EXTRACT_SYNC.value,
            ):
                extraction_mode = (
                    "priority_async"
                    if memory_action == MemorySignalAction.EXTRACT_SYNC.value
                    else "async"
                )
                db.add(OutboxJob(
                    operation_id=f"memory_extraction:{turn.id}:{_uuid.uuid4().hex[:8]}",
                    job_type="memory_extraction", status="pending",
                    payload={
                        "user_message": getattr(ag_result, 'user_message', ''),
                        "message_source": self._message_source.value,
                        # Attachment-derived replies are chat evidence, never automatic memory input.
                        "reply": "" if any(
                            (e.payload or {}).get("name") == "read_attachment"
                            and not (e.payload or {}).get("protocol_only")
                            for e in db.query(Event).filter(Event.thread_id == turn.thread_id, Event.turn_id == turn.turn_id, Event.event_type == "tool_result").all()
                        ) else ag_result.reply,
                        "thread_id": turn.thread_id,
                        "source_turn_record_id": turn.id,
                        "source_turn_id": turn.turn_id,
                        "extraction_mode": extraction_mode,
                        "source_event_ids": [
                            turn.request_event_id,    # 用户消息真实 Event.id
                            assistant_event_id,        # Assistant 回复真实 Event.id
                        ],
                        # 显式标注 assistant 回复事件，供 worker 区分 source_type
                        # （标为 llm_reply）；旧任务缺此字段时 worker 用 .get() 兼容。
                        "assistant_event_id": assistant_event_id,
                    },
                    trace_id=ag_result.trace_id, max_retries=3,
                ))

            # 事件收口：defer 留给 Outbox 稍后决策，其余标记 handled，
            # 避免同一事件在 Turn 结束后被决策作业二次调用模型。
            try:
                mark_turn_handled(db, turn.id, event_decisions)
            except Exception:
                # 收件箱收口失败不应阻断 Turn 提交；未收口事件由 Outbox 兜底。
                logger.exception("Turn 事件收件箱收口失败: turn_id=%s", turn.turn_id)

            # 线程级占用与 Turn 完成同一事务释放：提交成功即让出，后台决策
            # 可以立刻接手；提交失败则由租约自然过期兜底。
            release_thread_lease(
                db, turn.thread_id, owner_kind=OWNER_TURN, owner_id=turn.id,
            )

            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

        broadcast_execution_status(thread_id)
        return response_dict

    def _rotate_snapshot(
        self, db: Session, turn: TurnRecord,
        ag_result: AgentGraphResult, assembled_ctx: AssembledContext | None,
    ) -> str:
        """Rotate under the thread lock already held by _lock_finalize_rows."""

        current = db.query(ContextSnapshot).filter(
            ContextSnapshot.thread_id == turn.thread_id,
            ContextSnapshot.retention == "current",
        ).first()

        total_tokens = assembled_ctx.total_token_count.safe_tokens if assembled_ctx else 0
        seq = turn.turn_sequence or 0

        snapshot = ag_result.context_snapshot

        new_snap = ContextSnapshot(
            trace_id=ag_result.trace_id,
            thread_id=turn.thread_id,
            stable_prefix_hash=snapshot.stable_prefix_hash,
            context_items=[item.to_dict() for item in snapshot.items],
            meta={
                "total_tool_calls": len(ag_result.tool_records),
                "full_contents": dict(snapshot.full_contents),
                "selection_trace": dict(snapshot.selection_trace),
                "injected_memory_ids": list(snapshot.injected_memory_ids),
                "source_memory_ids": list(snapshot.source_memory_ids),
            },
            epoch_id=turn.epoch_id,
            segment_id=turn.segment_id,
            turn_sequence=seq,
            token_total=total_tokens,
        )

        if current is None or seq > (current.turn_sequence or 0):
            db.query(ContextSnapshot).filter(
                ContextSnapshot.thread_id == turn.thread_id,
                ContextSnapshot.retention == "previous",
            ).update({"retention": "temporary"})
            if current:
                current.retention = "previous"
            new_snap.retention = "current"
        else:
            new_snap.retention = "temporary"

        db.add(new_snap)

        # 乱序完成且无审计价值的 temporary 快照直接删除，不持久保留（§14.1）
        db.query(ContextSnapshot).filter(
            ContextSnapshot.thread_id == turn.thread_id,
            ContextSnapshot.retention == "temporary",
        ).delete()

        # 审计快照上限 5（保留最新），保证 current≤1 / previous≤1 / audit≤5 / 总数≤7
        audit_excess = (
            db.query(ContextSnapshot)
            .filter(
                ContextSnapshot.thread_id == turn.thread_id,
                ContextSnapshot.retention == "audit",
            )
            .order_by(ContextSnapshot.turn_sequence.desc())
            .offset(5)
            .all()
        )
        for snap in audit_excess:
            db.delete(snap)
        return new_snap.id

    # =====================================================================
    # Shared lifecycle
    # =====================================================================

    def _execute_turn_impl(
        self, message: str, thread_id: str | None, turn_id: str | None,
    ):
        try:
            turn, execution_id, lease_token = self._resolve_and_preempt(
                message, thread_id, turn_id,
            )
        except TurnConflictError as e:
            err_msg = str(e)
            if err_msg == "turn_cached":
                cached = self._load_cached_response(thread_id, turn_id)
                if cached is not None:
                    return cached
                return {"reply": "", "error": "turn_cached_no_payload"}
            if err_msg == "turn_in_progress":
                return {
                    "reply": "", "error": "turn_in_progress",
                    "retryable": True, "_status": 202,
                }
            return {"reply": "", "error": err_msg, "_status": 409}

        heartbeat = TurnHeartbeat(
            turn.id, execution_id, thread_id=turn.thread_id, fencing_token=lease_token,
        )
        heartbeat.start()

        try:
            # Crash recovery: clean orphaned running tools。
            # 必须在 heartbeat.start() 之后的统一 try 内执行，否则此处抛异常会
            # 泄漏心跳线程且 Turn 永久停留在 running。
            recovery_db = SessionLocal()
            try:
                self._ws_service.recover_orphaned_tools(recovery_db, turn.thread_id)
                recovery_db.commit()
            finally:
                recovery_db.close()

            # Phase 2: Context assembly (via ContextAssembler)
            trace_id = str(_uuid.uuid4())
            exec_ctx = TurnExecutionContext(
                message_source=self._message_source,
                thread_id=turn.thread_id,
                turn_id=turn.turn_id,
                turn_record_id=turn.id,
                execution_id=execution_id,
                trace_id=trace_id,
                task_terminal_wakeup=self._task_terminal_wakeup,
                request_event_id=turn.request_event_id,
            )
            ctx_bundle = self._load_context(message, turn, exec_ctx)

            # Phase 3: AgentGraph execution
            graph_db = SessionLocal()
            try:
                graph = AgentGraph(self._llm_client, graph_db, user_timezone=self._user_timezone)
                ag_result = graph._execute_graph(  # pyright: ignore[reportPrivateUsage]
                    message=message, exec_ctx=exec_ctx, ctx_bundle=ctx_bundle,
                    # 同步路径也在节点边界检查取消：下一轮 LLM/工具调用前停止，
                    # 不必等到最终收口点。
                    cancel_check=lambda: self._is_cancel_requested(turn.id),
                )
            finally:
                graph_db.close()

            # LLM 返回空回复且未执行任何工具 → 异常空响应，向用户明确提示，
            # 同时标记 turn 为 completed 避免阻塞后续消息。
            if not self._task_terminal_wakeup and not ag_result.reply and not ag_result.tool_records:
                logger.error(
                    "[TurnExecution] LLM 空响应（无回复且无工具调用）: "
                    + "trace_id=%s thread_id=%s message=%s",
                    ag_result.trace_id, turn.thread_id, message[:100],
                )
                # 仍然走 finalize 路径以标记 turn 为 completed（避免卡住后续 turn），
                # 但注入一条用户可见的错误回复。
                ag_result.reply = (
                    "抱歉，模型返回了空响应。请重试或检查 API 配置。"
                )
                response = self._finalize_turn(turn, execution_id, ag_result, heartbeat, assembled_ctx=None)
                # 在最终响应中附加错误字段，便于前端展示
                response["error"] = "empty_llm_response"
                return response

            # Phase 4: Finalize + 记忆提取 Outbox
            assembled_ctx = ctx_bundle.assembled_ctx if ctx_bundle else None
            response = self._finalize_turn(
                turn, execution_id, ag_result, heartbeat, assembled_ctx,
                task_terminal_wakeup=self._task_terminal_wakeup,
            )
            return response

        except TurnCancelled as cancelled:
            # 同步路径没有 token 流，取消只能在收口点感知（流式路径已在
            # LangGraph 事件循环内逐段检查并提前停止）。
            self._finalize_cancelled_turn(
                turn, execution_id, cancelled.trace_id, cancelled.tool_records,
            )
            return {
                "reply": "",
                "error": "turn_cancelled",
                "cancelled": True,
                "_status": 409,
            }
        except GraphExecutionInterrupted as interrupted:
            self._persist_interrupted_tool_facts(turn, execution_id, interrupted.trace_id, interrupted.tool_records)
            raise interrupted.error from interrupted
        except ContextBudgetExceededError as e:
            logger.error("Context budget exceeded: %s", e)
            db = SessionLocal()
            try:
                self._mark_interrupted(db, turn.id, execution_id)
                db.commit()
            finally:
                db.close()
            return {
                "reply": "",
                "error": "context_budget_exceeded",
                "message": "上下文超过模型安全预算",
                "retryable": False,
                "safe_tokens": e.safe_tokens,
                "context_window": e.context_window,
                "hard_input_limit": e.hard_input_limit,
                "partition_reports": [report.__dict__ for report in e.partition_reports],
                "_status": 413,
            }
        except Exception:
            db = SessionLocal()
            try:
                self._mark_interrupted(db, turn.id, execution_id)
                db.commit()
            except Exception:
                logger.exception("mark_interrupted failed")
            finally:
                db.close()
            raise
        finally:
            heartbeat.stop()

    # =====================================================================
    # Phase 2: Context loading via ContextAssembler
    # =====================================================================

    def _load_context(
        self, message: str, turn: TurnRecord, exec_ctx: TurnExecutionContext,
    ) -> ContextBundle:
        db = SessionLocal()
        try:
            thread = db.get(Thread, turn.thread_id)
            if thread is None:
                thread = Thread(id=turn.thread_id)
                db.add(thread)
                db.flush()

            assembler = ContextAssembler(
                token_counter=self._token_counter,
                budget=self._budget,
                profile=self._profile,
                normalizer=self._normalizer,
            )

            assembled = assembler.assemble(
                db=db,
                message=message,
                thread=thread,
                _source=exec_ctx.message_source.value,
                upper_bound_sequence=turn.turn_sequence or 1,
                trace_id=exec_ctx.trace_id,
                current_turn_id=turn.turn_id,
                request_event_id=exec_ctx.request_event_id,
                user_timezone=self._user_timezone,
            )
            from aiive.forget.durable_sources import persist_sources
            source_events = assembled.agent_ctx.get("attachment_source_event_ids", [])
            from aiive.forget.concurrency import acquire_forget_shared_lock
            from aiive.forget.durable_sources import references_visible
            acquire_forget_shared_lock(db)
            if not references_visible(db, {"event": source_events}):
                raise ValueError("attachment_source_unavailable")
            persist_sources(db, "attachment_context", turn.id, {"source_event_ids": source_events})
            uses = assembled.snapshot.selection_trace.get("experience_uses", [])
            if uses:
                from aiive.experience.insights import source_payload

                refs = source_payload(db, uses)
                persist_sources(db, "experience_turn_context", turn.id, {
                    "source_turn_record_id": refs.get("turn_record", []),
                    "source_event_ids": refs.get("event", []),
                    "memory_ids": refs.get("memory_record", []),
                })
            db.commit()

            return ContextBundle(assembled_ctx=assembled)
        finally:
            db.close()
