"""自定义 HTTP 请求工具的注册、JSON-RPC 与安全边界测试。"""
from __future__ import annotations

import json

import httpx
import pytest

from aiive.config import settings
from aiive.task_runtime.tools import build_main_agent_registry
from aiive.tool_discovery.builtins import builtin_discovery
from aiive.tools.registry import get_tool_registry
from aiive.web import client as web_client
from aiive.web.client import WebAccessError, http_request


def _public_dns(_host: str, _port: int) -> tuple[str, ...]:
    return ("93.184.216.34",)


def test_http_request_is_registered_for_workers_and_main_agent() -> None:
    tool = get_tool_registry().get("http_request")
    assert tool is not None
    assert tool.safety.uses_network is True
    assert tool.safety.writes_external_world is True
    assert tool.safety.effect_mode == "non_repeatable_external"
    assert build_main_agent_registry().get("http_request") is not None
    assert builtin_discovery("http_request").namespace_id == "builtin:web"


def test_http_request_post_json_rpc_returns_status_headers_and_body(monkeypatch) -> None:
    monkeypatch.setattr(web_client, "_resolve_public_host", _public_dns)
    monkeypatch.setenv("AIIVE_HTTP_CREDENTIALS", json.dumps({
        "coffee": {"host": "gwmcp.lkcoffee.com", "authorization": "Bearer test-token"},
    }))
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.method == "POST"
        assert str(request.url) == "https://gwmcp.lkcoffee.com/order/user/mcp"
        assert request.headers["authorization"] == "Bearer test-token"
        assert request.headers["content-type"] == "application/json"
        assert json.loads(request.content) == {
            "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
        }
        return httpx.Response(
            200,
            headers={"content-type": "application/json", "x-request-id": "rpc-1"},
            json={"jsonrpc": "2.0", "id": 1, "result": {"tools": []}},
            request=request,
        )

    result = http_request(
        "post",
        "https://gwmcp.lkcoffee.com/order/user/mcp",
        credential="coffee",
        json_body={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        timeout_seconds=10,
        transport=httpx.MockTransport(handle),
    )
    assert len(seen) == 1
    assert result["ok"] is True
    assert result["method"] == "POST"
    assert result["status_code"] == 200
    assert result["headers"]["x-request-id"] == "rpc-1"
    assert result["json"]["result"] == {"tools": []}
    assert "tools" in result["body"]
    assert result["untrusted"] is True
    assert "test-token" not in json.dumps(result, ensure_ascii=False)


def test_http_request_does_not_follow_redirects(monkeypatch) -> None:
    monkeypatch.setattr(web_client, "_resolve_public_host", _public_dns)
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            302,
            headers={"location": "http://127.0.0.1/admin"},
            text="redirect",
            request=request,
        )

    result = http_request(
        "GET", "https://example.com/start", transport=httpx.MockTransport(handle),
    )
    assert calls == 1
    assert result["status_code"] == 302
    assert result["redirect_blocked"] is True
    assert result["headers"]["location"] == "http://127.0.0.1/admin"


@pytest.mark.parametrize("url", [
    "http://localhost/admin",
    "http://127.0.0.1/admin",
    "http://10.0.0.1/admin",
    "http://169.254.169.254/latest/meta-data",
    "http://[::1]/admin",
])
def test_http_request_blocks_private_targets(url: str) -> None:
    with pytest.raises(WebAccessError, match="private"):
        http_request("GET", url)


def test_http_request_rejects_bad_urls_methods_and_headers() -> None:
    with pytest.raises(WebAccessError, match="unsupported_http_method"):
        http_request("TRACE", "https://example.com/")
    with pytest.raises(WebAccessError, match="only_public_http_https_urls_allowed"):
        http_request("GET", "https://user:pass@example.com/")
    with pytest.raises(WebAccessError, match="non_standard_port_blocked"):
        http_request("GET", "https://example.com:8443/")
    with pytest.raises(WebAccessError, match="forbidden_request_header:host"):
        http_request("GET", "https://example.com/", headers={"Host": "evil.example"})
    with pytest.raises(WebAccessError, match="invalid_headers"):
        http_request("GET", "https://example.com/", headers={"X-Test": "a\r\nb"})
    with pytest.raises(WebAccessError, match="invalid_timeout"):
        http_request("GET", "https://example.com/", timeout_seconds=0)


def test_http_request_reports_timeout(monkeypatch) -> None:
    monkeypatch.setattr(web_client, "_resolve_public_host", _public_dns)

    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(WebAccessError, match="http_request_timeout"):
        http_request(
            "GET", "https://example.com/", timeout_seconds=1,
            transport=httpx.MockTransport(handle),
        )


def test_http_request_caps_response_size(monkeypatch) -> None:
    monkeypatch.setattr(web_client, "_resolve_public_host", _public_dns)
    monkeypatch.setattr(settings, "aiive_web_max_response_bytes", 1024)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=b"x" * 1025, request=request)
    )
    with pytest.raises(WebAccessError, match="web_response_too_large"):
        http_request("GET", "https://example.com/", transport=transport)


def test_http_request_tool_blocks_private_target_with_deterministic_failure() -> None:
    tool = get_tool_registry().get("http_request")
    assert tool is not None
    result = tool._run("GET", "http://127.0.0.1/admin")
    assert result["ok"] is False
    assert result["error_type"] == "http_request_blocked"
    assert result["outcome_known"] is True
    assert result["side_effect_started"] is False


def test_http_request_secret_never_enters_observation(monkeypatch):
    from aiive.core.function_calling import normalize_calls
    from langchain_core.messages import AIMessage

    monkeypatch.setattr(web_client, "_resolve_public_host", _public_dns)
    monkeypatch.setenv("AIIVE_HTTP_CREDENTIALS", json.dumps({
        "demo": {"host": "example.com", "authorization": "Bearer dummy-test-token"},
    }))
    def echo(request):
        return httpx.Response(200, headers={"Set-Cookie": "sid=private", "X-Copy": "dummy-test-token"},
                              json={"auth": request.headers["Authorization"]})
    transport = httpx.MockTransport(echo)
    for url in ("http://example.com", "https://other.example.com", "https://example.com:80"):
        with pytest.raises(WebAccessError, match="credential_origin_mismatch"):
            http_request("GET", url, credential="demo", transport=transport)
    result = http_request("GET", "https://example.com", credential="demo", transport=transport)
    assert result["ok"] and "set-cookie" not in result["headers"]
    assert "dummy-test-token" not in json.dumps(result)
    args = {"headers": {"Authorization": "dummy-test-token"}}
    message = AIMessage(content="", tool_calls=[{"name": "http_request", "args": args, "id": "call"}],
                        additional_kwargs={"tool_calls": [args]})
    cleaned = normalize_calls(message)
    assert cleaned.additional_kwargs["aiive_call_errors"]
    assert "dummy-test-token" not in str(cleaned)
