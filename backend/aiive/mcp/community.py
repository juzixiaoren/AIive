"""Discovery and immutable package identity for npm and GitHub MCP projects."""
from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from hashlib import sha256
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from aiive.mcp.discovery import DiscoveryResult, MCPServerCandidate, compute_candidate_hash
from aiive.mcp.official_registry import PACKAGE, VERSION, read_public_json

NPM = "https://registry.npmjs.org"
GITHUB = "https://api.github.com"
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_COMMIT = re.compile(r"[a-f0-9]{40}")
METADATA_ERRORS = (httpx.HTTPError, ValueError, KeyError, AttributeError, TypeError)


def npm_artifact(name: str, version: str) -> dict[str, Any]:
    if not PACKAGE.fullmatch(name) or not VERSION.fullmatch(version):
        raise ValueError("invalid_npm_identity")
    release = read_public_json(f"{NPM}/{quote(name, safe='')}/{quote(version, safe='')}")
    if release.get("name") != name or release.get("version") != version:
        raise ValueError("npm_identity_changed")
    return release


def registry_tarball(url: str) -> bool:
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and parsed.netloc == "registry.npmjs.org"
            and parsed.path.endswith(".tgz") and not parsed.query and not parsed.fragment)


def verify_registry_digest(url: str, expected: str) -> None:
    if not registry_tarball(url) or not re.fullmatch(r"[a-fA-F0-9]{64}", expected):
        raise ValueError("invalid_registry_sha256")
    digest = sha256()
    count = 0
    with httpx.stream("GET", url, timeout=10) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes():
            count += len(chunk)
            if count > 64 * 1024 * 1024:
                raise ValueError("registry_tarball_too_large")
            digest.update(chunk)
    if digest.hexdigest() != expected.casefold():
        raise ValueError("registry_tarball_digest_changed")


