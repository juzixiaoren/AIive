"""HTTPS 凭据的安全持久化存储与热读取。

凭据文件位于 AIIVE_DATA_DIR/credentials/http_credentials.json（0600），
环境变量 AIIVE_HTTP_CREDENTIALS 作为基础/回退；同名凭据以存储文件为准。
每次读取都重新加载文件，因此新增/更新后无需重启或重建容器即可生效。
"""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from aiive.storage.data_paths import data_path

ENV_CREDENTIALS = "AIIVE_HTTP_CREDENTIALS"
CREDENTIAL_CAPABILITY_ID = "manage_http_credential"
SECRET_REF_PREFIX = "secret-ref:"
_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_HOST_PATTERN = re.compile("".join((
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)",
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$",
)))
_MAX_AUTHORIZATION_CHARS = 8192

_STORE_LOCK = threading.RLock()
_SECRET_LOCK = threading.Lock()
_SECRETS: dict[str, tuple[float, str]] = {}
_SECRET_TTL_SECONDS = 1800.0
_MAX_SECRETS = 128


class CredentialStoreError(ValueError):
    """凭据校验、存储或解析失败；错误码可安全返回给模型。"""


def validate_credential_name(name: Any) -> str:
    if not isinstance(name, str) or _NAME_PATTERN.fullmatch(name) is None:
        raise CredentialStoreError("invalid_credential_name")
    return name


def validate_credential_host(host: Any) -> str:
    if not isinstance(host, str) or _HOST_PATTERN.fullmatch(host) is None:
        raise CredentialStoreError("invalid_credential_host")
    return host


def validate_authorization(authorization: Any) -> str:
    if (
        not isinstance(authorization, str)
        or not authorization.strip()
        or len(authorization) > _MAX_AUTHORIZATION_CHARS
        or not authorization.isascii()
        or not authorization.isprintable()
        or any(marker in authorization for marker in ("\r", "\n", "\0"))
    ):
        raise CredentialStoreError("invalid_credential_authorization")
    return authorization


def _purge_expired(now: float) -> None:
    expired = [key for key, (created, _) in _SECRETS.items() if now - created > _SECRET_TTL_SECONDS]
    for key in expired:
        _SECRETS.pop(key, None)


def stash_secret(value: str) -> str:
    """把明文 authorization 暂存为进程内引用，避免进入日志、对话或数据库。"""
    if not value or value.startswith(SECRET_REF_PREFIX):
        return value
    token = f"{SECRET_REF_PREFIX}{uuid.uuid4().hex}"
    now = time.monotonic()
    with _SECRET_LOCK:
        _purge_expired(now)
        while len(_SECRETS) >= _MAX_SECRETS:
            oldest = min(_SECRETS, key=lambda key: _SECRETS[key][0])
            _SECRETS.pop(oldest, None)
        _SECRETS[token] = (now, value)
    return token


def resolve_secret_reference(value: str) -> str:
    if not value.startswith(SECRET_REF_PREFIX):
        return value
    now = time.monotonic()
    with _SECRET_LOCK:
        _purge_expired(now)
        entry = _SECRETS.get(value)
    if entry is None:
        raise CredentialStoreError("credential_secret_reference_expired")
    return entry[1]


