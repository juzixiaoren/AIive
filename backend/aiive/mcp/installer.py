"""
MCP 安装器：管理 MCP（Model Context Protocol）服务器的真实沙箱安装和冒烟记账。

真实安装流程：
1. 核对内置包目录或官方 Registry 的发布身份、传输方式与固定 npm 版本
2. `npm install <package> --prefix <sandbox_dir>` 真实安装到仓库根 .data/mcp_sandbox/
3. 解析已安装包 package.json 的 bin 字段，得到 stdio server 的 js 入口
4. 将启动信息（entry_js / args / env_keys / sandbox_path）写入 Capability.definition["launch"]
   与 MCPInstallRecord.sandbox_path，供运行时客户端拼装启动命令。

安全约束：启动命令严格由安装记录的 bin 入口拼装，不接受调用方传入的命令字符串。
"""

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from aiive.db.models import Capability, CapabilityVersion, MCPInstallRecord
from aiive.mcp import community
from aiive.mcp.discovery import MCPServerCandidate, resolve_candidate

logger = logging.getLogger(__name__)

# npm install 超时（秒）
NPM_INSTALL_TIMEOUT_SECONDS = 300
EXACT_SEMVER = re.compile(
    r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    + r"(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
)

# 仓库根目录：backend/aiive/mcp/installer.py 向上 3 级
from aiive.storage.data_paths import data_path
# 沙箱根目录（跨平台，不用 /tmp）
SANDBOX_ROOT = data_path("mcp_sandbox")

# 描述符指纹刻意排除的易变键：launch 含安装路径（重装会变），lifecycle 随
# 启停/验证时间戳变化。二者都不属于"能力定义"本身，不应让旧审批失效。
_VOLATILE_DEFINITION_KEYS = frozenset({"launch", "lifecycle"})


DYNAMIC_CANDIDATE_PREFIXES = ("registry:", "npm:", "github:")
REGISTRY_CANDIDATE_PREFIX = "registry:"


class InstallIdentityError(ValueError):
    def __init__(self, message: str, *, code: str = "mcp_catalog_candidate_changed") -> None:
        super().__init__(message)
        self.code: str = code

    def result(self) -> dict[str, Any]:
        return {"ok": False, "installed": False, "error_type": self.code, "error": str(self)}


def _require_install_identity(name: str, version: str, descriptor_hash: str, registry_version: str) -> None:
    if name.startswith(DYNAMIC_CANDIDATE_PREFIXES):
        required = [("version", version, "version"), ("candidate_descriptor_hash", descriptor_hash, "descriptor_hash")]
        if name.startswith(REGISTRY_CANDIDATE_PREFIX):
            required.append(("registry_version", registry_version, "registry_version"))
        for field, value, source in required:
            if not value.strip():
                raise InstallIdentityError(f"Missing {field}. Copy {source} from search_mcp.",
                                           code="mcp_candidate_identity_required")
        if name.startswith(REGISTRY_CANDIDATE_PREFIX) and registry_version in {"latest", ".", ".."}:
            raise InstallIdentityError("registry_version must be the exact server version from search_mcp.")


def _resolve_install_candidate(
    name: str, version: str, descriptor_hash: str, registry_version: str,
) -> MCPServerCandidate:
    candidate, error = resolve_candidate(name, version, registry_version)
    if not candidate or candidate.name != name or (version and candidate.version != version):
        if error in {"registry_version_mismatch", "registry_version_unavailable"}:
            raise InstallIdentityError("Registry server version no longer matches. Search again and copy registry_version.")
        if error == "package_version_mismatch":
            raise InstallIdentityError("Package version no longer matches. Search again and copy version.")
        raise InstallIdentityError(f"Candidate identity could not be resolved ({error or 'candidate_identity_changed'}). Search again.")
    if not candidate.installable:
        raise InstallIdentityError(candidate.install_reason or "Candidate cannot be installed.",
                                   code="mcp_candidate_not_installable")
    if registry_version and name.startswith(REGISTRY_CANDIDATE_PREFIX) and candidate.registry_version != registry_version:
        raise InstallIdentityError("Registry server version no longer matches. Search again and copy registry_version.")
    if descriptor_hash and candidate.descriptor_hash != descriptor_hash:
        raise InstallIdentityError("Candidate descriptor hash no longer matches. Search again and copy descriptor_hash to candidate_descriptor_hash.")
    return candidate


