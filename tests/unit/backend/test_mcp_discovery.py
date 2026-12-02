"""测试 MCP 服务发现——搜索候选服务器及其元数据。"""
import pytest

from aiive.mcp.discovery import DiscoveryResult, MCPServerCandidate, search_mcp_candidates


class TestMCPServerCandidate:
    """测试 MCPServerCandidate 数据模型的所有字段。"""

    def test_all_fields(self):
        """验证 MCPServerCandidate 各字段赋值和读取正确。"""
        c = MCPServerCandidate(
            name="test-mcp",
            source="official_registry",
            version="1.0.0",
            description="Test MCP server",
            transport="stdio",
            package_ref="npm:test-mcp",
            declared_tools=["tool_a", "tool_b"],
            risk_notes="Low risk",
            definition_trust_level="semi_trusted",
            descriptor_hash="abc123",
        )
        assert c.name == "test-mcp"
        assert c.source == "official_registry"
        assert c.version == "1.0.0"
        assert len(c.declared_tools) == 2
        assert c.definition_trust_level == "semi_trusted"


class TestSearchMCP:
    """测试 MCP 候选服务器的搜索和结果质量。"""

    def test_search_returns_results_for_goal(self):
        """验证按目标搜索能返回相关结果。"""
        results = search_mcp_candidates("sequential thinking")
        assert len(results) > 0
        names = [r.name for r in results]
        assert any("sequential-thinking" in n.lower() for n in names)

    def test_search_returns_results_for_file(self):
        """验证按文件类型搜索能返回结果。"""
        results = search_mcp_candidates("read files")
        assert len(results) > 0

    def test_search_returns_results_for_database(self):
        """验证按数据库类型搜索能返回结果。"""
        results = search_mcp_candidates("reasoning")
        assert len(results) > 0

    def test_results_have_descriptor_hash(self):
        """验证搜索结果都包含描述符哈希。"""
        results = search_mcp_candidates("search")
        for r in results:
            assert r.descriptor_hash
            assert len(r.descriptor_hash) == 16

    def test_results_have_trust_level(self):
        """验证搜索结果都包含可信等级。"""
        results = search_mcp_candidates("filesystem")
        for r in results:
            assert r.definition_trust_level in ("semi_trusted", "untrusted")

    def test_results_have_risk_notes(self):
        """验证搜索结果都包含风险说明。"""
        results = search_mcp_candidates("memory")
        for r in results:
            assert r.risk_notes

    def test_official_reference_catalog_is_semi_trusted(self):
        """验证官方 reference catalog 的结果可信等级为 semi_trusted。"""
        results = search_mcp_candidates("filesystem")
        official = [r for r in results if r.source == "official_reference"]
        for r in official:
            assert r.definition_trust_level == "semi_trusted"

    def test_catalog_only_recommends_maintained_installable_presets(self):
        """内置预设不再推荐已经归档的 Brave/GitHub/Postgres/Puppeteer 包。"""
        results = search_mcp_candidates("")
        assert len(results) == 5
        assert {r.source for r in results} == {"official_reference", "bundled"}
        assert all(r.installable for r in results)
        names = {r.name for r in results}
        assert not any(token in " ".join(names) for token in ("github", "brave", "postgres", "puppeteer"))

    def test_results_are_mcpservercandidate_instances(self):
        """验证搜索结果均为 MCPServerCandidate 实例。"""
        results = search_mcp_candidates("filesystem")
        for r in results:
            assert isinstance(r, MCPServerCandidate)