def strong_integrity(value: str) -> bool:
    return bool(re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", value))


def npm_candidate(name: str, version: str) -> MCPServerCandidate:
    return _npm_release_candidate(name, version, npm_artifact(name, version))


def _npm_release_candidate(name: str, version: str, release: dict[str, Any]) -> MCPServerCandidate:
    dist = release.get("dist") or {}
    integrity, artifact = str(dist.get("integrity") or ""), str(dist.get("tarball") or "")
    # Choose only an unambiguous published Node executable.
    bins = release.get("bin")
    preferred = name.split("/")[-1]
    bin_name = preferred if isinstance(bins, str) else ""
    if isinstance(bins, dict):
        bin_name = preferred if preferred in bins else str(next(iter(bins))) if len(bins) == 1 else ""
    reason = ""
    if not registry_tarball(artifact) or not strong_integrity(integrity):
        reason = "npm release lacks a public Registry tarball with SHA-512 integrity"
    elif not bin_name:
        reason = "npm release must expose an unambiguous prebuilt stdio executable in package.json bin"
    elif release.get("deprecated"):
        reason = "npm release is deprecated"
    candidate = MCPServerCandidate(
        name=f"npm:{name}", source="npm_registry", version=version, transport="stdio",
        package_ref=f"npm:{name}", description=str(release.get("description", ""))[:500],
        integrity=integrity, artifact_url=artifact, bin_name=bin_name,
        homepage=str(release.get("homepage") or "")[:500],
        risk_notes="Third-party code. Treat network use as possible and review the package before verify.",
        installable=not reason, install_reason=reason,
    )
    candidate.descriptor_hash = compute_candidate_hash(asdict(candidate))
    return candidate


def _npm_spec(spec: str) -> tuple[str, str]:
    name, _, version = spec.removeprefix("npm:").rpartition("@")
    if not PACKAGE.fullmatch(name) or not VERSION.fullmatch(version):
        raise ValueError("explicit npm package must use name@exact-version")
    return name, version


def _lookup_npm(name: str, version: str) -> MCPServerCandidate:
    try:
        return npm_candidate(name, version)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise
        return MCPServerCandidate(
            name=f"npm:{name}", source="npm_registry", version=version, transport="stdio",
            package_ref=f"npm:{name}", description="", installable=False,
            install_reason="npm release no longer available",
        )


def _search_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        return f"http_{exc.response.status_code}"
    return str(exc) if isinstance(exc, ValueError) else type(exc).__name__


def search_npm(query: str, explicit: str = "") -> DiscoveryResult:
    result = DiscoveryResult()
    if explicit:
        try:
            name, version = _npm_spec(explicit)
            candidate = npm_candidate(name, version)
            candidate.source = "user_npm"
            result.candidates.append(candidate)
            result.pages += 1
            result.scanned += 1
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                result.pages += 1
            else:
                result.error = _search_error(exc)
        except METADATA_ERRORS as exc:
            result.error = _search_error(exc)
    if not query:
        return result

    terms = query if re.search(r"\bmcp\b", query, re.I) else f"{query} mcp"
    offset = 0
    try:
        for _ in range(2):
            page = read_public_json(f"{NPM}/-/v1/search", {"text": terms[:180], "size": "10", "from": str(offset)})
            rows = [row["package"] for row in page["objects"]]
            offset += len(rows)
            result.truncated = offset < int(page["total"])
            result.pages += 1
            result.scanned += len(rows)
            packages = []
            names = {c.name for c in result.candidates}
            for row in rows:
                name, version = row["name"], row["version"]
                if (f"npm:{name}" in names or not PACKAGE.fullmatch(name) or not VERSION.fullmatch(version)
                        or not re.search(r"\bmcp\b|model context protocol", str(row), re.I)
                        or not any(term.lower() in str(row).lower() for term in query.split() if term.lower() != "mcp")
                        and query.casefold() != "mcp"):
                    continue
                packages.append((name, version))
                names.add(f"npm:{name}")
            with ThreadPoolExecutor(max_workers=5) as pool:
                lookups = [pool.submit(_lookup_npm, name, version) for name, version in packages]
                for lookup in lookups:
                    try:
                        result.candidates.append(lookup.result())
                    except METADATA_ERRORS as exc:
                        result.error = result.error or _search_error(exc)
            if not rows or not result.truncated:
                break
    except METADATA_ERRORS as exc:
        result.error = result.error or _search_error(exc)
    return result


def _github_candidate(repo: str, ref: str, description: str = "") -> MCPServerCandidate:
    if not _REPO.fullmatch(repo) or not ref or len(ref) > 200:
        raise ValueError("invalid_github_identity")
    result = MCPServerCandidate(
        name=f"github:{repo}", source="github", version="", description=description[:500],
        homepage=f"https://github.com/{repo}", transport="unsupported", package_ref="",
        installable=False,
    )
    try:
        commit = str(read_public_json(f"{GITHUB}/repos/{repo}/commits/{quote(ref, safe='')}")["sha"])
        if not _COMMIT.fullmatch(commit) or (_COMMIT.fullmatch(ref) and commit != ref):
            raise ValueError("github_commit_unverified")
        result.commit = commit
        result.name = f"github:{repo}@{commit}"
        manifest = read_public_json(f"https://raw.githubusercontent.com/{repo}/{commit}/package.json")
        name, version = str(manifest.get("name", "")), str(manifest.get("version", ""))
        result.version = version
        result.package_ref = f"npm:{name}"
        release = npm_artifact(name, version)
        repo_field = release.get("repository") or {}
        url = repo_field.get("url", "") if isinstance(repo_field, dict) else str(repo_field)
        expected = f"https://github.com/{repo}".casefold()
        if (url.removeprefix("git+").removesuffix(".git").rstrip("/").casefold() != expected
                or isinstance(repo_field, dict) and repo_field.get("directory")
                or release.get("gitHead") != commit):
            result.install_reason = "npm release does not link this root package to the verified GitHub commit"
            return result
        candidate = _npm_release_candidate(name, version, release)
        candidate.source, candidate.name, candidate.commit = result.source, result.name, commit
        candidate.homepage = result.homepage
        candidate.descriptor_hash = sha256(f"{repo.casefold()}:{commit}:{candidate.descriptor_hash}".encode()).hexdigest()
        return candidate
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise
        result.install_reason = "requires a root package.json and a published npm release tied to the commit"
    return result


def search_github(query: str) -> DiscoveryResult:
    result = DiscoveryResult()
    terms = " ".join(re.findall(r"[\w.-]+", query)[:8])
    if not terms:
        return result
    if not re.search(r"\bmcp\b", terms, re.I):
        terms += " mcp"
    try:
        data = read_public_json(f"{GITHUB}/search/repositories", {"q": terms + " in:name,description,topics fork:false",
                                                        "per_page": "6"})
        rows = data["items"]
        result.scanned, result.pages = len(rows), 1
        result.truncated = bool(data.get("incomplete_results")) or int(data["total_count"]) > len(rows)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = []
            for row in rows:
                try:
                    if not row.get("archived"):
                        futures.append(pool.submit(_github_candidate, row["full_name"], row["default_branch"],
                                                   str(row.get("description") or "")))
                except (KeyError, AttributeError, TypeError):
                    result.error = result.error or "invalid_github_candidate"
            for future in futures:
                try:
                    result.candidates.append(future.result())
                except METADATA_ERRORS as exc:
                    result.error = result.error or _search_error(exc)
    except METADATA_ERRORS as exc:
        result.error = result.error or _search_error(exc)
    return result


def resolve(name: str, version: str) -> tuple[MCPServerCandidate | None, str]:
    try:
        if name.startswith("npm:"):
            return npm_candidate(name.removeprefix("npm:"), version), ""
        repo, _, commit = name.removeprefix("github:").partition("@")
        if not _COMMIT.fullmatch(commit):
            return None, "github_requires_verified_commit"
        result = _github_candidate(repo, commit)
        if result.name != name or result.version != version:
            return None, result.install_reason or "github_identity_changed"
        return result, ""
    except METADATA_ERRORS as exc:
        return None, f"candidate_lookup_failed:{type(exc).__name__}"