def resolve_install_candidate(
    name: str, version: str, descriptor_hash: str, registry_version: str,
) -> MCPServerCandidate:
    """Resolve an install request from the exact identity shown in discovery."""
    _require_install_identity(name, version, descriptor_hash, registry_version)
    return _resolve_install_candidate(name, version, descriptor_hash, registry_version)


def _hash(data: str) -> str:
    """计算数据的 SHA256 哈希（取前 16 位）。

    参数:
        data: 要哈希的字符串

    返回:
        16 位十六进制哈希字符串
    """
    return hashlib.sha256(data.encode()).hexdigest()[:16]


def sanitize_dir_name(name: str) -> str:
    """把候选名称转换为跨平台安全的目录名（@scope/pkg → scope_pkg）。"""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_")
    return cleaned or "unnamed"


def legacy_registry_install_root(name: str) -> str:
    return f"registry-{_hash(name)}"


def sandbox_install_prefix(name: str) -> str:
    return f"mcp-{_hash(name)}--install-"


def _npm_package_from_ref(package_ref: str) -> str | None:
    """从 package_ref（npm:xxx）解析出 npm 包名；非 npm 引用返回 None。"""
    if not package_ref.startswith("npm:"):
        return None
    return package_ref[len("npm:"):].strip() or None


def _resolve_bin_entry(sandbox_dir: Path, package_name: str, version: str, bin_name: str) -> Path | None:
    pkg_dir = sandbox_dir / "node_modules" / Path(*package_name.split("/"))
    try:
        meta = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8"))
        if meta.get("name") != package_name or meta.get("version") != version:
            return None
        bins = meta.get("bin")
        relative = bins.get(bin_name) if isinstance(bins, dict) else bins
        if not isinstance(relative, str):
            return None
        entry = (pkg_dir / relative).resolve()
        if (entry.is_relative_to(pkg_dir.resolve()) and entry.is_relative_to(sandbox_dir.resolve())
                and entry.is_file() and not entry.suffix == ".node"):
            return entry
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return None


def _validate_lock(sandbox_dir: Path, package: str, version: str, integrity: str, tarball: str) -> None:
    lock = json.loads((sandbox_dir / "package-lock.json").read_text(encoding="utf-8"))
    entries = lock["packages"]
    root = entries.get(f"node_modules/{package}", {})
    if root.get("version") != version or root.get("integrity") != integrity or root.get("resolved") != tarball:
        raise ValueError("npm lock identity, tarball or integrity changed")
    for key, item in entries.items():
        if not key:
            continue
        if (not key.startswith("node_modules/") or item.get("link")
                or not community.registry_tarball(str(item.get("resolved") or ""))
                or not community.strong_integrity(str(item.get("integrity") or ""))):
            raise ValueError("npm dependencies must resolve to public registry tarballs with SHA-512 integrity")


def _elapsed_ms(start: int) -> int:
    return (time.monotonic_ns() - start) // 1_000_000


@contextmanager
def _timed(timings: dict[str, int], phase: str):
    start = time.monotonic_ns()
    try:
        yield
    finally:
        timings[phase] = timings.get(phase, 0) + _elapsed_ms(start)


