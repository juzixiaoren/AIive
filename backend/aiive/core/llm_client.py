"""
模块功能说明：
- LLM 客户端模块，封装与 OpenAI 兼容的大模型 API 的通信
- 提供同步聊天（chat）调用
- 包含 LLMClient（生产客户端）、FakeLLMClient（测试替身）和 LLMResponse（响应模型）
- 通过 default_llm_client() 工厂函数从项目配置创建统一的客户端实例
"""
import logging
import re
import time
import uuid
from dataclasses import dataclass

logger = logging.getLogger(__name__)
from collections.abc import Sequence
from typing import Any, Literal, override
from urllib.parse import urlsplit

import httpx


@dataclass
class LLMResponse:
    """LLM 响应数据类，封装一次 API 调用的完整结果。

    属性:
        content: LLM 返回的文本内容
        model: 实际使用的模型名称
        latency_ms: 调用延迟（毫秒）
        usage: token 用量信息（prompt_tokens, completion_tokens, total_tokens）
        raw_preview: 原始响应的前 2000 字符预览
        trace_id: 追踪 ID，用于日志关联
    """
    content: str
    model: str
    latency_ms: float
    usage: dict[str, int]
    raw_preview: str
    trace_id: str
    finish_reason: str = ""


class LLMClientError(Exception):
    """LLM 客户端异常，携带稳定错误码、重试语义和追踪 ID。"""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        trace_id: str | None = None,
        code: str = "llm_unavailable",
        retryable: bool = True,
        retry_after_seconds: int | None = None,
    ):
        super().__init__(message)
        self.status_code: int | None = status_code
        self.trace_id: str | None = trace_id
        self.code: str = code
        self.retryable: bool = retryable
        self.retry_after_seconds: int | None = retry_after_seconds


_CONTEXT_CAPACITY_CODES = frozenset({
    "context_length_exceeded",
    "context_window_exceeded",
    "maximum_context_length_exceeded",
    "context_size_exceeded",
})
_CONTEXT_CAPACITY_PATTERNS = (
    re.compile(r"maximum context (?:length|window)", re.IGNORECASE),
    re.compile(r"context (?:length|window|size) exceed", re.IGNORECASE),
    re.compile(r"exceeds? the .{0,40}context (?:length|window|size)", re.IGNORECASE),
    re.compile(r"token count exceeds", re.IGNORECASE),
)


def _looks_like_context_capacity(text: str) -> bool:
    return any(pattern.search(text) for pattern in _CONTEXT_CAPACITY_PATTERNS)