def test_registry_candidate_must_match_exact_package_and_transport(monkeypatch):
    from aiive.mcp import official_registry as registry
    from aiive.mcp.bootstrap import mcp_tool_capability_id

    pkg = {"registryType": "npm", "identifier": "@vendor/demo", "version": "1.2.3", "transport": {"type": "stdio"}}
    row = {"server": {"name": "io.vendor/demo", "version": "9.0.0", "packages": [pkg]},
           "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}}}
    monkeypatch.setattr(registry, "read_public_json", lambda *args: row)
    candidate = registry.resolve("registry:io.vendor/demo")
    assert candidate and candidate.installable and candidate.package_ref == "npm:@vendor/demo"
    assert registry.resolve("registry:io.other/demo") is None
    assert mcp_tool_capability_id("registry:io.vendor/demo", "get") != mcp_tool_capability_id("registry:io.other/demo", "get")
    for key, value in [("version", "latest"), ("registryType", "pypi"), ("identifier", "../local")]:
        altered = {**row, "server": {**row["server"], "packages": [{**pkg, key: value}]}}
        assert not registry.candidate(altered).installable


def test_registry_read_retries_transport_failure_before_reporting_a_missing_candidate(monkeypatch):
    import httpx
    from aiive.mcp import official_registry as registry

    attempts = []
    def read_once(url, params):
        attempts.append(url)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("timeout")
        return {"servers": []}

    monkeypatch.setattr(registry, "_read_once", read_once)
    assert registry.search("clock") == ([], "")
    assert len(attempts) == 2

    def unavailable(url, params):
        raise httpx.ConnectError("unavailable")

    monkeypatch.setattr(registry, "_read_once", unavailable)
    assert registry.resolve_checked("registry:io.example/clock") == (None, "registry_lookup_failed:ConnectError")

def test_official_registry_reports_pages_and_lookup_failure(monkeypatch):
    import httpx
    from aiive.mcp import official_registry as registry

    row = {"server": {"name": "io.vendor/weather", "version": "1.0.0", "remotes": [{"type": "sse"}]},
           "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}}}
    calls = []

    def read(url, params):
        calls.append(dict(params))
        if "cursor" not in params:
            return {"servers": [row], "metadata": {"nextCursor": "page-two"}}
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(registry, "read_public_json", read)
    result = registry.search_report("weather")
    assert calls[1]["cursor"] == "page-two"
    assert result.statistics() == {"status": "partial", "pages": 1, "scanned": 1, "matches": 1,
                                   "installable": 0, "unsupported": 1, "truncated": True, "error": "ConnectError"}


def test_discovery_combines_explicit_npm_and_github_without_a_catalog_package(monkeypatch):
    from aiive.mcp import community, official_registry
    from aiive.mcp.discovery import discover, resolve_candidate

    commit = "a" * 40
    release = {
        "name": "@example/weather-mcp", "version": "1.2.3", "bin": {"weather-mcp": "dist/index.js"},
        "description": "No API key weather MCP", "gitHead": commit,
        "repository": {"url": "git+https://github.com/owner/weather-mcp.git"},
        "dist": {"integrity": "sha512-" + "A" * 86 + "==",
                 "tarball": "https://registry.npmjs.org/@example/weather-mcp/-/weather-mcp-1.2.3.tgz"},
    }

    def read(url, params=None):
        if url.endswith("/search/repositories"):
            return {"total_count": 1, "items": [{"full_name": "owner/weather-mcp", "default_branch": "main"}]}
        if "/commits/" in url:
            return {"sha": commit}
        if url.endswith("/package.json"):
            return release
        if url.endswith("/-/v1/search"):
            return {"total": 0, "objects": []}
        assert url.startswith(community.NPM)
        return release

    monkeypatch.setattr(community, "read_public_json", read)
    monkeypatch.setattr(official_registry, "read_public_json", lambda *_: {"servers": []})
    candidates, sources = discover("天气", npm_package="@example/weather-mcp@1.2.3")
    items = {candidate.source: candidate for candidate in candidates}
    assert sources["official_registry"]["status"] == "no_matches"
    assert sources["npm_registry"]["installable"] == sources["github"]["installable"] == 1
    assert items["github"].commit == commit and items["user_npm"].integrity == release["dist"]["integrity"]
    resolved, error = resolve_candidate(items["github"].name, "1.2.3")
    assert resolved and not error and resolved.descriptor_hash == items["github"].descriptor_hash
    release["gitHead"] = "b" * 40
    resolved, error = resolve_candidate(items["github"].name, "1.2.3")
    assert resolved and not resolved.installable

@pytest.mark.parametrize(("names", "pages", "truncated", "error", "expected"), [
    ([], 0, False, "", "not_requested"),
    ([], 0, False, "timeout", "failed"),
    ([], 1, True, "timeout", "failed"),
    (["usable"], 1, True, "timeout", "partial"),
    (["unsupported"], 1, False, "timeout", "partial"),
    ([], 2, True, "", "partial"),
    (["usable"], 2, True, "", "partial"),
    (["usable"], 1, False, "", "ok"),
    (["unsupported"], 1, False, "", "unsupported"),
    ([], 1, False, "", "no_matches"),
])
def test_discovery_statistics_distinguish_partial_from_empty(names, pages, truncated, error, expected):
    candidates = [MCPServerCandidate(name, "test", "1.0.0", "", "stdio", "",
                                     installable=name == "usable") for name in names]
    assert DiscoveryResult(candidates, pages=pages, truncated=truncated, error=error).statistics()["status"] == expected


def test_official_registry_page_limit_preserves_partial_status(monkeypatch):
    from aiive.mcp import official_registry

    cursors = []
    def read(_url, params):
        cursors.append(params.get("cursor"))
        return {"servers": [], "metadata": {"nextCursor": str(len(cursors))}}
    monkeypatch.setattr(official_registry, "read_public_json", read)
    result = official_registry.search_report("weather")
    assert cursors == [None, "1", "2"]
    assert result.truncated and result.statistics()["status"] == "partial"


def test_npm_short_pages_and_candidate_lookup_failure(monkeypatch):
    import httpx
    from aiive.mcp import community

    offsets = []
    def read(url, params=None):
        if params is None:
            raise httpx.ConnectError("package metadata unavailable")
        offset = int(params["from"])
        offsets.append(offset)
        return {"total": 3, "objects": [{"package": {
            "name": f"weather-mcp-{offset}", "version": "1.2.3",
        }}]}
    monkeypatch.setattr(community, "read_public_json", read)
    result = community.search_npm("weather")
    assert offsets == [0, 1]
    assert result.scanned == 2 and result.truncated
    assert result.error == "ConnectError" and result.statistics()["status"] == "failed"


def test_github_incomplete_search_without_items_is_partial(monkeypatch):
    from aiive.mcp import community

    monkeypatch.setattr(community, "read_public_json", lambda *_: {
        "items": [], "incomplete_results": True, "total_count": 0,
    })
    result = community.search_github("weather")
    assert result.truncated and result.statistics()["status"] == "partial"


def test_search_tool_reports_empty_partial_source_and_discovers_bundled_weather(monkeypatch):
    from aiive.mcp import community, official_registry
    from aiive.mcp.discovery import discover
    from aiive.tools.builtin_mcp import SearchMcpTool
    from tests.tool_helpers import invoke_test_tool

    monkeypatch.setattr(official_registry, "read_public_json", lambda *_: {"servers": []})
    monkeypatch.setattr(community, "read_public_json", lambda url, *_: (
        {"items": [], "total_count": 0, "incomplete_results": True}
        if url.startswith(community.GITHUB) else {"objects": [], "total": 0}
    ))
    candidates, sources = discover("天气")
    weather = next(candidate for candidate in candidates if candidate.name == "aiive-weather")
    assert (weather.source, weather.installable, weather.required_env, weather.uses_network) == ("bundled", True, [], True)
    assert sources["github"]["status"] == "partial"
    assert sources["official_registry"]["status"] == "no_matches"

    output = invoke_test_tool(SearchMcpTool, goal="zzzzunmatchedcapability")
    assert output["has_match"] is False
    assert output["sources"]["github"]["status"] == "partial"
    assert "registry_error" not in output


def test_registry_upgrade_resolves_historical_package_without_guessing_server_version(monkeypatch):
    from aiive.mcp import official_registry

    def row(server_version, package_version):
        return {"server": {"name": "io.vendor/weather", "version": server_version, "packages": [{
            "identifier": "weather-mcp", "registryType": "npm", "version": package_version,
            "transport": {"type": "stdio"},
        }]}, "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}}}

    def fetch(url):
        if url.endswith("/latest"):
            return row("9.0.0", "3.0.0")
        assert url.endswith("/versions")
        return {"servers": [row("9.0.0", "3.0.0"), row("2026.5.1", "2.0.0")]}
    monkeypatch.setattr(official_registry, "read_public_json", fetch)
    candidate, error = official_registry.resolve_checked("registry:io.vendor/weather", "2.0.0")
    assert candidate and not error and candidate.registry_version == "2026.5.1"
