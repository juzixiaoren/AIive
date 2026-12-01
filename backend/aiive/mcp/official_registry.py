"""Read bounded candidate metadata from the public MCP Registry v0.1."""
from __future__ import annotations

from hashlib import sha256
import json
import re
from typing import Any
from urllib.parse import quote

import httpx

from aiive.mcp.discovery import MCPServerCandidate

BASE = "https://registry.modelcontextprotocol.io/v0.1/servers"
SERVER = re.compile(r"[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+")
PACKAGE = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?(?:\+[a-zA-Z0-9.-]+)?")


def _read(url: str, params: dict[str, str] | None = None) -> dict[str, Any]:
    try:
        return _read_once(url, params)
    except httpx.HTTPStatusError as error:
        if error.response.status_code not in {502, 503, 504}:
            raise
    except httpx.TransportError:
        pass
    return _read_once(url, params)


def _read_once(url: str, params: dict[str, str] | None) -> dict[str, Any]:
    with httpx.stream("GET", url, params=params, timeout=6) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > 2_000_000:
                raise ValueError("registry_response_too_large")
            data.extend(chunk)
    result = json.loads(data)
    if not isinstance(result, dict):
        raise ValueError("invalid_registry_response")
    return result


def candidate(row: dict[str, Any]) -> MCPServerCandidate | None:
    server = row.get("server") or {}
    name = server.get("name", "")
    if not SERVER.fullmatch(name) or len(name) > 160:
        return None
    if (row.get("_meta") or {}).get("io.modelcontextprotocol.registry/official", {}).get("status") != "active":
        return None
    packages = server.get("packages") or []
    reason = "requires npm package with stdio transport"
    for pkg in packages:
        ident = pkg.get("identifier", "")
        version = pkg.get("version", "")
        if not (pkg.get("registryType") == "npm" and (pkg.get("transport") or {}).get("type") == "stdio"
                and PACKAGE.fullmatch(ident) and VERSION.fullmatch(version)
                and pkg.get("registryBaseUrl", "https://registry.npmjs.org").rstrip("/") == "https://registry.npmjs.org"):
            continue
        if pkg.get("runtimeArguments") or pkg.get("runtimeHint") not in (None, "", "npx"):
            reason = "unsupported runtime launch configuration"
            continue
        args = []
        for arg in pkg.get("packageArguments") or []:
            value = arg.get("value")
            if not isinstance(value, str) or "{" in value or arg.get("variables"):
                break
            if arg.get("type") == "named":
                args.append(arg["name"])
            args.append(value)
        else:
            return MCPServerCandidate(name="registry:" + name, source="official_registry", version=version,
                description=str(server.get("description", ""))[:500], transport="stdio", package_ref="npm:" + ident,
                descriptor_hash=sha256(json.dumps(pkg, sort_keys=True).encode()).hexdigest(),
                required_env=[e["name"] for e in pkg.get("environmentVariables") or []],
                homepage=str(server.get("websiteUrl") or ""), launch_args=args)
        reason = "requires unsupported parameter substitution"
    remote = (server.get("remotes") or [{}])[0]
    return MCPServerCandidate(name="registry:" + name, source="official_registry", version=server.get("version", ""),
        description=str(server.get("description", ""))[:500], transport=remote.get("type", "unsupported"),
        package_ref="", installable=False, risk_notes=reason)


def search(query: str) -> tuple[list[MCPServerCandidate], str]:
    try:
        rows = _read(BASE, {"search": query[:200], "version": "latest", "limit": "50"})["servers"]
        candidates = [item for row in rows if (item := candidate(row)) is not None]
        return sorted(candidates, key=lambda item: not item.installable), ""
    except (httpx.HTTPError, ValueError, KeyError, AttributeError, TypeError) as exc:
        return [], type(exc).__name__


def resolve(name: str) -> MCPServerCandidate | None:
    return resolve_checked(name)[0]


def resolve_checked(name: str) -> tuple[MCPServerCandidate | None, str]:
    server = name.removeprefix("registry:")
    if not SERVER.fullmatch(server):
        return None, "invalid_registry_name"
    try:
        item = candidate(_read(f"{BASE}/{quote(server, safe='')}/versions/latest"))
        return (item, "") if item and item.name == name else (None, "candidate_unavailable")
    except httpx.HTTPStatusError as exc:
        return None, f"registry_http_{exc.response.status_code}"
    except (httpx.HTTPError, ValueError, KeyError, AttributeError, TypeError) as exc:
        return None, f"registry_lookup_failed:{type(exc).__name__}"
