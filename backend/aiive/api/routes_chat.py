"""
API路由模块：聊天接口
- 提供同步和流式聊天的 REST API 接口
- 支持 Server-Sent Events (SSE) 流式响应
- Phase 1: ContextAssembler-hard-gate via TurnExecutionService
"""
import json
import logging
from typing import ClassVar, NoReturn

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from aiive.core.llm_client import LLMClient, LLMClientError, default_llm_client
from aiive.runtime.action_cards import ChatResponse
from aiive.runtime.context_assembler import ContextBudgetExceededError
from aiive.runtime.turn_execution import TurnExecutionService, TurnConflictError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api")


def _chat_failure_message(message: str, trace_id: object, partial_tools: object = None) -> str:
    if partial_tools:
        message += "。已保留工具记录，请先核对结果，避免重复操作"
    return f"{message}（追踪号 {trace_id[:8]}）" if isinstance(trace_id, str) and trace_id else message


def _llm_error_payload(error: LLMClientError) -> dict[str, object]:
    """构建同步与 SSE 共用的安全 LLM 错误结构。"""
    return {
        "code": error.code,
        "message": _chat_failure_message(str(error), error.trace_id),
        "retryable": error.retryable,
        "trace_id": error.trace_id,
        "retry_after_seconds": error.retry_after_seconds,
    }


def _raise_llm_http_error(error: LLMClientError) -> NoReturn:
    """将 LLM 错误转换为稳定的 HTTP 状态和响应体。"""
    raise HTTPException(
        status_code=error.status_code or 503,
        detail=_llm_error_payload(error),
    )


def _http_status(value: object, default: int = 500) -> int:
    """把不可信的运行时状态安全收敛到合法 HTTP 错误码。"""
    if isinstance(value, bool):
        return default
    try:
        status = int(value) if isinstance(value, (int, str)) else default
    except ValueError:
        return default
    # 额外允许 202：忙状态沿用既有「已受理但未执行」契约，不是 5xx 错误；
    # 其余非 4xx/5xx（如 399）仍回落到 500，保持既有错误契约。
    return status if 400 <= status <= 599 or status == 202 else default


def _chat_error_payload(result: dict[str, object]) -> dict[str, object]:
    """将 TurnExecution 错误统一转换为同步与 SSE 共用契约。"""
    code = str(result.get("error", "internal_error"))
    payload: dict[str, object] = {
        "code": code,
        "message": result.get("message") or code,
        "retryable": bool(result.get("retryable", False)),
        "trace_id": result.get("trace_id"),
        "retry_after_seconds": result.get("retry_after_seconds"),
        "status": _http_status(result.get("_status", 500)),
    }
    for key in (
        "safe_tokens", "context_window", "hard_input_limit",
        "partition_reports", "partial_tool_records", "draft_recoverable",
    ):
        if key in result:
            payload[key] = result.get(key)
    if code.startswith("llm_") or code in {"agent_execution_failed", "context_budget_exceeded"}:
        payload["message"] = _chat_failure_message(
            str(payload["message"]), payload["trace_id"], payload.get("partial_tool_records"),
        )
    return payload


def _raise_chat_result_error(result: dict[str, object]) -> NoReturn:
    """将同步 TurnExecution 错误转换为稳定 HTTP 响应。"""
    payload = _chat_error_payload(result)
    raise HTTPException(status_code=_http_status(payload["status"]), detail=payload)


def _raise_turn_conflict_error(error: TurnConflictError) -> NoReturn:
    """将 TurnConflictError 转换为与 SSE error payload 相同的结构化 detail。"""
    message = str(error)
    status = 202 if message == "turn_in_progress" else 409
    raise HTTPException(status_code=status, detail={
        "code": message,
        "message": message,
        "retryable": message == "turn_in_progress",
        "trace_id": None,
        "retry_after_seconds": None,
        "status": status,
    })


class ChatRequest(BaseModel):
    """聊天请求体；消息来源只能由服务端路由确定。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    message: str = Field(..., min_length=1)
    thread_id: str | None = None
    turn_id: str | None = None
    attachment_ids: list[str] = Field(default_factory=list, max_length=5)
    timezone: str | None = Field(default=None, max_length=100)


class SystemChatRequest(BaseModel):
    """系统指令请求；来源固定由该服务端端点赋值。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    message: str = Field(..., min_length=1)
    thread_id: str


def _user_turn_service(client: LLMClient, request: ChatRequest) -> TurnExecutionService:
    return TurnExecutionService(
        client, message_source="user", attachment_ids=request.attachment_ids, device_timezone=request.timezone,
    )



@router.post("/chat", response_model=ChatResponse)
def chat(request: ChatRequest) -> ChatResponse:
    """同步聊天接口，通过 TurnExecutionService 执行。"""
    client = default_llm_client()
    service = _user_turn_service(client, request)
    try:
        result = service.execute_turn(
            message=request.message,
            thread_id=request.thread_id,
            turn_id=request.turn_id,
        )
    except LLMClientError as error:
        _raise_llm_http_error(error)
    except TurnConflictError as e:
        _raise_turn_conflict_error(e)
    if result.get("error"):
        _raise_chat_result_error(result)
    return ChatResponse.model_validate(result)


