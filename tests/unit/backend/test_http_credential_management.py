"""HTTPS 凭据管理的存储、热读取、校验与权限测试。"""
from __future__ import annotations

import json
import os
import stat

import httpx
import pytest

from aiive.config import settings
from aiive.task_runtime.tools import build_main_agent_registry
from aiive.tool_discovery.builtins import builtin_discovery
from aiive.tools.registry import get_tool_registry
from aiive.web import client as web_client
from aiive.web import credentials as credential_store
from aiive.web.client import WebAccessError, http_request


def _public_dns(_host: str, _port: int) -> tuple[str, ...]:
    return ("93.184.216.34",)


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "aiive_data_dir", str(tmp_path))
    monkeypatch.delenv("AIIVE_HTTP_CREDENTIALS", raising=False)
    monkeypatch.setattr(web_client, "_resolve_public_host", _public_dns)
    with credential_store._SECRET_LOCK:
        credential_store._SECRETS.clear()
    return tmp_path


def _tool():
    tool = get_tool_registry().get("manage_http_credential")
    assert tool is not None
    return tool


def test_credential_tool_is_registered_for_workers_and_main_agent() -> None:
    tool = _tool()
    assert tool.safety.can_access_secret is True
    assert tool.safety.risk_level == "medium"
    assert tool.safety.writes_external_world is False
    assert build_main_agent_registry().get("manage_http_credential") is not None
    assert builtin_discovery("manage_http_credential").namespace_id == "builtin:web"


def test_add_persists_and_hot_loads_without_restart(isolated_store) -> None:
    tool = _tool()
    secret = "Bearer unit-test-token-add"
    added = tool._run(
        "add", name="coffee", host="gwmcp.lkcoffee.com", authorization=secret,
    )
    assert added["ok"] is True
    assert added["credential"] == {
        "name": "coffee", "host": "gwmcp.lkcoffee.com", "configured": True,
        "source": "store", "updated": False,
    }
    assert secret not in json.dumps(added, ensure_ascii=False)

    path = isolated_store / "credentials" / "http_credentials.json"
    assert path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    listed = tool._run("list")
    assert listed == {"ok": True, "credentials": [{
        "name": "coffee", "host": "gwmcp.lkcoffee.com", "configured": True, "source": "store",
    }]}
    assert secret not in json.dumps(listed, ensure_ascii=False)

    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"auth": request.headers["authorization"]}, request=request)

    result = http_request(
        "GET", "https://gwmcp.lkcoffee.com/ping", credential="coffee",
        transport=httpx.MockTransport(handle),
    )
    assert seen == [secret]
    assert result["ok"] is True
    assert secret not in json.dumps(result, ensure_ascii=False)
    assert "unit-test-token-add" not in result["body"]


def test_list_merges_env_and_store_without_exposing_authorization(isolated_store, monkeypatch) -> None:
    monkeypatch.setenv("AIIVE_HTTP_CREDENTIALS", json.dumps({
        "envcred": {"host": "example.com", "authorization": "Bearer env-secret-value"},
    }))
    tool = _tool()
    added = tool._run(
        "add", name="coffee", host="gwmcp.lkcoffee.com",
        authorization="Bearer store-secret-value",
    )
    assert added["ok"] is True
    listed = tool._run("list")
    assert listed["ok"] is True
    by_name = {item["name"]: item for item in listed["credentials"]}
    assert set(by_name) == {"envcred", "coffee"}
    assert by_name["envcred"]["source"] == "environment"
    assert by_name["coffee"]["source"] == "store"
    text = json.dumps(listed, ensure_ascii=False)
    assert "env-secret-value" not in text
    assert "store-secret-value" not in text
    assert "authorization" not in text


def test_update_and_delete_follow_environment_fallback(isolated_store, monkeypatch) -> None:
    monkeypatch.setenv("AIIVE_HTTP_CREDENTIALS", json.dumps({
        "coffee": {"host": "gwmcp.lkcoffee.com", "authorization": "Bearer env-secret-value"},
    }))
    tool = _tool()
    duplicate = tool._run(
        "add", name="coffee", host="gwmcp.lkcoffee.com", authorization="Bearer new-secret-value",
    )
    assert duplicate["ok"] is False
    assert duplicate["error"] == "credential_already_exists"
    assert "new-secret-value" not in json.dumps(duplicate)

    updated = tool._run(
        "update", name="coffee", host="gwmcp.lkcoffee.com", authorization="Bearer new-secret-value",
    )
    assert updated["ok"] is True
    assert updated["credential"]["updated"] is True
    assert updated["credential"]["environment_fallback_active"] is True
    assert "new-secret-value" not in json.dumps(updated)

    listed = tool._run("list")
    assert listed["credentials"] == [{
        "name": "coffee", "host": "gwmcp.lkcoffee.com", "configured": True, "source": "both",
    }]

    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"ok": True}, request=request)

    transport = httpx.MockTransport(handle)
    http_request("GET", "https://gwmcp.lkcoffee.com/ping", credential="coffee", transport=transport)
    assert seen == ["Bearer new-secret-value"]

    deleted = tool._run("delete", name="coffee")
    assert deleted["ok"] is True
    assert deleted["credential"]["deleted"] is True
    assert deleted["credential"]["environment_fallback_active"] is True

    http_request("GET", "https://gwmcp.lkcoffee.com/ping", credential="coffee", transport=transport)
    assert seen == ["Bearer new-secret-value", "Bearer env-secret-value"]

    again = tool._run("delete", name="coffee")
    assert again["ok"] is False
    assert again["error"] == "credential_managed_by_environment"