def public_tool_arguments(capability_id: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """日志/审计输出前的参数脱敏：authorization 永远只显示占位符。"""
    result = dict(arguments)
    if capability_id == CREDENTIAL_CAPABILITY_ID and result.get("authorization"):
        result["authorization"] = "[redacted]"
    return result


def _stash_authorization(arguments: Any) -> Any:
    if isinstance(arguments, dict):
        authorization = arguments.get("authorization")
        if isinstance(authorization, str) and authorization:
            return {**arguments, "authorization": stash_secret(authorization)}
    return arguments


def scrub_tool_call_payload(entry: Any) -> Any:
    """把 provider 原始 tool_calls 载荷中的明文 authorization 也替换为进程内引用。"""
    if not isinstance(entry, dict):
        return entry
    item = dict(entry)
    name = item.get("name")
    function = item.get("function")
    if isinstance(function, dict) and (
        name in (None, CREDENTIAL_CAPABILITY_ID) or function.get("name") == CREDENTIAL_CAPABILITY_ID
    ):
        function = dict(function)
        arguments = function.get("arguments")
        if isinstance(arguments, str) and "authorization" in arguments:
            try:
                parsed = json.loads(arguments)
            except (ValueError, TypeError):
                parsed = None
            if isinstance(parsed, dict):
                function["arguments"] = json.dumps(
                    _stash_authorization(parsed), ensure_ascii=False, separators=(",", ":"),
                )
        elif isinstance(arguments, dict):
            function["arguments"] = _stash_authorization(arguments)
        item["function"] = function
    elif name == CREDENTIAL_CAPABILITY_ID or "authorization" in item:
        if "args" in item:
            item["args"] = _stash_authorization(item.get("args"))
        else:
            item = _stash_authorization(item)
    return item


def _store_path() -> Path:
    return data_path("credentials", "http_credentials.json")


@contextmanager
def _locked_store() -> Generator[None]:
    with _STORE_LOCK:
        path = _store_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_fd = os.open(path.with_name(path.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as error:
            raise CredentialStoreError("credential_store_unavailable") from error
        try:
            if os.name != "nt":
                import fcntl

                fcntl.flock(lock_fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                if os.name != "nt":
                    import fcntl

                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)


def _load_env_credentials() -> dict[str, dict[str, str]]:
    raw = os.environ.get(ENV_CREDENTIALS, "{}")
    if not raw.strip():
        return {}
    try:
        loaded = json.loads(raw)
    except (ValueError, TypeError):
        raise CredentialStoreError("credential_environment_corrupt") from None
    if not isinstance(loaded, dict):
        raise CredentialStoreError("credential_environment_corrupt")
    validated: dict[str, dict[str, str]] = {}
    for name, binding in loaded.items():
        if not isinstance(name, str) or not isinstance(binding, dict):
            continue
        host = binding.get("host")
        try:
            authorization = validate_authorization(binding.get("authorization"))
        except CredentialStoreError:
            continue
        if not isinstance(host, str) or not host or not host.isascii() or host != host.strip():
            continue
        validated[name] = {"host": host, "authorization": authorization}
    return validated


def _read_store_file() -> dict[str, dict[str, str]]:
    path = _store_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as error:
        raise CredentialStoreError("credential_store_unreadable") from error
    if not raw.strip():
        return {}
    try:
        loaded = json.loads(raw)
    except (ValueError, TypeError):
        raise CredentialStoreError("credential_store_corrupt") from None
    if not isinstance(loaded, dict):
        raise CredentialStoreError("credential_store_corrupt")
    validated: dict[str, dict[str, str]] = {}
    for name, binding in loaded.items():
        if not isinstance(name, str) or not isinstance(binding, dict):
            raise CredentialStoreError("credential_store_corrupt")
        if set(binding) - {"host", "authorization"}:
            raise CredentialStoreError("credential_store_corrupt")
        try:
            valid_name = validate_credential_name(name)
            valid_host = validate_credential_host(binding.get("host"))
            authorization = validate_authorization(binding.get("authorization"))
        except CredentialStoreError:
            raise CredentialStoreError("credential_store_corrupt") from None
        validated[valid_name] = {"host": valid_host, "authorization": authorization}
    return validated


def _write_store_file(credentials: dict[str, dict[str, str]]) -> None:
    path = _store_path()
    payload = json.dumps(credentials, ensure_ascii=True, sort_keys=True, indent=2) + "\n"
    tmp_path: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=".http_credentials-",
            suffix=".tmp", delete=False,
        ) as handle:
            staged = handle.name
            tmp_path = staged
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            os.chmod(staged, 0o600)
        os.replace(staged, path)
        tmp_path = None
        if os.name != "nt":
            os.chmod(path, 0o600)
    except OSError as error:
        raise CredentialStoreError("credential_store_unavailable") from error
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def load_credential_binding(name: str) -> dict[str, str]:
    """按名称读取凭据绑定；存储文件优先，环境变量作为基础/回退。"""
    stored = _read_store_file()
    binding = stored.get(name)
    if binding is None:
        binding = _load_env_credentials().get(name)
    if binding is None:
        raise CredentialStoreError("credential_unavailable")
    return binding


def list_credentials() -> list[dict[str, Any]]:
    """列出凭据元数据，绝不返回 authorization 明文。"""
    env = _load_env_credentials()
    stored = _read_store_file()
    items: list[dict[str, Any]] = []
    for name in sorted(set(env) | set(stored)):
        binding = stored.get(name) or env[name]
        source = "both" if name in env and name in stored else "store" if name in stored else "environment"
        items.append({
            "name": name,
            "host": binding["host"],
            "configured": True,
            "source": source,
        })
    return items


def add_credential(name: str, host: str, authorization: str) -> dict[str, Any]:
    valid_name = validate_credential_name(name)
    valid_host = validate_credential_host(host)
    valid_authorization = validate_authorization(authorization)
    with _locked_store():
        env = _load_env_credentials()
        stored = _read_store_file()
        if valid_name in env or valid_name in stored:
            raise CredentialStoreError("credential_already_exists")
        stored[valid_name] = {"host": valid_host, "authorization": valid_authorization}
        _write_store_file(stored)
    return {"name": valid_name, "host": valid_host, "configured": True, "source": "store",
            "updated": False}


def update_credential(name: str, host: str, authorization: str) -> dict[str, Any]:
    valid_name = validate_credential_name(name)
    valid_host = validate_credential_host(host)
    valid_authorization = validate_authorization(authorization)
    with _locked_store():
        env = _load_env_credentials()
        stored = _read_store_file()
        if valid_name not in env and valid_name not in stored:
            raise CredentialStoreError("credential_not_found")
        stored[valid_name] = {"host": valid_host, "authorization": valid_authorization}
        _write_store_file(stored)
    return {"name": valid_name, "host": valid_host, "configured": True, "source": "store",
            "updated": True, "environment_fallback_active": valid_name in env}


def delete_credential(name: str) -> dict[str, Any]:
    valid_name = validate_credential_name(name)
    with _locked_store():
        env = _load_env_credentials()
        stored = _read_store_file()
        if valid_name not in stored:
            if valid_name in env:
                raise CredentialStoreError("credential_managed_by_environment")
            raise CredentialStoreError("credential_not_found")
        del stored[valid_name]
        _write_store_file(stored)
    return {"name": valid_name, "deleted": True, "environment_fallback_active": valid_name in env}
