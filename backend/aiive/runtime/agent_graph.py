"""
运行时层 - LangGraph Agent 图编排（替代 agent_loop.py）。

全面使用 LangGraph StateGraph + ToolNode 原生机制处理工具调用循环。
所有工具调用由 LLM + bind_tools() + LangGraph 原生 ToolNode + policy_check 架构处理。

架构流程：
  START -> assistant -> policy_check -> [tools -> assistant] -> END

- assistant：带 bind_tools 的 LLM 节点，生成带有原生 tool_calls 的 AIMessage
- policy_check：基于 ToolRegistry 元数据校验 tool_calls（非关键词匹配）
- tools：LangGraph 原生 ToolNode，执行工具并生成 ToolMessage

核心职责：
1. 构建 LangChain LLM 并绑定工具
2. 构建包含身份、记忆、任务的系统提示
3. 组装对话历史
4. 构建并运行 LangGraph StateGraph
5. 记录事件日志并完成持久化（finalize）
"""

from __future__ import annotations

import asyncio
import hashlib
import json as _json
import logging
import operator
import time
import uuid as _uuid
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Annotated, Any

logger = logging.getLogger(__name__)

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages import convert_to_openai_messages
from langchain_core.runnables import Runnable
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from aiive.runtime.agent_core import AGENT_GRAPH_CONFIG, compile_agent, model_decision
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode
from sqlalchemy.orm import Session
from typing_extensions import TypedDict

from aiive.context.run_context import RunContext
from aiive.core.action_planner import ActionPlanner, MemorySignalDecision
from aiive.core.assistant_protocol import PROVIDER_METADATA, assistant_message_kwargs, assistant_metadata
from aiive.core.deepseek_chat import AIiveChatDeepSeek
from aiive.core.llm_client import LLMClient, LLMClientError, normalize_llm_error
from aiive.core.function_calling import build_chat_model, validate_calls, correction_allowed
from aiive.memory.extraction_policy import MemoryExtractionPolicy, MemorySignalAction
from aiive.runtime.context_assembler import ContextBudgetExceededError, ContextSnapshotData, ContextSnapshotItem
from aiive.core.message_time import message_stamp, timestamp, tool_timing, with_message_stamp
from aiive.runtime.execution_context import TurnExecutionContext
from aiive.runtime.context_budget import ContextBudget
from aiive.runtime.tool_bindings import DynamicTools, search_bindings
from aiive.runtime.policy_engine import check_tool_calls, PolicyAction
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.runtime.thread_state import ThreadState
from aiive.runtime.action_cards import ActionCard, PendingOperation
from aiive.runtime.tool_executor import ToolCallRecord, build_action_cards, build_pending_operations
from aiive.runtime.trace import Trace
from aiive.runtime.tool_events import (
    StreamToolCallMatcher as _StreamToolCallMatcher,
    ToolExecutionReceipt as ToolExecutionReceipt,
    parse_tool_execution_receipt as parse_tool_execution_receipt,
    summarize_tool_receipt,
)
from aiive.tools.langchain_adapter import build_langchain_tools
from aiive.tools.registry import ToolRegistry
from aiive.runtime.tool_normalizer import ToolResultNormalizer
from aiive.runtime.tool_output_guard import PAGED_TOOL_RESULTS
from aiive.runtime.token_counter import LiteLLMTokenCounter
from aiive.runtime.working_state import WorkingStateService
from aiive.runtime.message_normalizer import normalize_tool_call, normalize_tool_result
from aiive.core.message_time import AssistantPrefix
from aiive.runtime.turn_events import (
    INTERNAL_CONTEXT_HEADER,
    DecisionMarkerStreamFilter as _DecisionMarkerStreamFilter,
    build_internal_context,
    claimed_task_terminal_events,
    claim_pending_events,
    decision_from_response,
    parse_decision_marker,
    record_task_status_reads,
    set_decisions,
    task_terminal_turn_live,
)
from aiive.worker.job_types import MAIN_AGENT_TASK_TERMINAL

_RECORDED_AT = "aiive_recorded_at"


def _tool_calls_paired(messages: list[Any]) -> bool:
    """工具调用与 ToolMessage 是否全部配对。

    事件只能注入在安全边界：存在未回填的 tool_call 时不追加任何消息，
    避免破坏 assistant tool-call → tool-result 的严格配对。
    """
    pending: set[str] = set()
    for message in messages:
        if isinstance(message, AIMessage):
            for call in getattr(message, "tool_calls", None) or []:
                call_id = str(call.get("id", "") or "")
                if call_id:
                    pending.add(call_id)
        elif isinstance(message, ToolMessage):
            pending.discard(str(message.tool_call_id or ""))
    return not pending


def _tool_batch(message: AIMessage, messages: list[Any]) -> dict[str, Any]:
    return {
        "batch_index": sum(isinstance(item, AIMessage) and bool(item.tool_calls) for item in messages) - 1,
        PROVIDER_METADATA: assistant_metadata(message),
        "assistant_content": str(message.content or ""),
    }


def _ws_commit(mutate: "Callable[[Session], None]", turn_record_id: str, operation_id: str = "") -> None:
    """WorkingState 写入：独立短事务。

    惰性导入 SessionLocal，使测试环境对 aiive.db.base.SessionLocal 的 monkeypatch
    能生效（避免直连 Postgres）。写入失败不阻断主流程，仅记录告警。
    """
    from aiive.db.base import SessionLocal
    from aiive.forget.durable_sources import references_visible
    from aiive.forget.source_policy import blocked_reference_ids
    from aiive.worker.outbox_execution_auth import shared_execution_authorization

    db = SessionLocal()
    try:
        with shared_execution_authorization():
            if turn_record_id and not references_visible(db, {"turn_record": [turn_record_id]}):
                return
            if operation_id and blocked_reference_ids(db, "tool_operation", {operation_id: None}):
                return
            mutate(db)
            db.commit()
    except Exception:
        db.rollback()
        logger.exception("[TRACE:graph] WorkingState 写入失败（已回滚）")
    finally:
        db.close()


# 模块级 AgentState，必须定义在模块层级，以便 get_type_hints()
# 能从实例方法内部的闭包中解析类型
class _AgentState(TypedDict):
    """LangGraph 状态字典（模块级定义，支持类型解析）。"""
    messages: Annotated[list[Any], add_messages]
    tool_records: Annotated[list[dict[str, Any]], operator.add]
    tool_validation_ok: bool
    tool_validation_attempts: int
    tool_validation_records: list[dict[str, Any]]
    event_decisions: Annotated[list[dict[str, Any]], operator.add]


# 流式执行期间检测持久化取消信号的间隔：过密会拖慢 token 流，过疏会增加
# 取消后的额外模型输出。0.5s 在交互体验与 DB 压力之间取平衡。
CANCEL_CHECK_INTERVAL_SECONDS = 0.5


class TurnCancelled(Exception):
    """前台 Turn 收到持久化取消信号（cancel_requested_at）。

    与 GraphExecutionInterrupted 区分：取消不是错误，执行链必须停止后续 LLM
    调用与工具执行，由 Turn 层完成状态收口（丢弃用户消息、保留已完成工具事实）。
    """

    def __init__(
        self,
        *,
        trace_id: str = "",
        partial_reply: str = "",
        tool_records: list["ToolRecord"] | None = None,
    ) -> None:
        self.trace_id: str = trace_id
        self.partial_reply: str = partial_reply
        self.tool_records: list[ToolRecord] = list(tool_records or [])
        super().__init__("turn_cancelled")


def _failure_path(error: BaseException) -> str:
    """Exception chain and code locations only. Never format exception values, source lines or locals."""
    path: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        locations = []
        tb = current.__traceback__
        while tb is not None:
            module = tb.tb_frame.f_globals.get("__name__", "")
            if module.startswith("aiive.") or tb.tb_next is None:
                locations.append(f"{module}.{tb.tb_frame.f_code.co_name}:{tb.tb_lineno}")
            tb = tb.tb_next
        path.append(f"{type(current).__name__}[{' > '.join(locations)}]")
        current = current.__cause__ or (None if current.__suppress_context__ else current.__context__)
    return " <- ".join(path)


def _graph_failure(
    error: Exception, *, trace_id: str, model: str, stream: bool, partial_tools: int,
) -> LLMClientError:
    """Log both chat paths consistently and keep the public error independent of private diagnostics."""
    upstream_status = None
    if isinstance(error, LLMClientError):
        stage = "model"
        source = error.__cause__ or error
        upstream_status = getattr(source, "status_code", None) or getattr(
            getattr(source, "response", None), "status_code", None,
        )
        public = error
        public.trace_id = trace_id
    elif isinstance(error, ContextBudgetExceededError):
        stage = "context"
        public = LLMClientError(
            "上下文超过模型安全预算", status_code=413, code="context_budget_exceeded",
            retryable=False, trace_id=trace_id,
        )
    else:
        stage = "graph"
        public = LLMClientError(
            "对话处理过程中发生内部错误", status_code=500, code="agent_execution_failed",
            retryable=False, trace_id=trace_id,
        )
    logger.error(
        "chat_failure trace_id=%s stream=%s stage=%s model=%s code=%s status=%s upstream_status=%s "
        + "retryable=%s partial_tools=%d path=%s",
        trace_id, stream, stage, model, public.code, public.status_code,
        upstream_status if isinstance(upstream_status, int) else None,
        public.retryable, partial_tools, _failure_path(error),
    )
    return public


class GraphExecutionInterrupted(Exception):
    """流式图执行中断，并携带中断前已经确认的工具事实。"""

    def __init__(
        self,
        error: Exception,
        trace_id: str,
        partial_reply: str,
        tool_records: list["ToolRecord"],
    ) -> None:
        self.error: Exception = error
        self.trace_id: str = trace_id
        self.partial_reply: str = partial_reply
        self.tool_records: list[ToolRecord] = tool_records
        super().__init__(str(error))