def _run_npm_install(
    package_name: str, version: str, sandbox_dir: Path, integrity: str, tarball: str, bin_name: str,
) -> dict[str, Any]:
    """Resolve and freeze dependencies, then install the validated lock without lifecycle hooks."""
    timings: dict[str, int] = {}
    npm_path = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not npm_path:
        return {"ok": False, "error": "npm not found in PATH"}
    argv = [npm_path]
    if os.name == "nt":
        cli = Path(npm_path).parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
        node = shutil.which("node")
        if not node or not cli.is_file():
            return {"ok": False, "error": "npm-cli.js and node are required for Windows MCP installation"}
        argv = [node, str(cli)]

    sandbox_dir.mkdir(parents=True, exist_ok=True)
    install_env = {
        key: value for key, value in os.environ.items()
        if key.upper() in {
            "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TMP", "TEMP", "TMPDIR",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE",
        }
    }
    user_config = sandbox_dir / "user.npmrc"
    global_config = sandbox_dir / "global.npmrc"
    user_config.touch()
    global_config.touch()
    for name in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME"):
        install_env[name] = str(sandbox_dir)
    # Prevent npm from invoking Git during dependency resolution, including on npm releases
    # predating the allow-git configuration.
    flags = [
        "--prefix", str(sandbox_dir), f"--registry={community.NPM}",
        "--userconfig", str(user_config), "--globalconfig", str(global_config),
        "--git", str(sandbox_dir / "git-disabled"),
        "--ignore-scripts", "--no-audit", "--no-fund", "--loglevel", "error",
        "--fetch-retries=1", "--fetch-timeout=20000",
    ]
    deadline = time.monotonic() + NPM_INSTALL_TIMEOUT_SECONDS
    try:
        # Cache payload paths can exceed Windows path length limits inside node_modules installations.
        with tempfile.TemporaryDirectory(prefix="aiive-npm-") as cache:
            for phase, action in (
                ("lock_resolution", ["install", f"{package_name}@{version}", "--package-lock-only", "--save-exact"]),
                ("npm_ci", ["ci"]),
            ):
                with _timed(timings, phase):
                    proc = subprocess.run(
                        [*argv, *action, *flags, "--cache", cache], capture_output=True, encoding="utf-8", errors="replace",
                        timeout=max(0.1, deadline - time.monotonic()), cwd=str(sandbox_dir), env=install_env,
                    )
                if proc.returncode:
                    return {"ok": False, "error": f"npm {action[0]} exit={proc.returncode}: {(proc.stderr or '')[-800:]}",
                            "timings_ms": timings}
                if phase == "lock_resolution":
                    with _timed(timings, "lock_validation"):
                        _validate_lock(sandbox_dir, package_name, version, integrity, tarball)
    except (subprocess.TimeoutExpired, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        return {"ok": False, "error": f"npm installation failed: {exc}", "timings_ms": timings}

    with _timed(timings, "bin_resolution"):
        entry = _resolve_bin_entry(sandbox_dir, package_name, version, bin_name)
    if entry is None:
        return {"ok": False, "error": f"installed but no runnable bin entry found for {package_name}",
                "timings_ms": timings}
    return {"ok": True, "entry_js": str(entry), "error": None, "sandbox_path": str(sandbox_dir), "timings_ms": timings}


def install_to_dir(
    *,
    candidate_name: str,
    package_ref: str,
    version: str,
    transport: str,
    declared_tools: list[str],
    definition: dict[str, Any],
    target_dir: Path,
    launch_args: list[str] | None = None,
    env_keys: list[str] | None = None,
) -> dict[str, Any]:
    """把 MCP 包安装到指定目录并返回完整启动定义（不写数据库）。

    升级流程需要把新版本装到独立目录并在切换前完成验证，因此把"文件系统
    安装 + 启动信息拼装 + 指纹计算"从 `install_sandbox` 中抽出。写库动作仍由
    调用方负责，避免升级失败时污染现有能力记录。

    返回：
        ok/error/launch/definition/descriptor_hash/tool_list_hash/
        sandbox_path/entry_js/package_name
    """
    start = time.monotonic_ns()
    timings: dict[str, int] = {}

    def finished(result: dict[str, Any]) -> dict[str, Any]:
        return {**result, "timings_ms": {**timings, "total": _elapsed_ms(start)}}

    if transport != "stdio":
        return finished({"ok": False, "installed": False,
                         "error": f"unsupported transport: {transport} (only stdio)"})
    if len(candidate_name) > 124 or not EXACT_SEMVER.fullmatch(version):
        return finished({"ok": False, "installed": False, "error": "MCP version must be an exact semantic version"})

    try:
        lookup_timer = nullcontext() if package_ref.startswith("builtin:") else _timed(timings, "npm_metadata")
        with lookup_timer:
            candidate = _resolve_install_candidate(candidate_name, version,
                                                   str(definition.get("candidate_descriptor_hash") or ""),
                                                   str(definition.get("registry_version") or ""))
    except InstallIdentityError as exc:
        return finished(exc.result())
    if package_ref != candidate.package_ref or transport != candidate.transport:
        return finished({"ok": False, "installed": False, "error": "package_ref and transport must match the candidate"})
    if set(env_keys or ()) - set(candidate.required_env):
        return finished({"ok": False, "installed": False, "error": "undeclared_mcp_environment"})
    args = candidate.launch_args if launch_args is None else launch_args
    if candidate.source != "official_reference" and args != candidate.launch_args:
        return finished({"ok": False, "installed": False, "error": "candidate_launch_arguments_changed"})

    integrity = candidate.integrity
    package_name = _npm_package_from_ref(package_ref) or ""
    if candidate.source == "bundled":
        from aiive.mcp.builtin import bundled_weather_launch

        launch_config = bundled_weather_launch()
        npm_result = {"entry_js": None, "sandbox_path": ""}
    else:
        try:
            with _timed(timings, "npm_metadata"):
                release = community.npm_candidate(package_name, version)
                if release.installable and candidate.artifact_url and (candidate.integrity, candidate.artifact_url) != (release.integrity, release.artifact_url):
                    raise ValueError("npm_tarball_identity_changed")
                if release.installable and candidate.source == "official_registry" and integrity:
                    community.verify_registry_digest(release.artifact_url, integrity)
                integrity = release.integrity
        except community.METADATA_ERRORS as exc:
            return finished({"ok": False, "installed": False, "error": f"npm_artifact_lookup_failed:{exc}"})

        if not release.installable:
            return finished({"ok": False, "installed": False, "error": release.install_reason})
        try:
            npm_result = _run_npm_install(package_name, version, target_dir, integrity, release.artifact_url, release.bin_name)
        except OSError as exc:
            return finished({"ok": False, "installed": False, "error": f"npm installation failed: {exc}"})
        timings.update(npm_result.get("timings_ms") or {})
        if not npm_result["ok"]:
            return finished({"ok": False, "installed": False, "error": npm_result["error"]})
        launch_config = {
            "runner": "node",
            "entry_js": npm_result["entry_js"],
            "args": list(args),
            "env_keys": list(env_keys or []),
            "sandbox_path": npm_result["sandbox_path"],
            "package": package_name,
        }
    merged = dict(definition)
    merged.update(source=candidate.source, integrity=integrity, commit=candidate.commit,
                  uses_network=candidate.uses_network, launch=launch_config)
    if candidate.name.startswith(DYNAMIC_CANDIDATE_PREFIXES):
        merged.update(candidate_descriptor_hash=candidate.descriptor_hash, registry_version=candidate.registry_version)
    if candidate.source == "bundled":
        merged["risk_verdict"] = "low"
    # 包身份、固定版本和声明工具参与描述符指纹；升级或重装后不得沿用旧审批。
    merged["package_ref"] = package_ref
    merged["version"] = version
    merged["transport"] = transport
    merged["declared_tools"] = list(declared_tools)

    descriptor_hash = _hash(json.dumps(
        {k: v for k, v in merged.items() if k not in _VOLATILE_DEFINITION_KEYS},
        sort_keys=True,
    ))
    tool_list_hash = _hash(",".join(sorted(declared_tools)))
    return finished({
        "ok": True,
        "installed": True,
        "error": None,
        "launch": launch_config,
        "definition": merged,
        "descriptor_hash": descriptor_hash,
        "tool_list_hash": tool_list_hash,
        "sandbox_path": npm_result["sandbox_path"],
        "entry_js": npm_result["entry_js"],
        "package_name": package_name,
    })


def install_sandbox(
    db: Session,
    candidate_name: str,
    package_ref: str,
    version: str,
    transport: str,
    declared_tools: list[str],
    definition: dict[str, Any],
    *,
    launch_args: list[str] | None = None,
    env_keys: list[str] | None = None,
    target_dir: Path | None = None,
) -> dict[str, Any]:
    """将 MCP 候选服务器真实安装到沙箱环境并记账。

    流程：
    1. 重新解析候选来源和已发布的包身份及完整性
    2. 真实执行 npm install 到仓库根 .data/mcp_sandbox/{sanitized_name}/
    3. 解析 bin 入口，把启动信息写入 Capability.definition["launch"]
    4. 创建/更新 Capability、MCPInstallRecord、CapabilityVersion 记录

    参数:
        db: 数据库会话
        candidate_name: 候选服务器名称
        package_ref: 包引用（如 npm:@modelcontextprotocol/server-filesystem）
        version: 版本号
        transport: 通信传输方式
        declared_tools: 声明的工具列表
        definition: 服务器定义字典（含 name、description）
        launch_args: 启动 server 时附加的命令行参数（如 filesystem server 的
                     允许目录）；仅作为参数传给 bin 入口，不构成命令本身
        env_keys: 运行时需要从宿主环境透传的环境变量名列表（如 API key）
        target_dir: 覆盖安装目录（升级时指向版本化目录），默认 <沙箱根>/<sanitized_name>

    返回:
        安装结果字典；成功时包含 capability_id、state、entry_js 等，
        失败时如实返回 {"ok": False, "installed": False, "error": ...}
    """
    start = time.monotonic_ns()
    try:
        _require_install_identity(candidate_name, version, str(definition.get("candidate_descriptor_hash") or ""),
                                  str(definition.get("registry_version") or ""))
    except InstallIdentityError as exc:
        return {**exc.result(), "timings_ms": {"total": _elapsed_ms(start)}}
    if len(candidate_name) > 124 or not EXACT_SEMVER.fullmatch(version):
        return {"ok": False, "installed": False, "error": "MCP version must be an exact semantic version",
                "timings_ms": {"total": _elapsed_ms(start)}}
    if target_dir is None and not package_ref.startswith("builtin:"):
        try:
            SANDBOX_ROOT.mkdir(parents=True, exist_ok=True)
            sandbox_dir = Path(tempfile.mkdtemp(prefix=sandbox_install_prefix(candidate_name), dir=SANDBOX_ROOT))
        except OSError as exc:
            return {"ok": False, "installed": False, "error": f"MCP sandbox setup failed: {exc}",
                    "timings_ms": {"total": _elapsed_ms(start)}}
    else:
        sandbox_dir = target_dir or SANDBOX_ROOT
    staged = install_to_dir(
        candidate_name=candidate_name,
        package_ref=package_ref,
        version=version,
        transport=transport,
        declared_tools=declared_tools,
        definition=definition,
        target_dir=sandbox_dir,
        launch_args=launch_args,
        env_keys=env_keys,
    )
    if not staged.get("ok"):
        if target_dir is None and sandbox_dir != SANDBOX_ROOT:
            shutil.rmtree(sandbox_dir, ignore_errors=True)
        staged["timings_ms"]["total"] = _elapsed_ms(start)
        return staged

    definition = dict(staged["definition"])
    capability_id = f"mcp:{candidate_name}"
    descriptor_hash = str(staged["descriptor_hash"])
    tool_list_hash = str(staged["tool_list_hash"])

    # 检查是否已有同名能力
    existing = (
        db.query(Capability)
        .filter(Capability.capability_id == capability_id)
        .with_for_update()
        .first()
    )

    if existing:
        # 每次真实重装都必须重新 tools/list 冒烟；即使版本与描述符相同，
        # node_modules 的实际内容也可能因依赖解析而变化。
        if existing.state == "active":
            # 重装把状态拉回 needs_review 时，必须同步把工具从发现索引摘除，
            # 否则会出现"状态不可用但工具仍可被发现"的漂移。
            from aiive.mcp.bootstrap import unregister_capability_tools
            from aiive.tools.registry import get_tool_registry

            unregister_capability_tools(get_tool_registry(), existing)
        existing.state = "needs_review"
        existing.descriptor_hash = descriptor_hash
        # 合并 launch 等最新定义信息（重装后入口路径可能变化）
        merged = dict(existing.definition or {})
        merged.update(definition)
        existing.definition = merged
        db.flush()
        cap = existing
    else:
        # 新建能力：初始状态为 sandbox
        cap = Capability(
            capability_id=capability_id,
            name=candidate_name,
            state="sandbox",
            descriptor_hash=descriptor_hash,
            definition=definition,
        )
        db.add(cap)
        db.flush()

    # 记录安装信息（sandbox_path 为真实目录）
    install = MCPInstallRecord(
        capability_id=cap.id,
        server_name=candidate_name,
        package_ref=package_ref,
        version=version,
        transport=transport,
        declared_tools=list(declared_tools),
        sandbox_path=str(staged["sandbox_path"]),
    )
    db.add(install)

    # 记录版本信息
    cv = CapabilityVersion(
        capability_id=cap.id,
        version=version,
        descriptor_hash=descriptor_hash,
        tool_list_hash=tool_list_hash,
    )
    db.add(cv)
    db.flush()

    return {
        "ok": True,
        "capability_id": cap.capability_id,
        "state": cap.state,
        "descriptor_hash": descriptor_hash,
        "tool_list_hash": tool_list_hash,
        "entry_js": staged["entry_js"],
        "sandbox_path": staged["sandbox_path"],
        "installed": True,
        "timings_ms": {**staged["timings_ms"], "total": _elapsed_ms(start)},
    }


def run_smoke(
    db: Session,
    capability_id: str,
    smoke_result: dict[str, Any],
    *,
    auto_activate: bool = True,
) -> dict[str, Any]:
    """记录 MCP 能力的冒烟测试结果并推进状态机。

    冒烟测试通过 -> auto_activate=True 时进入 active（既有"激活"语义）；
                    auto_activate=False 时只进入 verified（验证通过但未启用）。
    冒烟测试失败 -> 状态变为 needs_review

    允许从 sandbox / needs_review / verified / disabled 状态发起冒烟
    （修复单向死路：此前一旦进入 needs_review 便无法再次冒烟；停用或升级后的
    能力也需要能重新验证）。active 状态拒绝冒烟：已启用的能力要先停用，
    避免验证过程与线上发现索引并发竞争。

    参数:
        db: 数据库会话
        capability_id: 能力标识符
        smoke_result: 冒烟测试结果字典（含 ok 字段）

    返回:
        测试结果字典，包含 capability_id、state、smoke_passed
    """
    cap = (
        db.query(Capability)
        .filter(Capability.capability_id == capability_id)
        .first()
    )
    if not cap:
        return {"ok": False, "error": f"Capability not found: {capability_id}"}

    if cap.state not in ("sandbox", "needs_review", "verified", "disabled"):
        return {
            "ok": False,
            "error": (
                "Capability must be in sandbox/needs_review/verified/disabled, "
                f"current: {cap.state}"
            ),
        }

    # 更新最新版本的冒烟测试结果
    version = (
        db.query(CapabilityVersion)
        .filter(CapabilityVersion.capability_id == cap.id)
        .order_by(CapabilityVersion.created_at.desc())
        .first()
    )
    if version:
        version.smoke_result = smoke_result
        # 冒烟拿到了真实工具列表时，用真实列表更新 tool_list_hash
        real_tools = smoke_result.get("real_tools")
        if isinstance(real_tools, list) and real_tools:
            version.tool_list_hash = _hash(",".join(sorted(str(t) for t in real_tools)))

    # 根据冒烟测试结果更新能力状态
    if smoke_result.get("ok") is True:
        cap.state = "active" if auto_activate else "verified"
    else:
        cap.state = "needs_review"

    db.flush()
    return {
        "ok": True,
        "capability_id": cap.capability_id,
        "state": cap.state,
        "smoke_passed": smoke_result.get("ok") is True,
        "auto_activated": auto_activate and smoke_result.get("ok") is True,
    }
