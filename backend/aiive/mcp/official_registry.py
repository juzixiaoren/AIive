"""Read bounded candidate metadata from the public MCP Registry v0.1."""
from __future__ import annotations

from hashlib import sha256
import json
import re
from typing import Any
from urllib.parse import quote

import httpx

from aiive.mcp.discovery import DiscoveryResult, MCPServerCandidate

BASE = "https://registry.modelcontextprotocol.io/v0.1/servers"
SERVER = re.compile(r"[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+")
PACKAGE = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?(?:\+[a-zA-Z0-9.-]+)?")


def read_public_json(url: str, params: dict[str, str] | None = None) -> dict[str, Any]:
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
    registry_version = server.get("version")
    pinned = isinstance(registry_version, str) and bool(registry_version.strip()) and registry_version not in {"latest", ".", ".."}
    packages = server.get("packages") or []
    reason = "requires npm package with stdio transport"
    for pkg in packages if pinned else []:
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
                descriptor_hash=sha256(json.dumps([name, registry_version, pkg], sort_keys=True).encode()).hexdigest(),
                registry_version=str(registry_version),
                integrity=str(pkg.get("fileSha256") or ""),
                required_env=[e["name"] for e in pkg.get("environmentVariables") or []],
                homepage=str(server.get("websiteUrl") or ""), launch_args=args)
        reason = "requires unsupported parameter substitution"
    if not pinned:
        reason = "requires an exact Registry server version"
    remote = (server.get("remotes") or [{}])[0]
    return MCPServerCandidate(name="registry:" + name, source="official_registry", version="", registry_version=str(registry_version or ""),
        description=str(server.get("description", ""))[:500], transport=remote.get("type", "unsupported"),
        package_ref="", installable=False, install_reason=reason, risk_notes=reason)


def search_report(query: str) -> DiscoveryResult:
    result = DiscoveryResult()
    params = {"search": query[:200], "version": "latest", "limit": "25"}
    seen: set[str] = set()
    cursors: set[str] = set()
    try:
        for _ in range(3):
            page = read_public_json(BASE, params)
            rows = page["servers"]
            result.pages += 1
            result.scanned += len(rows)
            for row in rows:
                try:
                    item = candidate(row)
                except (ValueError, KeyError, AttributeError, TypeError):
                    result.error = result.error or "invalid_registry_candidate"
                    continue
                if item and item.name not in seen:
                    result.candidates.append(item)
                    seen.add(item.name)
            cursor = (page.get("metadata") or {}).get("nextCursor")
            result.truncated = bool(cursor)
            if not cursor:
                break
            cursor = str(cursor)
            if cursor in cursors:
                result.error = "registry_repeated_cursor"
                break
            cursors.add(cursor)
            params = {**params, "cursor": cursor}
    except (httpx.HTTPError, ValueError, KeyError, AttributeError, TypeError) as exc:
        result.error = type(exc).__name__
    result.candidates.sort(key=lambda item: not item.installable)
    return result


def search(query: str) -> tuple[list[MCPServerCandidate], str]:
    result = search_report(query)
    return result.candidates, result.error


def resolve(name: str) -> MCPServerCandidate | None:
    return resolve_checked(name)[0]


def resolve_checked(name: str, version: str = "", registry_version: str = "") -> tuple[MCPServerCandidate | None, str]:
    server = name.removeprefix("registry:")
    if not SERVER.fullmatch(server):
        return None, "invalid_registry_name"
    try:
        endpoint = f"{BASE}/{quote(server, safe='')}/versions"
        item = candidate(read_public_json(f"{endpoint}/{quote(registry_version or 'latest', safe='')}"))
        if not item or item.name != name:
            return None, "candidate_unavailable"
        if registry_version and item.registry_version != registry_version:
            return None, "registry_version_mismatch"
        if not version or item.version == version:
            return item, ""
        if not registry_version:
            # Upgrades accept an npm version. Match it against packages in the server's release history.
            for row in read_public_json(endpoint)["servers"]:
                historical = candidate(row)
                if historical and historical.name == name and historical.installable and historical.version == version:
                    return historical, ""
        return None, "package_version_mismatch"
    except httpx.HTTPStatusError as exc:
        if registry_version and exc.response.status_code == 404:
            return None, "registry_version_unavailable"
        return None, f"registry_http_{exc.response.status_code}"
    except (httpx.HTTPError, ValueError, KeyError, AttributeError, TypeError) as exc:
        return None, f"registry_lookup_failed:{type(exc).__name__}"