def _bound_stream_tool_content(content: str, normalizer: Any | None) -> str:
    """Bound only unpaged stream previews, using the same model as normal tool results."""
    from aiive.runtime.tool_normalizer import SINGLE_TOOL_RESULT_INLINE_LIMIT

    limit = getattr(normalizer, "SINGLE_RESULT_INLINE_LIMIT", None) or SINGLE_TOOL_RESULT_INLINE_LIMIT
    preview = content
    while preview and LiteLLMTokenCounter.count_text(preview, padded=False) > limit:
        preview = preview[:len(preview) // 2]
    if preview == content:
        return content
    return preview + "\n…[流式预览已截断]"


def flatten_tool_result(result: object) -> str:
    """从嵌套的 {ok: bool, result: str} 结构中提取实际结果字符串。"""
    if isinstance(result, dict) and "result" in result:
        return result["result"]
    return str(result)



# ---------------------------------------------------------------------------
# Phase 0.5A: AgentGraphResult / ToolRecord (pure data DTOs)
# ---------------------------------------------------------------------------


@dataclass
class ToolRecord:
    """单个工具调用的完整记录。"""
    tool_call_id: str = ""        # LLM 生成的 ID (如 "call_abc123")
    batch_index: int = 0          # 属于第几个 AIMessage(tool_calls=[...])
    name: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] = field(default_factory=dict)
    status: str = "completed"     # "completed" | "failed" | "execution_unknown" | "blocked"
    order_index: int = 0          # 全局执行顺序
    reason: str = ""              # blocked 等状态的原因说明
    provider_metadata: dict[str, str] = field(default_factory=dict, repr=False)
    assistant_content: str = ""
    observation: dict[str, Any] = field(default_factory=dict)
    read_only: bool | None = None
    protocol_only: bool = False
    batch_position: int = 0
    called_at: datetime | None = None
    resulted_at: datetime | None = None


@dataclass
class LLMUsageStats:
    """一次 Agent 图执行中所有主模型调用的聚合 token 用量。"""

    requests: list[dict[str, Any]] = field(default_factory=list)
    calls_reported: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def cache_hit_ratio(self) -> float | None:
        if self.input_tokens <= 0:
            return None
        return round(self.cache_read_tokens / self.input_tokens, 4)

    def as_dict(self) -> dict[str, int | float | None]:
        return {
            "calls_reported": self.calls_reported,
            "peak_input_tokens": max((r["actual_prompt_tokens"] or 0 for r in self.requests), default=0),
            "model_latency_ms": sum(r["latency_ms"] for r in self.requests),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cache_hit_ratio": self.cache_hit_ratio,
        }


@dataclass
class AgentGraphResult:
    """AgentGraph 执行完成后返回的纯数据结构。不含任何 DB 句柄。"""

    reply: str = ""
    trace_id: str = ""
    user_message: str = ""
    tool_records: list[ToolRecord] = field(default_factory=list)
    action_cards: list[ActionCard] = field(default_factory=list)
    pending_operations: list[PendingOperation] = field(default_factory=list)
    pending_approvals: list[dict[str, Any]] = field(default_factory=list)
    context_snapshot: ContextSnapshotData = field(default_factory=ContextSnapshotData)
    memory_signal: Any = None  # MemorySignalDecision
    llm_usage: LLMUsageStats = field(default_factory=LLMUsageStats)
    event_decisions: list[dict[str, Any]] = field(default_factory=list)
    provider_metadata: dict[str, str] = field(default_factory=dict, repr=False)
    protocol_tool_records: list[ToolRecord] = field(default_factory=list, repr=False)


# ---------------------------------------------------------------------------
# AgentGraph 类
# ---------------------------------------------------------------------------