def context_capacity_code(payload: Any) -> str | None:
    """只在结构化字段或明确文案中识别上下文容量超限，不猜测普通 400。"""
    if isinstance(payload, str):
        return "llm_context_window_exceeded" if _looks_like_context_capacity(payload) else None
    if not isinstance(payload, dict):
        return None
    for key in ("code", "type", "error_code", "error_type"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip().casefold() in _CONTEXT_CAPACITY_CODES:
            return "llm_context_window_exceeded"
    message = payload.get("message")
    if isinstance(message, str) and _looks_like_context_capacity(message):
        return "llm_context_window_exceeded"
    for key in ("error", "body"):
        nested = payload.get(key)
        if isinstance(nested, (dict, str)) and (code := context_capacity_code(nested)):
            return code
    return None


def _context_capacity_from_response(response: Any) -> str | None:
    if response is None:
        return None
    text = getattr(response, "text", "") or ""
    payload: Any = text
    try:
        payload = response.json()
    except (ValueError, TypeError, AttributeError):
        pass
    body = getattr(response, "body", None)
    return context_capacity_code(payload) or context_capacity_code(body) or context_capacity_code(text)


def _context_capacity_error(error: Exception) -> str | None:
    return (
        _context_capacity_from_response(getattr(error, "response", None))
        or context_capacity_code(getattr(error, "body", None))
        or context_capacity_code(str(error))
    )


def normalize_llm_error(error: Exception, trace_id: str | None = None) -> LLMClientError:
    """将不同 LLM SDK 的异常归一化为安全、稳定的错误契约。"""
    if isinstance(error, LLMClientError):
        if not error.trace_id:
            error.trace_id = trace_id
        return error

    response = getattr(error, "response", None)
    status_code = getattr(error, "status_code", None) or getattr(response, "status_code", None)
    error_name = type(error).__name__.lower()
    if _context_capacity_error(error):
        return LLMClientError(
            "模型上下文容量超限，请缩短输入或更换模型",
            status_code=status_code,
            trace_id=trace_id,
            code="llm_context_window_exceeded",
            retryable=False,
        )
    if status_code == 429 or "ratelimit" in error_name:
        return LLMClientError(
            "模型服务请求过于频繁，请稍后重试",
            status_code=429,
            trace_id=trace_id,
            code="llm_rate_limited",
            retryable=True,
        )
    if "timeout" in error_name:
        return LLMClientError(
            "模型服务响应超时，请稍后重试",
            status_code=504,
            trace_id=trace_id,
            code="llm_timeout",
            retryable=True,
        )
    if status_code in (401, 403):
        return LLMClientError(
            "模型服务配置不可用",
            status_code=503,
            trace_id=trace_id,
            code="llm_configuration_error",
            retryable=False,
        )
    if isinstance(status_code, int) and status_code >= 500:
        return LLMClientError(
            "模型服务暂时不可用，请稍后重试",
            status_code=503,
            trace_id=trace_id,
            code="llm_unavailable",
            retryable=True,
        )
    return LLMClientError(
        "模型调用失败，请稍后重试",
        status_code=502,
        trace_id=trace_id,
        code="llm_request_failed",
        retryable=True,
    )


class LLMClient:
    """LLM API 客户端，封装与 OpenAI 兼容接口的 HTTP 通信。

    支持同步聊天完成和流式聊天完成两种模式，内置超时和错误处理。
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        default_model: str,
        timeout_seconds: int = 30,
        json_mode_policy: str = "auto",
        *,
        provider: Literal["auto", "deepseek", "openai_compatible"] = "auto",
        deepseek_thinking: Literal["enabled", "disabled"] = "enabled",
    ):
        """初始化 LLM 客户端。

        参数:
            base_url: API 基础 URL（如 https://api.deepseek.com/v1）
            api_key: API 密钥
            default_model: 默认模型名称
            timeout_seconds: 默认超时时间（秒）
        """
        self._base_url: str = base_url.rstrip("/")
        self._api_key: str = api_key
        self._default_model: str = default_model
        self._timeout_seconds: int = timeout_seconds
        self._json_mode_policy: str = json_mode_policy
        if provider == "auto":
            provider = "deepseek" if urlsplit(self._base_url).hostname == "api.deepseek.com" else "openai_compatible"
        self.provider: Literal["deepseek", "openai_compatible"] = provider
        self.deepseek_thinking: Literal["enabled", "disabled"] = deepseek_thinking

    @staticmethod
    def _is_json_mode_unsupported(response: httpx.Response) -> bool:
        """仅对明确指出 JSON mode 不支持的客户端错误执行自动降级。"""
        if response.status_code not in (400, 422):
            return False
        text = response.text.lower()
        mentions_feature = "response_format" in text or "json_object" in text or "json mode" in text
        unsupported = any(marker in text for marker in (
            "unsupported", "not support", "does not support", "unknown format",
            "invalid response_format", "不支持",
        ))
        return mentions_feature and unsupported

    def chat(
        self,
        messages: Sequence[dict[str, Any]],
        model: str | None = None,
        temperature: float | None = None,
        timeout: int | None = None,
        trace_id: str | None = None,
        json_mode: bool = False,
    ) -> LLMResponse:
        """发送同步聊天完成请求，返回完整的 LLMResponse。

        参数:
            messages: 对话消息列表，每条消息包含 role 和 content
            model: 指定模型名称，为 None 时使用默认模型
            temperature: 生成温度参数，控制随机性
            timeout: 超时时间（秒），为 None 时使用默认值
            trace_id: 追踪 ID，为 None 时自动生成

        返回值:
            LLMResponse: 包含生成内容和元信息的响应对象

        异常:
            LLMClientError: API 返回非 200、请求超时或其他网络异常
        """
        if trace_id is None:
            trace_id = str(uuid.uuid4())

        model = model or self._default_model
        timeout_s = timeout or self._timeout_seconds

        payload: dict[str, Any] = {
            "model": model,
            "messages": list(messages),
        }
        if temperature is not None:
            payload["temperature"] = temperature
        use_json_mode = json_mode and self._json_mode_policy != "off"
        if use_json_mode:
            payload["response_format"] = {"type": "json_object"}

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }

        url = f"{self._base_url}/chat/completions"

        start = time.monotonic()
        try:
            while True:
                request_payload = dict(payload)
                response = httpx.post(
                    url,
                    json=request_payload,
                    headers=headers,
                    timeout=httpx.Timeout(timeout_s, connect=10.0),
                )
                if (
                    use_json_mode
                    and self._json_mode_policy == "auto"
                    and self._is_json_mode_unsupported(response)
                ):
                    logger.warning(
                        "模型不支持 JSON mode，当前调用降级为 prompt-only JSON: model=%s base_url=%s",
                        model,
                        self._base_url,
                    )
                    payload.pop("response_format", None)
                    use_json_mode = False
                    continue
                break
            elapsed = (time.monotonic() - start) * 1000

            # 非正常响应：先识别上下文容量超限，不把供应商原始响应暴露给用户。
            if response.status_code != 200:
                if capacity_code := _context_capacity_from_response(response):
                    raise LLMClientError(
                        "模型上下文容量超限，请缩短输入或更换模型",
                        status_code=response.status_code,
                        trace_id=trace_id,
                        code=capacity_code,
                        retryable=False,
                    )
                raise LLMClientError(
                    message=f"LLM API error: {response.status_code} - {response.text[:500]}",
                    status_code=response.status_code,
                    trace_id=trace_id,
                )

            data = response.json()
            choice = data["choices"][0]
            message = choice["message"]
            content = message.get("content", "") or ""
            finish_reason = str(choice.get("finish_reason", "") or "")

            usage = self._normalize_usage(data.get("usage", {}))
            if usage.get("cache_read_tokens") is not None:
                logger.info(
                    "LLM prompt cache usage: model=%s prompt_tokens=%d "
                    + "cache_read_tokens=%d cache_write_tokens=%d",
                    data.get("model", model),
                    usage["prompt_tokens"],
                    usage.get("cache_read_tokens", 0),
                    usage.get("cache_write_tokens", 0),
                )

            return LLMResponse(
                content=content,
                model=data.get("model", model),
                latency_ms=round(elapsed, 2),
                usage=usage,
                raw_preview=response.text[:2000],
                trace_id=trace_id,
                finish_reason=finish_reason,
            )

        except httpx.TimeoutException:
            elapsed = (time.monotonic() - start) * 1000
            raise LLMClientError(
                message=f"LLM request timed out after {timeout_s}s",
                status_code=None,
                trace_id=trace_id,
            )
        except LLMClientError:
            raise
        except Exception as e:
            raise LLMClientError(
                message=f"LLM request failed: {e}",
                status_code=None,
                trace_id=trace_id,
            )

    @property
    def default_model(self) -> str:
        return self._default_model

    @property
    def api_key(self) -> str:
        return self._api_key

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def timeout_seconds(self) -> int:
        return self._timeout_seconds

    @staticmethod
    def _normalize_usage(raw_usage: Any) -> dict[str, int]:
        """归一化 OpenAI-compatible 提供商的 token 与缓存统计。

        OpenAI/Qwen 通常把缓存命中放在
        ``prompt_tokens_details.cached_tokens``；DeepSeek 使用
        ``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens``。
        兼容端点未返回缓存字段时保持原有三字段契约。
        """
        usage = raw_usage if isinstance(raw_usage, dict) else {}

        def _int(value: Any) -> int:
            try:
                return max(0, int(value or 0))
            except (TypeError, ValueError):
                return 0

        normalized = {
            "prompt_tokens": _int(usage.get("prompt_tokens")),
            "completion_tokens": _int(usage.get("completion_tokens")),
            "total_tokens": _int(usage.get("total_tokens")),
        }
        prompt_details = usage.get("prompt_tokens_details")
        if not isinstance(prompt_details, dict):
            prompt_details = {}

        cache_fields_present = any(
            key in usage
            for key in (
                "prompt_cache_hit_tokens",
                "prompt_cache_miss_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            )
        ) or any(
            key in prompt_details
            for key in ("cached_tokens", "cache_read_tokens", "cache_write_tokens")
        )
        if cache_fields_present:
            normalized["cache_read_tokens"] = _int(
                prompt_details.get(
                    "cached_tokens",
                    prompt_details.get(
                        "cache_read_tokens",
                        usage.get(
                            "prompt_cache_hit_tokens",
                            usage.get("cache_read_input_tokens"),
                        ),
                    ),
                )
            )
            normalized["cache_write_tokens"] = _int(
                prompt_details.get(
                    "cache_write_tokens",
                    usage.get("cache_creation_input_tokens"),
                )
            )
        return normalized


def default_llm_client() -> "LLMClient":
    """基于项目配置构架 LLMClient 实例的工厂函数。

    统一工厂函数确保意图识别、工具调用、主对话等所有路径使用相同的端点
    和温度默认值。在函数内部惰性导入 settings，避免模块加载时的循环导入。
    """
    from aiive.config import settings

    return LLMClient(
        provider=settings.aiive_llm_provider,
        deepseek_thinking=settings.aiive_llm_deepseek_thinking,
        base_url=settings.aiive_llm_base_url,
        api_key=settings.aiive_llm_api_key,
        default_model=settings.aiive_llm_model,
        timeout_seconds=settings.aiive_llm_timeout_seconds,
        json_mode_policy=settings.aiive_llm_json_mode,
    )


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