def test_credential_origin_matching_requires_https_and_exact_host(isolated_store) -> None:
    tool = _tool()
    added = tool._run(
        "add", name="coffee", host="gwmcp.lkcoffee.com", authorization="Bearer origin-secret",
    )
    assert added["ok"] is True
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={}, request=request))
    for url in (
        "http://gwmcp.lkcoffee.com/order",
        "https://other.example.com/order",
        "https://gwmcp.lkcoffee.com:80/order",
    ):
        with pytest.raises(WebAccessError, match="credential_origin_mismatch"):
            http_request("GET", url, credential="coffee", transport=transport)
    with pytest.raises(WebAccessError, match="credential_unavailable"):
        http_request(
            "GET", "https://gwmcp.lkcoffee.com/order", credential="missing",
            transport=transport,
        )


@pytest.mark.parametrize(("kwargs", "code"), [
    ({"name": "", "host": "example.com", "authorization": "Bearer ok"}, "invalid_credential_name"),
    ({"name": "bad name", "host": "example.com", "authorization": "Bearer ok"}, "invalid_credential_name"),
    ({"name": "ok", "host": "Example.com", "authorization": "Bearer ok"}, "invalid_credential_host"),
    ({"name": "ok", "host": "example.com.", "authorization": "Bearer ok"}, "invalid_credential_host"),
    ({"name": "ok", "host": "https://example.com", "authorization": "Bearer ok"}, "invalid_credential_host"),
    ({"name": "ok", "host": "example.com", "authorization": ""}, "invalid_credential_authorization"),
    ({"name": "ok", "host": "example.com", "authorization": "Bearer x\ny"}, "invalid_credential_authorization"),
    ({"name": "ok", "host": "example.com", "authorization": "Bearer 令牌"}, "invalid_credential_authorization"),
    ({"name": "ok", "host": "example.com", "authorization": "Bearer " + "x" * 9000},
     "invalid_credential_authorization"),
])
def test_invalid_credential_inputs_are_rejected_without_echo(isolated_store, kwargs, code) -> None:
    tool = _tool()
    result = tool._run("add", **kwargs)
    assert result["ok"] is False
    assert result["error_type"] == "http_credential_error"
    assert result["error"] == code
    assert result["outcome_known"] is True
    assert result["side_effect_started"] is False
    serialized = json.dumps(result, ensure_ascii=False)
    for value in kwargs.values():
        if isinstance(value, str) and len(value) >= 4 and value not in {"example.com", "Bearer ok"}:
            assert value not in serialized
    assert not (isolated_store / "credentials" / "http_credentials.json").exists()


def test_authorization_argument_is_replaced_with_secret_reference(isolated_store) -> None:
    from langchain_core.messages import AIMessage

    from aiive.core.function_calling import normalize_calls
    from aiive.web.credentials import public_tool_arguments

    secret = "Bearer super-secret-value"
    args = {
        "action": "add", "name": "coffee", "host": "gwmcp.lkcoffee.com",
        "authorization": secret,
    }
    message = AIMessage(
        content="",
        tool_calls=[{"name": "manage_http_credential", "args": dict(args), "id": "call-1"}],
        additional_kwargs={"tool_calls": [dict(args)]},
    )
    cleaned = normalize_calls(message)
    normalized_args = cleaned.tool_calls[0]["args"]
    assert normalized_args["authorization"].startswith("secret-ref:")
    assert secret not in str(cleaned)

    redacted = public_tool_arguments("manage_http_credential", args)
    assert redacted["authorization"] == "[redacted]"
    assert secret not in json.dumps(redacted, ensure_ascii=False)

    result = _tool()._run(**normalized_args)
    assert result["ok"] is True
    assert secret not in json.dumps(result, ensure_ascii=False)

    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"ok": True}, request=request)

    http_request(
        "GET", "https://gwmcp.lkcoffee.com/ping", credential="coffee",
        transport=httpx.MockTransport(handle),
    )
    assert seen == [secret]


def test_credential_tool_requires_secret_scope(isolated_store) -> None:
    from aiive.control.scope import TaskScope
    from aiive.control.task_policy import TaskPolicyEngine

    tool = _tool()
    engine = TaskPolicyEngine()
    read_only_scope = TaskScope.from_brief(
        {"scope": {"capability_policy": "unified", "read_only": True}}, full_trust=True,
    )
    assert read_only_scope.allow_secrets is False
    decision = engine.decide(tool, read_only_scope, "manage_http_credential", {"action": "list"})
    assert decision.outcome == "block"
    assert decision.reason == "secret_access_not_in_task_scope"

    grandfathered_scope = TaskScope.from_brief(
        {"scope": {"capability_policy": "unified", "allow_secrets": True}}, full_trust=True,
    )
    assert grandfathered_scope.allow_secrets is True
    decision = engine.decide(tool, grandfathered_scope, "manage_http_credential", {"action": "list"})
    assert decision.outcome == "allow"


def test_corrupt_environment_reports_credential_unavailable(isolated_store, monkeypatch) -> None:
    monkeypatch.setenv("AIIVE_HTTP_CREDENTIALS", "{not-json")
    with pytest.raises(WebAccessError, match="credential_unavailable"):
        http_request(
            "GET", "https://example.com/", credential="coffee",
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={}, request=request)),
        )