@router.post("/chat/system", response_model=ChatResponse)
def chat_system(request: SystemChatRequest) -> ChatResponse:
    """系统指令聊天：通过 TurnExecutionService 统一入口。Phase 1: source='system_command'。"""
    client = default_llm_client()
    import hashlib, json as _json
    operation_id = hashlib.sha256(
        _json.dumps({"source": "system_command", "thread_id": request.thread_id, "message": request.message}, sort_keys=True).encode()
    ).hexdigest()
    # 废除 turn_id 前缀命名约定：消息来源改由 TurnRecord.source 结构化承载。
    turn_id = operation_id[:32]

    service = TurnExecutionService(client, message_source="system_command")
    try:
        result = service.execute_turn(
            message=request.message,
            thread_id=request.thread_id,
            turn_id=turn_id,
        )
    except LLMClientError as error:
        _raise_llm_http_error(error)
    except TurnConflictError as e:
        _raise_turn_conflict_error(e)
    if result.get("error"):
        _raise_chat_result_error(result)
    return ChatResponse.model_validate(result)


@router.post("/chat/stream")
async def chat_stream(request: ChatRequest):
    """流式聊天接口，通过 TurnExecutionService 执行。"""
    client = default_llm_client()
    service = _user_turn_service(client, request)

    async def generate():
        try:
            result = {"reply": "", "thread_id": "", "trace_id": "", "action_cards": [], "tool_calls": [], "tool_results": []}
            async for event in service.execute_turn_stream(
                message=request.message,
                thread_id=request.thread_id,
                turn_id=request.turn_id,
            ):
                if event.get("type") == "error":
                    error_payload = _chat_error_payload(event)
                    yield f"event: error\ndata: {json.dumps(error_payload, ensure_ascii=False)}\n\n"
                    return
                if event.get("type") == "started":
                    yield f"event: started\ndata: {json.dumps({'thread_id': event.get('thread_id', ''), 'turn_id': event.get('turn_id', ''), 'turn_record_id': event.get('turn_record_id', ''), 'trace_id': event.get('trace_id', '')}, ensure_ascii=False)}\n\n"
                elif event.get("type") == "cancelled":
                    # 取消已由服务端收口（标记 cancelled、丢弃用户消息、释放锁）。
                    # 客户端据此清理本地乐观消息并从服务器历史恢复。
                    yield f"event: cancelled\ndata: {json.dumps({'thread_id': event.get('thread_id', ''), 'turn_id': event.get('turn_id', ''), 'turn_record_id': event.get('turn_record_id', ''), 'reason': event.get('reason', 'user_interrupt')}, ensure_ascii=False)}\n\n"
                    return
                elif event.get("type") == "token":
                    yield f"event: token\ndata: {json.dumps({'text': event.get('text', '')}, ensure_ascii=False)}\n\n"
                elif event.get("type") == "tool_call":
                    yield f"event: tool_call\ndata: {json.dumps({'tool_call_id': event.get('tool_call_id', ''), 'name': event.get('name', ''), 'params': event.get('params', {})}, ensure_ascii=False)}\n\n"
                elif event.get("type") == "tool_result":
                    yield f"event: tool_result\ndata: {json.dumps({'tool_call_id': event.get('tool_call_id', ''), 'name': event.get('name', ''), 'result': event.get('result', ''), 'status': event.get('status', 'completed')}, ensure_ascii=False)}\n\n"
                elif event.get("type") == "done":
                    result = event
            response = ChatResponse.model_validate({
                "reply": result.get("reply", ""),
                "event_id": result.get("event_id", ""),
                "thread_id": result.get("thread_id", ""),
                "trace_id": result.get("trace_id", ""),
                "action_cards": result.get("action_cards", []),
                "pending_operations": result.get("pending_operations", []),
                "tool_calls": result.get("tool_calls", []),
                "tool_results": result.get("tool_results", []),
                "parse_errors": result.get("parse_errors", []),
                # 透传降级标记（如 empty_llm_response），避免前端误判为正常回复
                "error": result.get("error"),
            })
            yield f"event: done\ndata: {response.model_dump_json(exclude_none=True)}\n\n"
        except HTTPException as error:
            yield f"event: error\ndata: {json.dumps({'code': 'attachment_error', 'message': str(error.detail), 'status': error.status_code, 'retryable': False}, ensure_ascii=False)}\n\n"
        except TurnConflictError as error:
            message = str(error)
            payload = {"code": message, "message": message,
                       "retryable": message == "turn_in_progress",
                       "trace_id": None, "retry_after_seconds": None,
                       "status": 409 if message != "turn_in_progress" else 202}
            yield f"event: error\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        except ContextBudgetExceededError as error:
            payload = {"code": "context_budget_exceeded", "message": "上下文超过模型安全预算",
                       "retryable": False, "trace_id": None, "retry_after_seconds": None,
                       "status": 413, "safe_tokens": error.safe_tokens,
                       "context_window": error.context_window}
            yield f"event: error\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        except LLMClientError as error:
            payload = _llm_error_payload(error)
            payload["status"] = error.status_code or 503
            yield f"event: error\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
        except Exception:
            logger.exception("流式聊天生成异常: thread_id=%s", request.thread_id)
            payload = {"code": "internal_error", "message": "聊天请求处理失败",
                       "retryable": True, "trace_id": None,
                       "retry_after_seconds": None, "status": 500}
            yield f"event: error\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