class AgentGraph:
    """Agent 图编排：替代 AgentLoop，全面使用 LangGraph 原生机制。

    负责每个对话轮次的完整生命周期：
    上下文构建 → LangGraph 图执行 → 结果持久化 → action_cards 生成。

    统一入口为 TurnExecutionService.execute_turn（Phase 1 bounded context），
    通过 _execute_graph 执行图推理（ContextAssembler 预组装消息）。

    Attributes:
        _llm_client: AIive LLMClient 实例
        _db: SQLAlchemy 数据库会话
        _thread_state: 线程状态管理器
        _action_planner: 动作规划器（记忆信号分类）
    """

    def __init__(self, llm_client: LLMClient, db: Session, *, user_timezone: str | None = None):
        self._llm_client: LLMClient = llm_client
        self._db: Session = db
        self._thread_state: ThreadState = ThreadState(db)
        self._action_planner: ActionPlanner = ActionPlanner(llm_client)
        self._user_timezone: str | None = user_timezone

    # ------------------------------------------------------------------
    # LangChain LLM 工厂
    # ------------------------------------------------------------------

    def _build_langchain_llm(self) -> ChatOpenAI | AIiveChatDeepSeek:
        return build_chat_model(self._llm_client, streaming=True)

    @staticmethod
    def _collect_llm_usage(messages: list[Any]) -> LLMUsageStats:
        """从最终图状态聚合各次 AIMessage 的 usage 与提示缓存命中。

        LangChain 将 OpenAI/Qwen 的 cached_tokens 归一化到
        input_token_details.cache_read；若兼容端点只保留原始 usage
        （如部分 DeepSeek 版本），再从 response_metadata 补读缓存字段。
        """
        stats = LLMUsageStats()
        for message in messages:
            if not isinstance(message, AIMessage):
                continue
            usage = getattr(message, "usage_metadata", None)
            response_metadata = getattr(message, "response_metadata", None)
            raw_usage: Any = {}
            if isinstance(response_metadata, dict):
                candidate = response_metadata.get("token_usage", response_metadata.get("usage", {}))
                if isinstance(candidate, dict):
                    raw_usage = candidate

            previous = stats.input_tokens, stats.output_tokens, stats.calls_reported
            if isinstance(usage, dict):
                stats.calls_reported += 1
                stats.input_tokens += int(usage.get("input_tokens", 0) or 0)
                stats.output_tokens += int(usage.get("output_tokens", 0) or 0)
                stats.total_tokens += int(usage.get("total_tokens", 0) or 0)
                details = usage.get("input_token_details", {})
                if isinstance(details, dict):
                    stats.cache_read_tokens += int(
                        details.get("cache_read", details.get("cached_tokens", 0)) or 0
                    )
                    stats.cache_write_tokens += int(
                        details.get("cache_creation", details.get("cache_write", 0)) or 0
                    )
            elif raw_usage:
                normalized = LLMClient._normalize_usage(raw_usage)  # pyright: ignore[reportPrivateUsage]
                stats.calls_reported += 1
                stats.input_tokens += normalized["prompt_tokens"]
                stats.output_tokens += normalized["completion_tokens"]
                stats.total_tokens += normalized["total_tokens"]

            if isinstance(response_metadata, dict) and "aiive_latency_ms" in response_metadata:
                reported = stats.calls_reported > previous[2]
                stats.requests.append({
                    "latency_ms": response_metadata["aiive_latency_ms"],
                    "actual_prompt_tokens": stats.input_tokens - previous[0] if reported else None,
                    "actual_completion_tokens": stats.output_tokens - previous[1] if reported else None,
                    **response_metadata.get("aiive_estimate", {}),
                })

            # raw usage 仅用于补足 LangChain 尚未映射的缓存字段，避免重复累计。
            if raw_usage:
                normalized = LLMClient._normalize_usage(raw_usage)  # pyright: ignore[reportPrivateUsage]
                if isinstance(usage, dict):
                    details = usage.get("input_token_details", {})
                    has_cache_read = isinstance(details, dict) and (
                        "cache_read" in details or "cached_tokens" in details
                    )
                    has_cache_write = isinstance(details, dict) and (
                        "cache_creation" in details or "cache_write" in details
                    )
                    if not has_cache_read:
                        stats.cache_read_tokens += normalized.get("cache_read_tokens", 0)
                    if not has_cache_write:
                        stats.cache_write_tokens += normalized.get("cache_write_tokens", 0)

        if stats.calls_reported:
            logger.info(
                "[TRACE:graph] LLM usage: calls=%d input=%d output=%d total=%d "
                + "cache_read=%d cache_write=%d hit_ratio=%s",
                stats.calls_reported,
                stats.input_tokens,
                stats.output_tokens,
                stats.total_tokens,
                stats.cache_read_tokens,
                stats.cache_write_tokens,
                stats.cache_hit_ratio,
            )
        return stats

    # ------------------------------------------------------------------
    # 系统提示构建
    # ------------------------------------------------------------------

    @staticmethod
    def _build_post_context_items(
        reply: str,
        records: list[dict[str, Any]],
    ) -> tuple[list[ContextSnapshotItem], dict[str, str]]:
        """构建后执行上下文项：Agent 输出、工具调用和工具结果。

        返回 (context_items, full_contents)：
        - context_items: Inspector 展示的四行摘要
        - full_contents: item_id → 完整文本的映射，供前端展开时懒加载
        """
        items: list[ContextSnapshotItem] = []
        full: dict[str, str] = {}

        # Agent 输出
        if reply:
            item_id = "agent_output"
            items.append(ContextSnapshotItem.from_content(
                item_id=item_id, kind="agent_output", source="agent",
                trust_level="trusted", content=reply,
                token_estimate=max(1, len(reply) // 4),
            ))
            full[item_id] = reply

        # 工具调用 + 工具结果
        for i, r in enumerate(records):
            name = r.get("name", "unknown")
            params = r.get("params", {})
            result = r.get("result", {})
            status = r.get("status", "unknown")

            # 工具调用
            call_id = f"tool_call:{i}"
            params_text = _json.dumps(params, ensure_ascii=False)
            full[call_id] = f"名称: {name}\n参数: {params_text}"
            items.append(ContextSnapshotItem.from_content(
                item_id=call_id, kind="tool_call", source="tools",
                trust_level="trusted", content=full[call_id],
                token_estimate=max(1, len(params_text) // 4),
            ))

            # 工具结果
            result_id = f"tool_result:{i}"
            if name == "read_attachment":
                # Snapshot retains the read reference, never an attachment body.
                result = {"attachment_id": params.get("attachment_id"), "query": params.get("query", ""), "chunk_index": params.get("chunk_index", 0), "body_omitted": True}
            result_text = _json.dumps(result, ensure_ascii=False)
            full[result_id] = f"名称: {name}\n状态: {status}\n结果: {result_text}"
            items.append(ContextSnapshotItem.from_content(
                item_id=result_id, kind="tool_result", source="tools",
                trust_level="trusted", content=full[result_id],
                token_estimate=max(1, len(result_text) // 4),
            ))

        return items, full

    # ------------------------------------------------------------------
    # 图构建（非流式）
    # ------------------------------------------------------------------

    def _build_graph(
        self,
        llm_with_tools: Runnable[Any, Any],
        tools: list[StructuredTool],
        registry: ToolRegistry | None,
        trace_id: str = "",
        _thread_id: str = "",
        _model: str = "",
        normalizer: "ToolResultNormalizer | None" = None,
        ws_service: "WorkingStateService | None" = None,
        thread_id: str = "",
        turn_record_id: str = "",
        execution_id: str = "",
        turn_id: str = "",
        context_forget_revision: int | None = None,
        cancel_check: Callable[[], bool] | None = None,
        task_terminal_wakeup: bool = False,
        input_snapshot: ContextSnapshotData | None = None,
        tools_schema: list[dict[str, Any]] | None = None,
        input_limit: int | None = None,
        bind_discovered: Callable[[list[StructuredTool]], Any] | None = None,
        run_context: RunContext | None = None,
    ) -> tuple[Any, list[dict[str, Any]], list[dict[str, Any]]]:
        """构建并返回编译后的 StateGraph、工具记录引用列表和待审批列表。

        Returns:
            (compiled_graph, tool_records, pending_approvals) 三元组
        """
        tool_records: list[dict[str, Any]] = []
        _pending_approval_list: list[dict[str, Any]] = []
        args_by_id: dict[str, dict[str, Any]] = {}
        zone = self._user_timezone or "UTC"
        counter = LiteLLMTokenCounter()
        model_requests = 0
        estimate: dict[str, Any] = {}
        dynamic = DynamicTools(len(tools), input_limit or ContextBudget.default().hard_input_limit)

        def load_discovery_receipt(raw: str) -> str:
            nonlocal llm_with_tools, tools_schema
            if bind_discovered is None or registry is None or run_context is None:
                return raw
            from dataclasses import replace
            from aiive.core.function_calling import function_definitions
            from aiive.desktop.registry_overlay import build_registry_for_thread
            from aiive.forget.concurrency import acquire_forget_shared_lock
            from aiive.task_runtime.read_repository import inherit_sources
            from aiive.tools.derived_capabilities import JsonTransformTool
            try:
                receipt = _json.loads(raw)
            except ValueError:
                return raw
            if not isinstance(receipt, dict):
                return raw
            identities = [item.get("capability_id") for item in receipt.get("tools", []) if isinstance(item, dict)]
            if receipt.get("available"):
                identities.append(receipt.get("capability_id"))
            if not identities:
                return raw
            acquire_forget_shared_lock(self._db)
            catalog = build_registry_for_thread(self._db, thread_id)
            by_alias = {}
            candidates = {}
            sources = {}
            for identity in identities:
                if not isinstance(identity, str):
                    continue
                capability = catalog.get(identity)
                # Foreground execution carries no filesystem, device or network grants.
                if not isinstance(capability, JsonTransformTool) or not turn_record_id:
                    continue
                alias = "transform_" + hashlib.sha256(identity.encode()).hexdigest()[:24]
                by_alias[alias] = identity
                sources[alias] = capability.source_id
                candidates[alias] = capability.with_definition(replace(
                    capability.definition, safety=replace(capability.safety, capability_id=alias),
                ))
            if not receipt.get("available"):
                selected = search_bindings(list(candidates), dynamic.active)
                candidates = {alias: candidates[alias] for alias in selected}
            changes = dynamic.activate(candidates, mode="describe" if receipt.get("available") else "search")
            added = [alias for alias in changes.loaded if registry.get(alias) is None]
            for alias in changes.released:
                registry.unregister(alias)
            for alias in added:
                registry.register(dynamic.active[alias])
                inherit_sources(self._db, "experience_turn_context", turn_record_id, [("capability", sources[alias])])
            self._db.commit()
            if added or changes.released:
                tools[:] = build_langchain_tools(registry, run_context=run_context)
                tools_schema = function_definitions(registry)
                llm_with_tools = bind_discovered(tools)
            if not candidates:
                return raw
            receipt["bound_tools"] = {by_alias[alias]: alias for alias in changes.loaded}
            if receipt.get("available") and changes.loaded:
                # The definition is already in the next request's native tool list.
                receipt.pop("definition", None)
            if changes.deferred:
                receipt["deferred"] = [by_alias[alias] for alias in changes.deferred]
            if changes.released:
                receipt["released"] = changes.released
            return _json.dumps(receipt, ensure_ascii=False)

        def _model_input(
            msgs: list[BaseMessage], injection: str | None, injected: list[dict[str, Any]],
        ) -> list[BaseMessage]:
            nonlocal model_requests
            call_messages: list[BaseMessage] = []
            timings: list[dict[str, Any]] = []
            call_stamps: dict[str, str] = {}
            for index, msg in enumerate(msgs):
                at = msg.response_metadata.get(_RECORDED_AT)
                if at is None:
                    call_messages.append(msg)
                    continue
                if isinstance(msg, AIMessage):
                    # Leave the model's own prefix untouched. The observation carries both timestamps.
                    for call in msg.tool_calls:
                        if call_id := call.get("id"):
                            call_stamps[call_id] = message_stamp(at, "tool_call", zone)
                    call_messages.append(msg)
                    continue
                if isinstance(msg, ToolMessage):
                    ids = [msg.tool_call_id]
                    lines = tool_timing(message_stamp(at, "tool_result", zone), call_stamps.get(msg.tool_call_id))
                else:
                    ids = []
                    lines = message_stamp(at, "runtime_event", zone)
                call_messages.append(msg.model_copy(update={"content": with_message_stamp(str(msg.content or ""), lines)}))
                timings.append({
                    "message_index": index, "tool_call_ids": ids, "timestamp_utc": timestamp(at),
                    "projection": lines,
                })
            if injection:
                call_messages.append(SystemMessage(content=injection))

            if input_snapshot is not None:
                wire = convert_to_openai_messages(call_messages)
                for msg, record in zip(call_messages, wire, strict=True):
                    if isinstance(msg, AIMessage):
                        record[PROVIDER_METADATA] = assistant_metadata(msg)
                count = counter.count_messages(_model, wire, tools_schema)
                estimate.update(estimated_prompt_tokens=count.estimated_tokens, safe_prompt_tokens=count.safe_tokens,
                                token_source=count.source)
                if input_limit is not None and count.safe_tokens > input_limit:
                    raise ContextBudgetExceededError(count.safe_tokens, input_limit, hard_input_limit=input_limit)
                if not (timings or injection or dynamic.active):
                    model_requests += 1
                    return call_messages
                runtime_times = [
                    {"event_id": item["event_id"], "timestamp_utc": item["created_at"],
                     "projection": item["time_projection"]}
                    for item in injected if f"event_id={item['event_id']}）" in (injection or "")
                ]
                content = _json.dumps({
                    "message_times": timings, "runtime_event_times": runtime_times,
                    "input_tokens": count.estimated_tokens,
                }, ensure_ascii=False)
                item_id = f"model_request_times:{model_requests}"
                input_snapshot.full_contents[item_id] = content
                input_snapshot.items.append(ContextSnapshotItem.from_content(
                    item_id, "model_request_times", "runtime", "trusted", content,
                    token_estimate=counter.count_text(content, _model, padded=False),
                ))
            model_requests += 1
            return call_messages

        def _ensure_not_cancelled() -> None:
            """节点边界检查持久化取消信号：同步/流式两条链路都在下一节点前停止。"""
            if cancel_check is not None and cancel_check():
                raise TurnCancelled(trace_id=trace_id)

        def _load_event_injection() -> tuple[str | None, list[dict[str, Any]]]:
            """在安全边界领取待注入事件；没有事件时不产生任何额外 LLM 调用。"""
            if not thread_id or not turn_record_id:
                return None, []
            db = self._db
            try:
                task_turn_live = task_terminal_turn_live(db, turn_record_id, execution_id)
                task_events = claimed_task_terminal_events(db, turn_record_id) if task_turn_live else []
                rows = task_events + claim_pending_events(
                    db,
                    thread_id=thread_id,
                    turn_record_id=turn_record_id,
                    turn_id=turn_id,
                    task_terminal_only=task_terminal_wakeup,
                    include_task_terminal=task_turn_live and not task_events,
                )
                if not rows:
                    # 结束本次只读事务，避免长 Turn 持有跨多轮的旧快照。
                    db.commit()
                    return None, []
                text = build_internal_context(db, rows, zone=zone)
                snapshot = [
                    {
                        "event_id": row.id,
                        "event_type": row.event_type,
                        "created_at": timestamp(row.created_at),
                        "time_projection": message_stamp(row.created_at, "runtime_event", zone),
                        "priority": int(row.priority or 0),
                        "payload": dict(row.payload or {}),
                    }
                    for row in rows
                ]
                db.commit()
                logger.info(
                    "[TRACE:graph] EVENT_INJECT count=%d ids=%s",
                    len(snapshot), [item["event_id"] for item in snapshot],
                )
                return text, snapshot
            except Exception:
                db.rollback()
                logger.exception("[TRACE:graph] 事件注入领取失败（保持待处理）")
                return None, []

        def _record_event_injection(
            injected: list[dict[str, Any]],
            internal_context: str,
            decision: str,
            response: Any,
            tool_names: list[str],
            raw_content: str = "",
        ) -> None:
            """Trace：完整保留注入的系统上下文与模型决策（聊天时间线不读取）。"""
            from aiive.runtime.event_logger import EventLogger

            db = self._db
            try:
                EventLogger(db).log_event(
                    trace_id=trace_id or "",
                    thread_id=thread_id,
                    event_type="turn_event_injection",
                    turn_id=turn_id or None,
                    payload={
                        "events": injected,
                        "internal_context": internal_context,
                        "decision": decision,
                        "tool_calls": tool_names,
                        "content_preview": str(getattr(response, "content", "") or "")[:2000],
                        # 清洗前的真实模型输出（含决策标记），保证审计不因过滤丢失执行记录。
                        "content_raw_preview": raw_content[:2000],
                    },
                )
                db.commit()
            except Exception:
                db.rollback()
                logger.exception("[TRACE:graph] 事件注入 Trace 写入失败")

        def _persist_event_decisions(injected: list[dict[str, Any]], decision: str) -> None:
            db = self._db
            try:
                ids = [str(item.get("event_id") or "") for item in injected]
                set_decisions(db, ids, {event_id: decision for event_id in ids if event_id})
                db.commit()
            except Exception:
                db.rollback()
                logger.exception("[TRACE:graph] 事件决策记录失败（finalize 会收口）")

        def _assistant(state: _AgentState) -> dict[str, Any]:
            """assistant 节点：LLM 推理，可生成 tool_calls。

            事件注入边界：只有工具调用与 ToolMessage 全部配对后才追加内部
            SystemMessage；注入复用本次 LLM 请求，不额外发起模型调用。
            """
            _ensure_not_cancelled()
            msgs = state["messages"]
            logger.info("[TRACE:graph] ASSISTANT(ns) msgs_count=%d", len(msgs))
            injection_text: str | None = None
            injected: list[dict[str, Any]] = []
            if _tool_calls_paired(msgs):
                injection_text, injected = _load_event_injection()
            if task_terminal_wakeup and not injection_text:
                # A foreground Turn may have already drained the Inbox before we acquired the lease.
                return {"messages": [AIMessage(content="", response_metadata={"provider": "aiive"})]}
            from aiive.forget.concurrency import forget_revision
            if context_forget_revision is not None and forget_revision(self._db) != context_forget_revision:
                return {"messages": [AIMessage(content="聊天历史已删除，本轮上下文失效。请重新发送消息。",
                                               response_metadata={"provider": "aiive"})]}
            model_input = _model_input(msgs, injection_text, injected)
            try:
                resp = model_decision(llm_with_tools, model_input)
            except LLMClientError:
                raise
            except Exception as error:
                raise normalize_llm_error(error, trace_id) from error
            if resp.tool_calls and isinstance(resp.content, str):
                resp.content = AssistantPrefix().feed(resp.content, final=True)
            resp.response_metadata["aiive_estimate"] = estimate.copy()
            if resp.tool_calls:
                resp.response_metadata[_RECORDED_AT] = datetime.now(timezone.utc)
            tc_count = len(getattr(resp, "tool_calls", None) or [])
            content_len = len(str(resp.content or ""))
            logger.info("[TRACE:graph] ASSISTANT(ns) tool_calls=%d content_len=%d", tc_count, content_len)
            # LLM 返回既无内容也无工具调用属于异常空响应，记录以便定位根因
            # （模型侧偶发、工具绑定异常、streaming 兼容问题等）。
            if tc_count == 0 and content_len == 0:
                logger.warning(
                    "[TRACE:graph] ASSISTANT(ns) LLM 返回空响应（无内容且无工具调用）: msgs_count=%d",
                    len(msgs),
                )
            if tc_count > 0:
                from aiive.web.credentials import public_tool_arguments

                for tc in resp.tool_calls:
                    logger.info(
                        "[TRACE:graph] ASSISTANT(ns) tc: name=%s args=%s",
                        tc.get("name", "?"),
                        public_tool_arguments(str(tc.get("name", "?")), tc.get("args", {}) or {}),
                    )
            # 收集 tool_call 参数，供后续 tool_result 关联
            for tc in getattr(resp, "tool_calls", None) or []:
                args_by_id[tc.get("id", "") or ""] = tc.get("args", {})
            event_decisions: list[dict[str, Any]] = []
            if injection_text and injected:
                tool_names = [str(tc.get("name", "") or "") for tc in (resp.tool_calls or [])]
                raw_content = str(resp.content or "")
                cleaned, decision = decision_from_response(raw_content, tool_names)
                if cleaned != resp.content:
                    resp.content = cleaned
                event_decisions = [
                    {
                        "event_id": item["event_id"],
                        "event_type": item["event_type"],
                        "decision": (parse_decision_marker(raw_content)[1] or "continue")
                        if item["event_type"] == MAIN_AGENT_TASK_TERMINAL else decision,
                    }
                    for item in injected
                    if item["event_type"] != MAIN_AGENT_TASK_TERMINAL or not tool_names
                ]
                _record_event_injection(
                    injected, injection_text, decision, resp, tool_names, raw_content=raw_content,
                )
                _persist_event_decisions(injected, decision)
                logger.info(
                    "[TRACE:graph] EVENT_DECISION decision=%s ids=%s",
                    decision, [item["event_id"] for item in injected],
                )
            return {"messages": [resp], "event_decisions": event_decisions}

        def _policy_check(state: _AgentState) -> str:
            """策略检查节点：根据 ToolRegistry 元数据校验 tool_calls。"""
            nonlocal _pending_approval_list
            msgs = state.get("messages", [])
            if not msgs:
                logger.info("[TRACE:graph] POLICY_CHECK(ns): no messages → finalize")
                return "finalize"
            last_msg = msgs[-1]
            if not isinstance(last_msg, AIMessage) or not last_msg.tool_calls:
                logger.info("[TRACE:graph] POLICY_CHECK(ns): no tool_calls → finalize")
                return "finalize"
            if last_msg.additional_kwargs.get("aiive_call_errors"):
                return "continue"  # No dispatch/approval for malformed calls; repair the whole batch.
            tool_calls_raw = [
                {"name": tc["name"], "args": tc.get("args", {}), "id": tc.get("id", "")}
                for tc in last_msg.tool_calls
            ]
            logger.info("[TRACE:graph] POLICY_CHECK(ns): %d tool_calls=%s", len(tool_calls_raw), [tc["name"] for tc in tool_calls_raw])
            result = check_tool_calls(tool_calls_raw, registry, trust=ToolTrustPolicy.load(self._db))
            if result.action == PolicyAction.CONFIRM and registry is not None and not validate_calls(last_msg, registry).ok:
                return "continue"  # Invalid parameters must be repaired before creating an approval.
            if result.action == PolicyAction.CONFIRM:
                batch = _tool_batch(last_msg, msgs)
                _pending_approval_list[:] = [
                    {"name": tc["name"], "args": tc.get("args", {}), "id": tc.get("id", ""),
                     "safe_tool_calls": tool_calls_raw, "called_at": last_msg.response_metadata.get(_RECORDED_AT),
                     "resulted_at": datetime.now(timezone.utc), **batch}
                    for tc in last_msg.tool_calls
                ]
                for pos, approval in enumerate(_pending_approval_list):
                    approval["batch_position"] = pos
                logger.info("[TRACE:graph] POLICY_CHECK(ns): action=CONFIRM → confirm (%d tools)", len(_pending_approval_list))
                return "confirm"
            logger.info("[TRACE:graph] POLICY_CHECK(ns): action=%s → %s", result.action, "finalize" if result.action == PolicyAction.BLOCK else "continue")
            if result.action == PolicyAction.BLOCK:
                # 记录被阻止的工具事实（tool_blocked 卡片），避免阻断原因丢失后
                # 被误报为 empty_llm_response。
                blocked_set = set(result.blocked_tools)
                batch = _tool_batch(last_msg, msgs)
                for pos, tc in enumerate(tool_calls_raw):
                    blocked = tc["name"] in blocked_set
                    if not blocked and not batch[PROVIDER_METADATA]:
                        continue
                    tool_records.append({
                        "name": tc["name"],
                        "params": tc.get("args", {}),
                        "result": {"ok": False, "result": f"blocked: {result.reason}"},
                        "status": "blocked",
                        "reason": result.reason,
                        "trace_id": trace_id,
                        "tool_call_id": str(tc.get("id", "") or ""),
                        "protocol_only": not blocked,
                        "batch_position": pos,
                        "called_at": last_msg.response_metadata.get(_RECORDED_AT),
                        "resulted_at": datetime.now(timezone.utc),
                        **batch,
                    })
                return "finalize"
            return "continue"

        def _validate_tools(state: _AgentState) -> dict[str, Any]:
            """在副作用发生前验证整批工具参数，并生成可供模型纠正的 ToolMessage。"""
            msgs = state.get("messages", [])
            last_msg = msgs[-1] if msgs else None
            if not isinstance(last_msg, AIMessage) or not last_msg.tool_calls:
                return {
                    "tool_validation_ok": True,
                    "tool_validation_attempts": 0,
                    "tool_validation_records": [],
                }
            # 单元测试可直接传入临时 StructuredTool 而不提供 Registry；生产路径
            # 始终提供 Registry，并由 registry.execute 再做一次纵深校验。
            if registry is None:
                return {
                    "tool_validation_ok": True,
                    "tool_validation_attempts": 0,
                    "tool_validation_records": [],
                }

            validation = validate_calls(last_msg, registry)
            has_invalid = not validation.ok

            if not has_invalid:
                return {
                    "tool_validation_ok": True,
                    "tool_validation_attempts": 0,
                    "tool_validation_records": [],
                }

            attempts = int(state.get("tool_validation_attempts", 0) or 0) + 1
            batch = _tool_batch(last_msg, msgs)
            feedback = validation.feedback(last_msg)
            feedback_at = datetime.now(timezone.utc)
            for msg in feedback:
                msg.response_metadata[_RECORDED_AT] = feedback_at
            validation_records: list[dict[str, Any]] = []
            for pos, tc in enumerate(last_msg.tool_calls):
                call_id = str(tc.get("id", "") or "")
                name = str(tc.get("name", "") or "")
                payload = validation.errors[call_id]
                reason = "工具参数本地校验失败" if payload.get("error_type") != "batch_aborted_due_to_invalid_arguments" else "同批参数校验失败，工具未执行"
                content = _json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                record = {
                    "name": name,
                    "params": tc.get("args", {}),
                    "result": {
                        "ok": False,
                        "result": content,
                        "error_type": str(payload.get("error_type", "")),
                    },
                    "status": "parse_error",
                    "reason": reason,
                    "trace_id": trace_id,
                    "tool_call_id": call_id,
                    "batch_position": pos,
                    "called_at": last_msg.response_metadata.get(_RECORDED_AT),
                    "resulted_at": feedback_at,
                    **batch,
                }
                validation_records.append(record)
            if batch[PROVIDER_METADATA]:
                tool_records.extend({**record, "protocol_only": True} for record in validation_records)
            logger.info(
                "[TRACE:graph] VALIDATE_TOOLS(ns): invalid batch attempts=%d tools=%s",
                attempts,
                [tc.get("name", "") for tc in last_msg.tool_calls],
            )
            return {
                "messages": feedback,
                "tool_validation_ok": False,
                "tool_validation_attempts": attempts,
                "tool_validation_records": validation_records,
            }

        def _route_after_validation(state: _AgentState) -> str:
            if state.get("tool_validation_ok", True):
                decision = _policy_check(state)
                return "tools" if decision == "continue" else decision
            attempts = int(state.get("tool_validation_attempts", 0) or 0)
            if not correction_allowed(attempts):
                return "validation_abort"
            return "assistant"

        def _validation_abort(state: _AgentState) -> dict[str, Any]:
            final_records = list(state.get("tool_validation_records", []))
            if final_records and not final_records[0].get(PROVIDER_METADATA):
                tool_records.extend(final_records)
            return {
                "messages": [AIMessage(
                    content=(
                        "工具参数连续校验失败，已停止执行以避免错误操作。"
                        "请补充或确认必要参数后再试。"
                    ),
                    response_metadata={"provider": "aiive"},
                )],
                "tool_records": final_records,
            }

        def _confirm_node(state: _AgentState) -> dict[str, Any]:  # pyright: ignore[reportUnusedParameter]
            """确认节点：冻结服务端工具调用，等待 Turn 最终事务持久化。

            CONFIRM 工具不在此节点执行；审批事实与 action card 在 Turn 完成时
            原子落库，之后只能由审批 API 读取并执行。
            """
            if not _pending_approval_list:
                return {}
            if registry is None:
                raise RuntimeError("审批节点缺少 ToolRegistry")
            for pa in _pending_approval_list:
                tc_name = str(pa.get("name", "") or "")
                tc_args = pa.get("args", {}) if isinstance(pa.get("args"), dict) else {}
                reg = registry.get(tc_name)
                if reg is None or not reg.safety.descriptor_hash:
                    raise RuntimeError(f"工具 {tc_name} 缺少有效的 descriptor hash")
                canonical_args = _json.dumps(
                    tc_args, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
                )
                pa["approval_id"] = str(_uuid.uuid4())
                pa["tool_args_hash"] = hashlib.sha256(canonical_args.encode("utf-8")).hexdigest()
                pa["descriptor_hash"] = reg.safety.descriptor_hash
                pa["risk_snapshot"] = {
                    "risk_level": reg.safety.risk_level,
                    "requires_confirmation": reg.safety.requires_confirmation,
                    "writes_external_world": reg.safety.writes_external_world,
                    "can_delete": reg.safety.can_delete,
                    "executor_kind": reg.executor_kind,
                    "executor_node_id": reg.executor_node_id,
                }
            logger.info("[TRACE:graph] CONFIRM(ns): prepared %d pending approvals", len(_pending_approval_list))
            return {}

        def _tools_node(state: _AgentState) -> dict[str, Any]:
            """tools 节点：执行工具并追踪执行记录。

            Phase 1 接线：
            - 调用前：向 WorkingState.running_tool_state 登记每个 tool_call；
            - 调用后：规范化工具结果（大型结果有界引用化为 Artifact），
              并从 running_tool_state 移除、写入 verified_tool_states、
              若有 artifact 引用则写入 artifact_refs。
            """
            _ensure_not_cancelled()
            def record_completion(request: Any, execute: Callable[..., Any]) -> Any:
                result = execute(request)
                if isinstance(result, ToolMessage):
                    result.response_metadata[_RECORDED_AT] = datetime.now(timezone.utc)
                return result

            native_tool_node = ToolNode(tools, wrap_tool_call=record_completion)
            last_msg = state["messages"][-1]
            tc_list = (last_msg.tool_calls or []) if isinstance(last_msg, AIMessage) else []
            tc_names = [tc.get("name", "") for tc in tc_list]
            logger.info("[TRACE:graph] TOOLS(ns): invoking %d tools=%s", len(tc_names), tc_names)

            # ── 调用前：登记 running_tool_state + 未提交副作用 ──
            if ws_service is not None and tc_list:
                ws: WorkingStateService = ws_service
                def _register(db: Session) -> None:
                    for tc in tc_list:
                        ws.add_running_tool(
                            db, thread_id, turn_record_id, execution_id,
                            str(tc.get("id", "") or ""), str(tc.get("name", "") or ""),
                        )
                        # 副作用跟踪：writes_external_world 的工具登记未提交副作用
                        reg = registry.get(str(tc.get("name", "") or "")) if registry is not None else None
                        if reg is not None and reg.safety.writes_external_world:
                            ws.add_uncommitted_side_effect(
                                db, thread_id,
                                ref=str(tc.get("id", "") or ""),
                                description=str(tc.get("name", "") or ""),
                                risk=reg.safety.risk_level, turn_record_id=turn_record_id,
                            )
                _ws_commit(_register, turn_record_id)

            try:
                result = native_tool_node.invoke(state)
                logger.info("[TRACE:graph] TOOLS(ns): result messages=%d", len(result.get("messages", [])))
            except Exception:
                # 调用失败：尽力清理 running_tool_state + 未提交副作用（recover_orphaned_tools 兜底）
                if ws_service is not None and tc_list:
                    ws_b: WorkingStateService = ws_service
                    def _clean(db: Session) -> None:
                        calls = [(turn_record_id, str(tc.get("id", "") or "")) for tc in tc_list]
                        unsettled = ws_b.unsettled_tool_calls(db, calls)
                        for _, call_id in calls:
                            ws_b.remove_running_tool(db, thread_id, call_id)
                            if call_id not in unsettled:
                                ws_b.remove_uncommitted_side_effect(db, thread_id, call_id)
                    _ws_commit(_clean, turn_record_id)
                raise

            tool_messages = {m.tool_call_id: m for m in result.get("messages", []) if isinstance(m, ToolMessage)}
            task_status_reads: dict[str, str] = {}
            batch = _tool_batch(last_msg, state["messages"]) if isinstance(last_msg, AIMessage) else {}

            for pos, tc in enumerate(tc_list):
                tm = tool_messages.get(str(tc.get("id") or ""))
                raw_content = str(tm.content) if tm else ""
                tool_name = str(tc.get("name") or "")

                dynamic.touch(tool_name)
                if tool_name == "search_worker_capabilities" and tm is not None and tm.status == "success":
                    raw_content = load_discovery_receipt(raw_content)
                    tm.content = raw_content
                receipt = parse_tool_execution_receipt(raw_content)
                registration = registry.get(tool_name) if registry is not None else None
                is_error = not receipt.ok
                record_status = receipt.status
                args = tc.get("args", {})
                if (tool_name == "get_task_status" and tm is not None and tm.tool_call_id == tc.get("id")
                        and tm.status == "success" and record_status == "completed"
                        and not any(args.get(key) for key in ("evidence_id", "artifact_id", "details_cursor", "report_cursor"))):
                    try:
                        status_view = _json.loads(raw_content)
                    except ValueError:
                        status_view = None
                    if (isinstance(status_view, dict) and isinstance(status_view.get("task_id"), str)
                            and status_view["task_id"] == args.get("task_id")
                            and isinstance(status_view.get("status"), str)
                            and ("report" in status_view or "details_page" in status_view)):
                        task_status_reads[status_view["task_id"]] = status_view["status"]

                # 已在源头分页。再次引用化会使模型只能拿到新引用，无法读到正文和游标。
                artifact_ref = ""
                if tm is not None and normalizer is not None and tool_name not in PAGED_TOOL_RESULTS:
                    norm: ToolResultNormalizer = normalizer
                    try:
                        view = norm.normalize(
                            raw_content, thread_id, trace_id,
                            turn_record_id=turn_record_id, execution_id=execution_id,
                            tool_call_id=str(tc.get("id", "") or ""),
                        )
                        tm.content = view.to_tool_message_content()
                        if view.is_reference and view.reference:
                            artifact_ref = view.reference.get("artifact_ref", "") or ""
                    except Exception:
                        logger.exception("[TRACE:graph] TOOLS(ns): normalize 失败，保留原内容")

                tool_records.append({
                    "name": tc.get("name", ""),
                    "params": args_by_id.get(str(tc.get("id", "") or ""), {}),
                    "result": {
                        "ok": not is_error,
                        "result": str(tm.content) if tm else raw_content,
                        "operation_id": receipt.operation_id,
                        "execution_status": receipt.execution_status,
                        "error_type": receipt.error_type,
                    },
                    "status": record_status,
                    "observation": summarize_tool_receipt(receipt) if tm is not None else {"status": "not_executed"},
                    "read_only": not registration.safety.writes_external_world if registration else None,
                    "trace_id": trace_id,
                    "tool_call_id": str(tc.get("id", "") or ""),
                    "batch_position": pos,
                    "called_at": last_msg.response_metadata.get(_RECORDED_AT),
                    "resulted_at": tm.response_metadata.get(_RECORDED_AT) if tm is not None else None,
                    **batch,
                })

                # ── B: 调用后维护 verified_tool_states / running_tool_state / artifact_refs ──
                if ws_service is not None:
                    ws_c: WorkingStateService = ws_service
                    def _finalize(
                        db: Session,
                        _tc: Any = tc,
                        _ref: Any = artifact_ref,
                        _err: Any = is_error,
                        _record_status: str = record_status,
                        _operation_id: str = receipt.operation_id,
                    ) -> None:
                        call_id = str(_tc.get("id", "") or "")
                        tool_name = str(_tc.get("name", "") or "")
                        # A replay may register new running/effect entries even
                        # when the durable operation has already completed.
                        ws_c.remove_running_tool(db, thread_id, call_id)
                        if _record_status != "execution_unknown":
                            ws_c.remove_uncommitted_side_effect(db, thread_id, call_id)
                            if not _operation_id:
                                ws_c.update_verified_tool_state(
                                    db, thread_id, tool_name, {"ok": not _err, "tool_call_id": call_id},
                                    turn_record_id=turn_record_id,
                                )
                        if _ref:
                            ws_c.add_artifact_ref(
                                db, thread_id, str(_ref), "tool_result", tool_name, turn_record_id=turn_record_id,
                            )
                    _ws_commit(_finalize, turn_record_id, receipt.operation_id)

            if task_status_reads and turn_record_id:
                from aiive.forget.concurrency import acquire_forget_shared_lock
                acquire_forget_shared_lock(self._db)
                if task_terminal_turn_live(self._db, turn_record_id, execution_id):
                    record_task_status_reads(self._db, turn_record_id, task_status_reads)
                self._db.commit()

            return {
                "messages": result.get("messages", []),
                "tool_records": tool_records[-len(tc_list):] if tc_list else [],
            }

        compiled = compile_agent(
            _AgentState, assistant=_assistant, authorize=_policy_check, validate=_validate_tools,
            after_validation=_route_after_validation, tools=_tools_node, confirm=_confirm_node, abort=_validation_abort,
        )
        return compiled, tool_records, _pending_approval_list

    # ------------------------------------------------------------------
    # Shared graph-execution helpers (extracted from sync + streaming paths)
    # ------------------------------------------------------------------

    def _prepare_execution(
        self,
        thread: Any,
        exec_ctx: "TurnExecutionContext",
        ctx_bundle: Any,
        normalizer: "ToolResultNormalizer | None",
        trace: "Trace",
        cancel_check: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        """Assemble context, build registry/tools and compile the LangGraph graph.

        Shared by both sync (_execute_graph) and streaming (_execute_graph_stream).
        `thread` is resolved by the caller (sync calls directly; streaming wraps the
        network-free DB call in asyncio.to_thread).
        `trace` 由调用方创建后传入，保证图内事件与最终结果使用同一个 trace_id
        （否则 trace_id 为空时两处各自 Trace.new() 会产生不一致的 id）。
        """
        ws_service = WorkingStateService()
        if normalizer is None:
            normalizer = ToolResultNormalizer(LiteLLMTokenCounter(), self._llm_client.default_model)

        assembled_ctx = getattr(ctx_bundle, "assembled_ctx", None) if ctx_bundle is not None else None
        if assembled_ctx is None:
            raise RuntimeError("execute_turn 必须通过 ContextAssembler 提供 assembled_ctx")

        chat_messages = assembled_ctx.messages
        initial_messages = self._dicts_to_langchain_messages(chat_messages)
        context_snapshot = assembled_ctx.snapshot

        langchain_llm = self._build_langchain_llm()
        # 工具面由 ContextAssembler 通过 runtime.turn_tool_surface 统一构建
        # （固定元工具 + 通知工具 + 本轮条件工具），Schema 与 Token 预算同源；
        # 图只消费这一份注册表，不再自行注册工具或拼装展示用 Schema。
        registry = getattr(assembled_ctx, "tool_registry", None)
        if registry is None:
            from aiive.runtime.turn_tool_surface import build_turn_tool_registry

            registry = build_turn_tool_registry(
                list(getattr(assembled_ctx, "agent_ctx", {}).get("open_questions") or []),
            )
        run_ctx_exec = RunContext(
            thread_id=thread.id,
            trace_id=trace.trace_id,
            source=exec_ctx.message_source.value,
            turn_id=exec_ctx.turn_id,
            turn_record_id=exec_ctx.turn_record_id,
            source_event_ids=[exec_ctx.request_event_id] if exec_ctx.request_event_id else [],
            user_timezone=self._user_timezone,
        )
        tools = build_langchain_tools(registry, run_context=run_ctx_exec)
        if not tools:
            logger.warning("[TRACE:graph] 工具列表为空，LLM 将无工具可用")
        llm_with_tools = langchain_llm.bind_tools(tools)

        compiled, _records_raw, pending_approvals = self._build_graph(
            llm_with_tools, tools, registry,
            trace_id=trace.trace_id, _thread_id=thread.id,
            _model=self._llm_client.default_model,
            normalizer=normalizer, ws_service=ws_service,
            thread_id=thread.id, turn_record_id=exec_ctx.turn_record_id,
            execution_id=exec_ctx.execution_id, turn_id=exec_ctx.turn_id,
            context_forget_revision=getattr(assembled_ctx, "forget_revision", None),
            cancel_check=cancel_check,
            task_terminal_wakeup=exec_ctx.task_terminal_wakeup,
            input_snapshot=context_snapshot,
            tools_schema=getattr(assembled_ctx, "tools_schema", None),
            input_limit=getattr(assembled_ctx, "hard_input_limit", None),
            bind_discovered=langchain_llm.bind_tools, run_context=run_ctx_exec,
        )
        return {
            "trace": trace,
            "ws_service": ws_service,
            "normalizer": normalizer,
            "initial_messages": initial_messages,
            "context_snapshot": context_snapshot,
            "registry": registry,
            "compiled": compiled,
            "_records_raw": _records_raw,
            "pending_approvals": pending_approvals,
            "run_ctx_exec": run_ctx_exec,
        }

    @staticmethod
    def _extract_reply(messages: "list[Any]") -> str:
        """Extract the final assistant reply from a list of graph messages.

        Prefer a tool-free AIMessage; fall back to any AIMessage with content.
        """
        reply = ""
        for m in reversed(messages):
            if isinstance(m, AIMessage) and m.content and not m.tool_calls:
                reply = str(m.content)
                break
        if not reply:
            for m in reversed(messages):
                if isinstance(m, AIMessage) and m.content:
                    reply = str(m.content)
                    break
        return reply

    def _classify_memory_signal(
        self, message: str, reply: str, trace_id: str, message_source: Any,
    ) -> "MemorySignalDecision":
        """Classify the memory extraction signal for this turn (LLM call).

        Sync callers invoke directly; streaming callers wrap in asyncio.to_thread
        to keep the network call off the event loop.
        """
        signal: MemorySignalDecision = MemorySignalDecision(
            action=MemorySignalAction.EXTRACT_ASYNC.value, confidence=0.5, reason="default",
        )
        try:
            signal = self._action_planner.classify_memory_signal(
                user_message=message, reply=reply, trace_id=trace_id,
            )
        except Exception:
            logger.warning(
                "记忆信号分类失败（已使用默认信号）: trace_id=%s", trace_id, exc_info=True,
            )
        signal.action = MemoryExtractionPolicy.resolve_action(
            signal.action, message, message_source,
        ).value
        return signal

    def _memory_signal_for_turn(
        self, message: str, reply: str, trace_id: str, message_source: Any,
        records: list[dict[str, Any]],
    ) -> "MemorySignalDecision":
        if any(record.get("name") == "remember_or_update" for record in records):
            return MemorySignalDecision(
                action=MemorySignalAction.SKIP.value, confidence=1.0,
                reason="explicit_memory_write_attempted",
            )
        if any(record.get("name") == "forget" for record in records):
            # Do not extract a fresh preference from the quoted fact being removed.
            return MemorySignalDecision(
                action=MemorySignalAction.SKIP.value, confidence=1.0, reason="explicit_forget_attempted",
            )
        return self._classify_memory_signal(message, reply, trace_id, message_source)

    def _assemble_agent_result(
        self,
        *,
        reply: str,
        graph_state_tool_records: "list[dict[str, Any]]",
        records_raw: "list[dict[str, Any]]",
        pending_approvals: "list[dict[str, Any]]",
        trace: "Trace",
        message: str,
        context_snapshot: "ContextSnapshotData",
        llm_usage: "LLMUsageStats",
        signal: "MemorySignalDecision",
        event_decisions: "list[dict[str, Any]] | None" = None,
        last_message: Any = None,
    ) -> "AgentGraphResult":
        """Assemble the final AgentGraphResult from the shared post-processing.

        Used by both _execute_graph and _execute_graph_stream so the tool-record
        conversion, blocked-record merge, approval cards and context snapshot
        building stay in one place. Reply extraction and memory-signal
        classification differ between the two paths and are handled by the caller.
        """
        # Graph state is the single source of truth for executed tool facts;
        # the closure-level records_raw additionally holds policy-blocked facts.
        tool_records = self._tool_records_from_state(graph_state_tool_records)
        state_calls = {(r.batch_index, r.tool_call_id) for r in tool_records}
        protocol_tool_records = [
            r for r in self._tool_records_from_state(records_raw) if r.protocol_only
            and (r.batch_index, r.tool_call_id) not in state_calls
        ]
        reply = self._merge_blocked_records(records_raw, tool_records, AssistantPrefix().feed(reply, final=True))

        if pending_approvals:
            for pa in pending_approvals:
                tc_name = str(pa.get("name", "") or "")
                tc_args = pa.get("args", {}) if isinstance(pa.get("args"), dict) else {}
                tool_records.append(ToolRecord(
                    tool_call_id=str(pa.get("id", "") or ""),
                    batch_index=int(pa.get("batch_index", 0)),
                    name=tc_name,
                    params=tc_args,
                    result={"ok": False, "result": "awaiting_approval"},
                    status="pending_approval",
                    order_index=len(tool_records),
                    provider_metadata=pa.get(PROVIDER_METADATA, {}),
                    assistant_content=pa.get("assistant_content", ""),
                    batch_position=int(pa.get("batch_position", 0)),
                    called_at=pa.get("called_at"),
                    resulted_at=pa.get("resulted_at"),
                ))
            if not reply and pending_approvals:
                tool_names = [str(pa.get("name", "")) for pa in pending_approvals]
                reply = f"需要你的确认来执行以下工具: {', '.join(tool_names)}"

        card_records = [
            ToolCallRecord(name=r.name, params=r.params, result=r.result, status=r.status,
                           trace_id=trace.trace_id, reason=r.reason, tool_call_id=r.tool_call_id)
            for r in tool_records
        ]
        action_cards = build_action_cards(card_records, pending_approvals=pending_approvals)
        pending_operations = build_pending_operations(card_records, pending_approvals=pending_approvals)

        post_items, post_full = self._build_post_context_items(reply, [
            {"name": r.name, "params": r.params, "result": r.result, "status": r.status, "trace_id": trace.trace_id}
            for r in tool_records
        ])
        result_snapshot = ContextSnapshotData(
            items=[*context_snapshot.items, *post_items],
            full_contents={**context_snapshot.full_contents, **post_full},
            selection_trace=context_snapshot.selection_trace,
            stable_prefix_hash=context_snapshot.stable_prefix_hash,
            injected_memory_ids=list(context_snapshot.injected_memory_ids),
            source_memory_ids=list(context_snapshot.source_memory_ids),
        )

        return AgentGraphResult(
            reply=reply, trace_id=trace.trace_id, user_message=message,
            tool_records=tool_records, action_cards=action_cards,
            pending_operations=pending_operations,
            pending_approvals=[
                {key: val for key, val in item.items()
                 if key not in (PROVIDER_METADATA, "assistant_content", "called_at", "resulted_at")}
                for item in pending_approvals
            ],
            context_snapshot=result_snapshot, memory_signal=signal,
            llm_usage=llm_usage,
            event_decisions=list(event_decisions or []),
            provider_metadata=assistant_metadata(last_message)
            if isinstance(last_message, AIMessage) and not last_message.tool_calls else {"provider": "aiive"},
            protocol_tool_records=protocol_tool_records,
        )

    # ------------------------------------------------------------------
    # Phase 0.5A: _execute_graph（LLM + 工具执行，无 DB 事件写入）
    # ------------------------------------------------------------------

    def _execute_graph(
        self, message: str, exec_ctx: TurnExecutionContext,
        ctx_bundle: Any = None,
        normalizer: "ToolResultNormalizer | None" = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> "AgentGraphResult":
        """Execute graph inference. Uses pre-assembled context from ContextAssembler."""
        thread_id = exec_ctx.thread_id
        trace_id = exec_ctx.trace_id
        message_source = exec_ctx.message_source
        trace = Trace(trace_id=trace_id) if trace_id else Trace.new()
        thread = self._thread_state.get_or_create_thread(thread_id)

        prep = self._prepare_execution(
            thread, exec_ctx, ctx_bundle, normalizer, trace=trace,
            cancel_check=cancel_check,
        )
        context_snapshot = prep["context_snapshot"]
        compiled = prep["compiled"]
        _records_raw = prep["_records_raw"]
        pending_approvals = prep["pending_approvals"]
        initial_messages = prep["initial_messages"]
        try:
            result = compiled.invoke({"messages": initial_messages, "tool_records": []}, config=AGENT_GRAPH_CONFIG)
        except TurnCancelled as cancelled:
            # 取消是主动收口，不是模型错误：交给 Turn 层标记 cancelled。
            cancelled.tool_records = self._tool_records_from_state(_records_raw)
            raise
        except Exception as error:
            normalized = _graph_failure(
                error, trace_id=trace.trace_id, model=self._llm_client.default_model,
                stream=False, partial_tools=len(_records_raw),
            )
            if _records_raw:
                raise GraphExecutionInterrupted(
                    error=normalized, trace_id=trace.trace_id, partial_reply="",
                    tool_records=self._tool_records_from_state(_records_raw),
                ) from error
            if normalized is error:
                raise
            raise normalized from error

        # ── 提取回复 ──
        all_messages = result["messages"][len(initial_messages):]
        llm_usage = self._collect_llm_usage(all_messages)
        reply = self._extract_reply(all_messages)
        if exec_ctx.task_terminal_wakeup and all_messages and isinstance(all_messages[-1], AIMessage):
            # A marker-only no_action is a valid empty final answer.
            reply = str(all_messages[-1].content or "") if not all_messages[-1].tool_calls else ""

        # 空回复且非审批挂起属于异常情况，记录告警以便定位根因
        # （LLM 空响应、工具绑定异常、streaming 兼容问题等）。
        if not reply and not pending_approvals:
            logger.warning(
                "[TRACE:graph] _execute_graph 返回空回复: trace_id=%s message=%s msgs_count=%d tool_record_count=%d",
                trace.trace_id,
                message[:100],
                len(all_messages),
                len(result.get("tool_records", [])),
            )

        signal = self._memory_signal_for_turn(
            message, reply, trace.trace_id, message_source, [*_records_raw, *pending_approvals],
        )
        return self._assemble_agent_result(
            reply=reply,
            graph_state_tool_records=result.get("tool_records", []),
            records_raw=_records_raw,
            pending_approvals=pending_approvals,
            trace=trace,
            message=message,
            context_snapshot=context_snapshot,
            llm_usage=llm_usage,
            signal=signal,
            event_decisions=result.get("event_decisions", []),
            last_message=all_messages[-1] if all_messages else None,
        )

    # ------------------------------------------------------------------
    # Phase 0.5B: _execute_graph_stream（流式 LLM + 工具执行）
    # ------------------------------------------------------------------

    async def _execute_graph_stream(
        self, message: str, exec_ctx: TurnExecutionContext,
        ctx_bundle: Any = None,
        normalizer: "ToolResultNormalizer | None" = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """流式执行图推理，逐渐产出 token / tool_call / tool_result 事件。

        最后一个事件固定为 {"type": "__graph_result__", "result": AgentGraphResult}。
        利用 LangGraph astream_events(v2) 实现 token 级真正流式传输。
        """
        thread_id = exec_ctx.thread_id
        trace_id = exec_ctx.trace_id
        message_source = exec_ctx.message_source
        trace = Trace(trace_id=trace_id) if trace_id else Trace.new()
        # 同步 DB 调用不得阻塞事件循环（与 Phase 1 to_thread 先例一致）
        thread = await asyncio.to_thread(self._thread_state.get_or_create_thread, thread_id)

        prep = self._prepare_execution(
            thread, exec_ctx, ctx_bundle, normalizer, trace=trace,
            cancel_check=cancel_check,
        )
        context_snapshot = prep["context_snapshot"]
        compiled = prep["compiled"]
        _records_raw = prep["_records_raw"]
        pending_approvals = prep["pending_approvals"]
        initial_messages = prep["initial_messages"]

        # ── 流式执行 ──
        accumulated: list[str] = []
        final_state: dict[str, Any] | None = None
        stream_matcher = _StreamToolCallMatcher()
        stream_params_by_id: dict[str, dict[str, Any]] = {}
        stream_batches_by_id: dict[str, dict[str, Any]] = {}
        completed_stream_records: list[ToolRecord] = []
        prefixes: dict[str, AssistantPrefix] = {}
        decision_filters: dict[str, _DecisionMarkerStreamFilter] = {}
        input_state: dict[str, Any] = {"messages": initial_messages, "tool_records": []}

        def _cancel_snapshot() -> list[ToolRecord]:
            """取消时的工具事实快照：已进 graph state 的 + 流式已完成的。"""
            state_records = self._tool_records_from_state(_records_raw)
            known_ids = {record.tool_call_id for record in state_records if record.tool_call_id}
            merged = [
                *state_records,
                *[
                    record for record in completed_stream_records
                    if not record.tool_call_id or record.tool_call_id not in known_ids
                ],
            ]
            for index, record in enumerate(merged):
                record.order_index = index
            return merged

        last_cancel_check = 0.0
        event_stream = compiled.astream_events(input_state, config=AGENT_GRAPH_CONFIG, version="v2")

        try:
            async for event in event_stream:
                if cancel_check is not None:
                    monotonic_now = time.monotonic()
                    if monotonic_now - last_cancel_check >= CANCEL_CHECK_INTERVAL_SECONDS:
                        last_cancel_check = monotonic_now
                        # 取消信号来自持久化字段（跨进程可见），同步 DB 查询
                        # 不得阻塞事件循环，因此丢到线程池。
                        if await asyncio.to_thread(cancel_check):
                            raise TurnCancelled(
                                trace_id=trace.trace_id,
                                partial_reply="".join(accumulated),
                                tool_records=_cancel_snapshot(),
                            )
                kind = event["event"]
                evt_name = event.get("name", "")
                run_id = str(event.get("run_id", "") or "")
                metadata = event.get("metadata", {})
                node = metadata.get("langgraph_node", "")

                if kind == "on_chain_start" and node == "tools":
                    tool_calls = event.get("data", {}).get("input", {}).get("messages", [])
                    if isinstance(tool_calls, list):
                        for stream_message in reversed(tool_calls):
                            if isinstance(stream_message, AIMessage) and stream_message.tool_calls:
                                stream_matcher.register_batch(stream_message.tool_calls)
                                batch = _tool_batch(stream_message, tool_calls)
                                stream_batches_by_id.update({
                                    str(call["id"]): {
                                        **batch, "batch_position": pos,
                                        "called_at": stream_message.response_metadata.get(_RECORDED_AT),
                                    }
                                    for pos, call in enumerate(stream_message.tool_calls)
                                })
                                break

                if kind == "on_chain_end" and not event.get("parent_ids"):
                    output = event.get("data", {}).get("output")
                    if isinstance(output, dict) and "messages" in output:
                        final_state = output

                if kind == "on_chat_model_start":
                    started = event.get("data", {}).get("input", {})
                    started_messages = (
                        started.get("messages", []) if isinstance(started, dict) else started
                    )
                    flattened = [
                        message
                        for batch in (started_messages if isinstance(started_messages, list) else [])
                        for message in (batch if isinstance(batch, list) else [batch])
                    ]
                    if any(
                        isinstance(message, SystemMessage)
                        and str(message.content or "").startswith(INTERNAL_CONTEXT_HEADER)
                        for message in flattened
                    ):
                        decision_filters[run_id] = _DecisionMarkerStreamFilter()

                if kind == "on_chat_model_end":
                    prefix = prefixes.pop(run_id, None)
                    tail = prefix.feed("", final=True) if prefix else ""
                    if run_id in decision_filters:
                        marker = decision_filters.pop(run_id)
                        tail = marker.feed(tail) + marker.flush()
                    if tail:
                        accumulated.append(tail)
                        yield {"type": "token", "text": tail}

                if kind == "on_chat_model_stream":
                    chunk = event["data"].get("chunk")
                    if chunk is not None and chunk.content:
                        text = prefixes.setdefault(run_id, AssistantPrefix()).feed(str(chunk.content))
                        marker_filter = decision_filters.get(run_id)
                        if marker_filter is not None:
                            text = marker_filter.feed(text)
                        if text:
                            accumulated.append(text)
                            yield {"type": "token", "text": text}

                elif kind == "on_tool_start" and node == "tools":
                    input_data = event["data"].get("input", {})
                    event_tool_call_id = ""
                    if isinstance(input_data, dict):
                        event_tool_call_id = str(
                            input_data.get("tool_call_id", "")
                            or input_data.get("id", "")
                            or ""
                        )
                        tool_params = input_data.get("args", input_data)
                    else:
                        tool_params = {}
                    if not isinstance(tool_params, dict):
                        tool_params = {}
                    tool_params = {
                        key: value for key, value in tool_params.items()
                        if key not in {"tool_call_id", "id"}
                    }
                    tool_call_id = stream_matcher.start(
                        run_id, evt_name, tool_params, event_tool_call_id,
                    )
                    if tool_call_id:
                        stream_params_by_id[tool_call_id] = tool_params
                    yield {
                        "type": "tool_call",
                        "tool_call_id": tool_call_id,
                        "name": evt_name,
                        "params": tool_params,
                    }

                elif kind == "on_tool_end" and node == "tools":
                    output: Any = event["data"].get("output", "")
                    first: Any = None
                    if isinstance(output, dict) and "messages" in output:
                        msgs = output.get("messages", [])
                        first = msgs[0] if msgs else None
                        content = str(first.content) if first and hasattr(first, "content") else str(first) if first else ""
                    elif isinstance(output, (list, tuple)):
                        first = output[0] if output else None
                        content = str(first.content) if first and hasattr(first, "content") else str(first) if first else ""
                    elif hasattr(output, "content"):
                        first = output
                        content = str(getattr(output, "content", ""))
                    else:
                        content = str(output)
                    receipt = parse_tool_execution_receipt(content)
                    result_status = receipt.status
                    # on_tool_end 携带的是规范化前的原始工具输出，可能达数百 KB：
                    # SSE 推送与中断事实持久化均须按内联上限截断（引用化版本
                    # 由 _tools_node 的 normalizer 负责写入正式事实源）。
                    if evt_name not in PAGED_TOOL_RESULTS:
                        content = _bound_stream_tool_content(content, normalizer)
                    tool_call_id = ""
                    if first is not None and hasattr(first, "tool_call_id"):
                        tool_call_id = str(getattr(first, "tool_call_id", "") or "")
                    tool_call_id = stream_matcher.finish(run_id, tool_call_id)
                    batch = stream_batches_by_id.get(tool_call_id, {})
                    result_time = first.response_metadata.get(_RECORDED_AT) if isinstance(first, ToolMessage) else None
                    completed_stream_records.append(ToolRecord(
                        tool_call_id=tool_call_id,
                        batch_index=batch.get("batch_index", 0),
                        provider_metadata=batch.get(PROVIDER_METADATA, {}),
                        assistant_content=batch.get("assistant_content", ""),
                        batch_position=batch.get("batch_position", 0),
                        called_at=batch.get("called_at"),
                        resulted_at=result_time or datetime.now(timezone.utc),
                        name=evt_name,
                        params=stream_params_by_id.get(tool_call_id, {}),
                        result={
                            "ok": receipt.ok,
                            "result": content,
                            "operation_id": receipt.operation_id,
                            "execution_status": receipt.execution_status,
                            "error_type": receipt.error_type,
                        },
                        status=result_status,
                        observation=summarize_tool_receipt(receipt),
                        order_index=len(completed_stream_records),
                    ))
                    yield {
                        "type": "tool_result",
                        "tool_call_id": tool_call_id,
                        "name": evt_name,
                        "result": content,
                        "status": result_status,
                    }
        except TurnCancelled:
            # 取消是主动收口，不是异常：保留已确认工具事实并原样向上传递。
            raise
        except Exception as error:
            state_records = self._tool_records_from_state(_records_raw)
            known_ids = {record.tool_call_id for record in state_records if record.tool_call_id}
            partial_records = [
                *state_records,
                *[
                    record for record in completed_stream_records
                    if not record.tool_call_id or record.tool_call_id not in known_ids
                ],
            ]
            for index, record in enumerate(partial_records):
                record.order_index = index
            normalized = _graph_failure(
                error, trace_id=trace.trace_id, model=self._llm_client.default_model,
                stream=True, partial_tools=len(partial_records),
            )
            raise GraphExecutionInterrupted(
                error=normalized,
                trace_id=trace.trace_id,
                partial_reply="".join(accumulated),
                tool_records=partial_records,
            ) from error
        finally:
            # 取消/异常退出时显式关闭事件流，把停止信号传播到 LangGraph 内部，
            # 停止后续 LLM 调用与工具节点（不能只依赖 GC 回收临时生成器）。
            closer = getattr(event_stream, "aclose", None)
            if closer is not None:
                try:
                    await closer()
                except Exception:
                    logger.debug("关闭 LangGraph 事件流时出现非致命异常", exc_info=True)

        reply = "".join(accumulated)
        final_messages: list[Any] = []
        if final_state is not None:
            final_messages = final_state.get("messages", [])[len(initial_messages):]
            for final_message in reversed(final_messages):
                if isinstance(final_message, AIMessage) and final_message.content and not final_message.tool_calls:
                    reply = str(final_message.content)
                    break

        # ── Graph state 是正常完成后的唯一事实源 ──
        state_records = final_state.get("tool_records", []) if final_state is not None else _records_raw
        graph_state_tool_records = [r for r in state_records if r.get("status") != "blocked"]

        signal = await asyncio.to_thread(
            self._memory_signal_for_turn, message, reply, trace.trace_id, message_source,
            [*_records_raw, *pending_approvals],
        )

        if not reply and not pending_approvals and not _records_raw:
            logger.warning(
                "[TRACE:graph] _execute_graph_stream 返回空回复: trace_id=%s message=%s",
                trace.trace_id, message[:100],
            )

        result = self._assemble_agent_result(
            reply=reply,
            graph_state_tool_records=graph_state_tool_records,
            records_raw=_records_raw,
            pending_approvals=pending_approvals,
            trace=trace,
            message=message,
            context_snapshot=context_snapshot,
            llm_usage=self._collect_llm_usage(final_messages),
            signal=signal,
            event_decisions=(
                final_state.get("event_decisions", []) if final_state is not None else []
            ),
            last_message=final_messages[-1] if final_messages else None,
        )
        yield {"type": "__graph_result__", "result": result}

    @staticmethod
    def _merge_blocked_records(
        records_raw: list[dict[str, Any]],
        tool_records: list["ToolRecord"],
        reply: str,
    ) -> str:
        """将 policy BLOCK 记录合并进 tool_records，并在无回复时给出如实说明。

        BLOCK 时 tools 节点未执行，被阻止的调用只存在于共享 records_raw 中
        （状态为 blocked），需在此并入结果，产出 tool_blocked 卡片而非
        伪装成 empty_llm_response。返回（可能被替换的）回复文本。
        """
        blocked_raw = [r for r in records_raw if r.get("status") == "blocked" and not r.get("protocol_only")]
        for r in blocked_raw:
            tool_records.append(ToolRecord(
                tool_call_id=str(r.get("tool_call_id", "") or ""),
                batch_index=int(r.get("batch_index", 0) or 0),
                name=str(r.get("name", "") or ""),
                params=r.get("params", {}) if isinstance(r.get("params"), dict) else {},
                result=r.get("result", {"ok": False, "result": "blocked"}),
                status="blocked",
                order_index=len(tool_records),
                reason=str(r.get("reason", "") or ""),
                provider_metadata=r.get(PROVIDER_METADATA, {}),
                assistant_content=r.get("assistant_content", ""),
                batch_position=int(r.get("batch_position", 0)),
                called_at=r.get("called_at"),
                resulted_at=r.get("resulted_at"),
            ))
        if not reply and blocked_raw:
            names = ", ".join(sorted({str(r.get("name", "") or "") for r in blocked_raw}))
            reply = f"工具调用被策略阻止（工具未注册）: {names}。请检查工具配置后重试。"
        return reply

    @staticmethod
    def _tool_records_from_state(records: list[dict[str, Any]]) -> list["ToolRecord"]:
        """将 Graph state 中的工具事实转换为统一 ToolRecord。"""
        return [
            ToolRecord(
                tool_call_id=str(record.get("tool_call_id", "") or ""),
                batch_index=int(record.get("batch_index", 0) or 0),
                name=str(record.get("name", "") or ""),
                params=record.get("params", {}) if isinstance(record.get("params"), dict) else {},
                result=record.get("result", {"ok": False, "result": ""}),
                status=str(record.get("status", "completed") or "completed"),
                order_index=index,
                reason=str(record.get("reason", "") or ""),
                provider_metadata=record.get(PROVIDER_METADATA, {}),
                assistant_content=record.get("assistant_content", ""),
                observation=record.get("observation") or {},
                read_only=record.get("read_only"),
                protocol_only=bool(record.get("protocol_only")),
                batch_position=int(record.get("batch_position", 0)),
                called_at=record.get("called_at"),
                resulted_at=record.get("resulted_at"),
            )
            for index, record in enumerate(records)
        ]

    # ------------------------------------------------------------------
    # 历史重建：从结构化事件重建 LangChain 消息序列
    # ------------------------------------------------------------------

    @staticmethod
    def _dicts_to_langchain_messages(chat_messages: list[dict[str, Any]]) -> list[BaseMessage]:
        """Convert assembled chat dicts to LangChain messages."""
        result: list[BaseMessage] = []
        for m in chat_messages:
            role = m.get("role", "")
            content = m.get("content", "")
            tool_calls = m.get("tool_calls")
            if role == "system":
                result.append(SystemMessage(content=content))
            elif role == "user":
                result.append(HumanMessage(content=content))
            elif role == "assistant":
                result.append(AIMessage(content=content, tool_calls=[
                    normalize_tool_call(tc) for tc in tool_calls or []
                ], **assistant_message_kwargs(m.get(PROVIDER_METADATA) or {})))
            elif role == "tool":
                normalized = normalize_tool_result(m)
                result.append(ToolMessage(
                    content=content,
                    tool_call_id=normalized["id"],
                    name=normalized["name"],
                ))
        return result
