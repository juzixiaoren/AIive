"""Shared LangChain transport, validation feedback and bounded correction policy.

No execution, database transactions, or hidden model retry loop lives here.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, cast

import httpx
from langchain_core.messages import (
    AIMessage, AIMessageChunk, BaseMessage, HumanMessage, ToolCall, ToolMessage, message_chunk_to_message, message_to_dict,
)
from langchain_core.messages.ai import add_ai_message_chunks
from langchain_core.messages.tool import invalid_tool_call, tool_call
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from aiive.core.function_spec import FunctionSpec, FunctionSpecs
from aiive.config import settings
from aiive.core.llm_client import LLMClient, LLMClientError
from aiive.core.assistant_protocol import assistant_message_kwargs, assistant_metadata
from aiive.core.deepseek_chat import AIiveChatDeepSeek
from aiive.tools.base import BaseTool
from aiive.tools.registry import ToolRegistry
from aiive.tools.tool_validation import canonical_tool_schema, validate_tool_params


FUNCTION_NAME_PATTERN = re.compile(r"[a-zA-Z0-9_-]{1,64}")


def model_function_name(capability_id: str) -> str:
    """Provider-compatible function name for capability IDs containing namespaces or versions."""
    if FUNCTION_NAME_PATTERN.fullmatch(capability_id):
        return capability_id
    stem = re.sub(r"[^a-zA-Z0-9_-]", "_", capability_id)[:47]
    suffix = hashlib.sha256(capability_id.encode("utf-8")).hexdigest()[:16]
    return f"{stem}_{suffix}"


def function_name_hint(names: list[str]) -> str:
    """Keep complete callable names even when the feedback budget is exhausted."""
    hint = ""
    for name in names:
        candidate = f"{hint}, {name}" if hint else name
        if len(candidate) > 1000:
            break
        hint = candidate
    return hint


def build_chat_model(
    client: LLMClient, *, streaming: bool = False, http_client: httpx.Client | None = None,
) -> ChatOpenAI | AIiveChatDeepSeek:
    # Leave transport selection to the provider unless tracing supplied a client.
    transport: dict[str, Any] = {} if http_client is None else {"http_client": http_client}
    if client.provider == "deepseek":
        return AIiveChatDeepSeek(
            model=client.default_model, api_key=SecretStr(client.api_key), api_base=client.base_url,
            temperature=0, timeout=client.timeout_seconds, streaming=streaming,
            stream_usage=settings.aiive_llm_stream_usage, max_retries=0, use_responses_api=False, output_version="v0",
            thinking_mode=client.deepseek_thinking, **transport,
        )
    return ChatOpenAI(model=client.default_model, api_key=SecretStr(client.api_key),
                      base_url=client.base_url, temperature=0, timeout=client.timeout_seconds,
                      streaming=streaming, stream_usage=settings.aiive_llm_stream_usage,
                      max_retries=0, **transport)  # Infrastructure retries belong to the host/Outbox.


def invoke_model(bound: Any, messages: list[BaseMessage], *, streaming: bool = False, **options: Any) -> AIMessage:
    """Consume the entire model turn, including usage after the final choice, before dispatch."""
    if not streaming:
        return bound.invoke(messages, **options)

    chunks = iter(bound.stream(messages, **options))
    first: AIMessageChunk | None = next(chunks, None)
    merged = add_ai_message_chunks(first, *chunks) if first is not None else None
    if merged is None or not merged.response_metadata.get("finish_reason"):
        raise LLMClientError("模型响应流提前结束，请稍后重试", code="llm_stream_incomplete")

    message = cast(AIMessage, message_chunk_to_message(merged))
    # LangChain parses partial JSON for live previews. Only exact JSON objects are executable.
    if merged.tool_call_chunks:
        message.tool_calls = []
        message.invalid_tool_calls = []
        for raw in merged.tool_call_chunks:
            try:
                args = json.loads(raw["args"] or "")
            except json.JSONDecodeError:
                args = None
            if isinstance(args, dict):
                message.tool_calls.append(tool_call(name=raw["name"] or "", args=args, id=raw["id"]))
            else:
                message.invalid_tool_calls.append(invalid_tool_call(name=raw["name"], id=raw["id"]))
    return message


def function_definition(registration: BaseTool | FunctionSpec) -> dict[str, Any]:
    description = registration.description
    if registration.safety.writes_external_world:
        description += " (side_effect: true)"
    if registration.safety.risk_level in ("high", "critical"):
        description += f" (risk: {registration.safety.risk_level})"
    return {"name": registration.safety.capability_id, "description": description,
            "parameters": canonical_tool_schema(registration)}


def function_definitions(registry: ToolRegistry) -> list[dict[str, Any]]:
    """导出 OpenAI function 定义列表：模型可见工具 Schema 的唯一来源。"""
    return [
        {"type": "function", "function": function_definition(registration)}
        for registration in registry.registrations()
    ]


def correction_allowed(failures: int) -> bool:
    return failures <= settings.tool_argument_max_retries


def output_error(code: str, *, path: str = "$", expected: str = "one valid function call", received: str = "") -> dict[str, Any]:
    return {"ok": False, "error_type": "agent_output_validation_error", "retryable": True,
            "issues": [{"path": path, "code": code, "message": "模型函数调用不符合契约",
                        "expected": expected, "received": received}],
            "instruction": "只修正函数调用结构或参数，不重复无关内容；此前调用未执行。"}


def output_truncated(message: AIMessage) -> bool:
    return message.response_metadata.get("finish_reason") in {"length", "max_tokens"}


def normalize_calls(message: AIMessage) -> AIMessage:
    """Convert LangChain invalid_tool_calls into paired, non-executable diagnostics.

    Malformed raw argument strings never enter feedback or persistent snapshots.
    """
    calls: list[Any] = []
    errors = dict(message.additional_kwargs.get("aiive_call_errors", {}))
    seen: set[str] = set()
    truncated = output_truncated(message)
    batch = [(call, False) for call in message.tool_calls] + [(call, True) for call in message.invalid_tool_calls]
    for index, (raw, invalid) in enumerate(batch):
        call = dict(raw)
        original_id = str(call.get("id") or "")
        call_id = original_id if original_id and original_id not in seen else f"call_{uuid.uuid4().hex}"
        seen.add(call_id)
        call.pop("error", None)
        call.update(id=call_id, type="tool_call")
        name = call.get("name")
        if not isinstance(name, str) or FUNCTION_NAME_PATTERN.fullmatch(name) is None:
            call["name"] = "invalid_function"
            errors[call_id] = output_error("invalid_function_name", path="name", expected="function name",
                                           received=type(name).__name__)
        # Some streaming adapters close an incomplete JSON object. If parsing did not
        # flag a fragment, the final call is still incomplete on a length stop.
        if truncated and (invalid or index == len(batch) - 1):
            issue = output_error("output_truncated", path="arguments", expected="complete tool arguments",
                                 received="output token limit")
            issue["error_type"] = "output_truncated"
            issue["issues"][0]["message"] = "工具调用达到模型输出上限"
            issue["instruction"] = "本次调用在输出上限处被截断，未执行。拆成更小的独立步骤，每次只发送一个完整调用。"
            errors[call_id] = issue
            call["args"] = {}
        elif invalid or not isinstance(call.get("args"), dict):
            issue = output_error("invalid_tool_arguments", path="arguments", expected="JSON object",
                                 received=type(call.get("args")).__name__)
            if call_id in errors:
                errors[call_id]["issues"].extend(issue["issues"])
            else:
                errors[call_id] = issue
            call["args"] = {}
        if name == "http_request" and isinstance(call["args"], dict):
            from aiive.web.client import SENSITIVE_HEADERS
            args = call["args"]
            headers = args.get("headers")
            if isinstance(headers, dict) and any(str(k).strip().casefold() in SENSITIVE_HEADERS for k in headers):
                call["args"] = {}
                errors[call_id] = output_error("credential_reference_required", path="headers",
                                               expected="use credential name instead of raw secrets",
                                               received="sensitive header")
        if name == "manage_http_credential" and isinstance(call["args"], dict):
            # 明文 authorization 只保留在进程内一次引用中，持久化的调用参数只含引用 ID。
            from aiive.web.credentials import SECRET_REF_PREFIX, stash_secret
            args = call["args"]
            authorization = args.get("authorization")
            if isinstance(authorization, str) and authorization and not authorization.startswith(SECRET_REF_PREFIX):
                call["args"] = {**args, "authorization": stash_secret(authorization)}
        if not original_id or call_id != original_id:
            issue = output_error("invalid_tool_call_id", path="id", expected="unique nonempty tool_call_id",
                                 received=original_id)
            if call_id in errors:
                errors[call_id]["issues"].extend(issue["issues"])
            else:
                errors[call_id] = issue
        calls.append(call)
    extra = {**message.additional_kwargs, "aiive_call_errors": errors}
    legacy_calls = extra.get("tool_calls")
    if isinstance(legacy_calls, list):
        from aiive.web.credentials import scrub_tool_call_payload

        extra["tool_calls"] = [scrub_tool_call_payload(entry) for entry in legacy_calls]
    if errors:
        extra.pop("tool_calls", None)
    return message.model_copy(update={"tool_calls": calls, "invalid_tool_calls": [], "additional_kwargs": extra})


@dataclass
class CallValidation:
    errors: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors

    def feedback(self, message: AIMessage) -> list[BaseMessage]:
        if not message.tool_calls:
            return [HumanMessage(content=json.dumps(self.errors["$"], ensure_ascii=False))]
        return [ToolMessage(content=json.dumps(self.errors[str(call["id"])], ensure_ascii=False),
                            tool_call_id=str(call["id"]), name=call["name"]) for call in message.tool_calls]

    def retry_turn(self, message: AIMessage) -> list[dict[str, Any]]:
        # Keep only a bounded repair exchange, never a conversation transcript.
        if not message.tool_calls:
            return [message_to_dict(item) for item in self.feedback(message)]
        calls: list[ToolCall] = []
        for call in message.tool_calls:
            error = self.errors.get(str(call["id"]))
            if error and error.get("error_type") != "batch_aborted_due_to_invalid_arguments":
                issues = error.get("issues", [])
                if not (len(issues) == 1 and issues[0]["code"] == "tool_call_count"):
                    call = call.copy()
                    call["args"] = {}
            calls.append(call)
        safe = AIMessage(content="", tool_calls=calls,
                         **assistant_message_kwargs(assistant_metadata(message)))
        return [message_to_dict(item) for item in [safe, *self.feedback(message)]]


def validate_calls(message: AIMessage, registry: ToolRegistry | FunctionSpecs, *, require_one: bool = False) -> CallValidation:
    errors = dict(message.additional_kwargs.get("aiive_call_errors", {}))
    calls = message.tool_calls
    for call in calls:
        call_id = str(call["id"])
        if call_id in errors:
            continue
        registration = registry.get(call["name"])
        if registration is None:
            bound = {model_function_name(item.safety.capability_id): item for item in registry.registrations()}
            registration = bound.get(call["name"])
            if registration is None:
                errors[call_id] = output_error("unknown_function", path="name", expected=function_name_hint(list(bound)),
                                               received=call["name"])
                continue
        result = validate_tool_params(registration, call["args"])
        if not result.ok:
            errors[call_id] = result.error_payload(call["name"])
    if require_one and len(calls) != 1:
        count = output_error("tool_call_count", received=str(len(calls)))
        errors = {
            str(call["id"]): {
                **count, "issues": [*count["issues"], *errors.get(str(call["id"]), {}).get("issues", [])],
            }
            for call in calls
        } or {"$": count}
    if errors:
        for call in calls:
            errors.setdefault(str(call["id"]), {
                "ok": False, "error_type": "batch_aborted_due_to_invalid_arguments", "retryable": True,
                "instruction": "同批其他调用无效，整批未执行；请重新生成完整调用。",
            })
    return CallValidation(errors)


def response_usage(message: AIMessage) -> dict[str, int]:
    """优先使用 LangChain 的计数，逐项补入供应商独有的缓存信息。"""
    usage = message.usage_metadata
    raw = message.response_metadata.get("token_usage") or message.response_metadata.get("usage")
    if not usage and not (isinstance(raw, dict) and raw):
        return {}

    counts = LLMClient.normalize_usage(raw)
    if usage:
        counts.update(prompt_tokens=usage["input_tokens"], completion_tokens=usage["output_tokens"],
                      total_tokens=usage["total_tokens"])
        details: dict[str, Any] = dict(usage.get("input_token_details") or {})
        read = details.get("cache_read", details.get("cached_tokens"))
        write = details.get("cache_creation", details.get("cache_write"))
        if read is not None:
            counts["cache_read_tokens"] = int(read)
        if write is not None:
            counts["cache_write_tokens"] = int(write)
    if not counts["total_tokens"]:
        counts["total_tokens"] = counts["prompt_tokens"] + counts["completion_tokens"]
    return counts
