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
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from aiive.db.models import Capability, CapabilityVersion, MCPInstallRecord

logger = logging.getLogger(__name__)

# npm install 超时（秒）
NPM_INSTALL_TIMEOUT_SECONDS = 300
_EXACT_SEMVER_RE = re.compile(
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


def _npm_package_from_ref(package_ref: str) -> str | None:
    """从 package_ref（npm:xxx）解析出 npm 包名；非 npm 引用返回 None。"""
    if not package_ref.startswith("npm:"):
        return None
    return package_ref[len("npm:"):].strip() or None


def _resolve_bin_entry(sandbox_dir: Path, package_name: str) -> Path | None:
    """读取已安装包 package.json 的 bin 字段，解析 stdio server 的 js 入口。

    bin 可能是字符串或 {命令名: 相对路径} 字典；取第一个可用条目。
    没有 bin 时回退到 main 字段。

    返回:
        入口 js 的绝对路径；解析失败返回 None
    """
    pkg_dir = sandbox_dir / "node_modules" / Path(*package_name.split("/"))
    pkg_json_path = pkg_dir / "package.json"
    if not pkg_json_path.is_file():
        logger.warning("MCP 安装后未找到 package.json: %s", pkg_json_path)
        return None
    try:
        pkg_meta = json.loads(pkg_json_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        logger.warning("MCP package.json 解析失败: %s", pkg_json_path, exc_info=True)
        return None

    bin_field = pkg_meta.get("bin")
    entry_rel: str | None = None
    if isinstance(bin_field, str):
        entry_rel = bin_field
    elif isinstance(bin_field, dict) and bin_field:
        entry_rel = str(next(iter(bin_field.values())))
    if not entry_rel:
        main_field = pkg_meta.get("main")
        entry_rel = str(main_field) if main_field else None
    if not entry_rel:
        return None

    entry_path = (pkg_dir / entry_rel).resolve()
    # 入口必须落在沙箱目录内（防止 package.json 恶意跳转）
    try:
        entry_path.relative_to(sandbox_dir.resolve())
    except ValueError:
        logger.warning("MCP bin 入口越出沙箱目录，拒绝: %s", entry_path)
        return None
    if not entry_path.is_file():
        logger.warning("MCP bin 入口文件不存在: %s", entry_path)
        return None
    return entry_path


def _run_npm_install(
    package_name: str, version: str, sandbox_dir: Path
) -> dict[str, Any]:
    """执行真实 npm 安装并解析 bin 入口。

    返回:
        {"ok": bool, "entry_js": str | None, "error": str | None,
         "sandbox_path": str}
    """
    npm_path = shutil.which("npm")
    if not npm_path:
        return {"ok": False, "entry_js": None, "error": "npm not found in PATH",
                "sandbox_path": str(sandbox_dir)}

    sandbox_dir.mkdir(parents=True, exist_ok=True)
    pkg_spec = package_name if version in ("", "latest") else f"{package_name}@{version}"
    cmd = [
        npm_path, "install", pkg_spec,
        "--prefix", str(sandbox_dir),
        "--ignore-scripts", "--no-audit", "--no-fund", "--loglevel", "error",
    ]
    install_env = {
        key: value for key, value in os.environ.items()
        if key.upper() in {
            "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "HOME", "USERPROFILE",
            "APPDATA", "LOCALAPPDATA", "TMP", "TEMP", "TMPDIR",
            "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE",
        }
    }
    logger.info("MCP npm install: %s", " ".join(cmd))
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=NPM_INSTALL_TIMEOUT_SECONDS,
            cwd=str(sandbox_dir),
            env=install_env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "entry_js": None,
                "error": f"npm install timed out after {NPM_INSTALL_TIMEOUT_SECONDS}s",
                "sandbox_path": str(sandbox_dir)}
    except OSError as e:
        return {"ok": False, "entry_js": None, "error": f"npm launch failed: {e}",
                "sandbox_path": str(sandbox_dir)}

    if proc.returncode != 0:
        stderr_tail = (proc.stderr or "")[-800:]
        return {"ok": False, "entry_js": None,
                "error": f"npm install exit={proc.returncode}: {stderr_tail}",
                "sandbox_path": str(sandbox_dir)}

    entry = _resolve_bin_entry(sandbox_dir, package_name)
    if entry is None:
        return {"ok": False, "entry_js": None,
                "error": f"installed but no runnable bin entry found for {package_name}",
                "sandbox_path": str(sandbox_dir)}
    return {"ok": True, "entry_js": str(entry), "error": None,
            "sandbox_path": str(sandbox_dir)}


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
    if transport != "stdio":
        return {"ok": False, "installed": False,
                "error": f"unsupported transport: {transport} (only stdio)"}
    if not _EXACT_SEMVER_RE.fullmatch(version):
        return {
            "ok": False,
            "installed": False,
            "error": "MCP version must be an exact semantic version",
        }

    package_name = _npm_package_from_ref(package_ref)
    if not package_name:
        return {"ok": False, "installed": False,
                "error": f"unsupported package_ref (only npm:): {package_ref}"}

    # 白名单校验：只允许安装 discovery 目录中列出的包
    from aiive.mcp.discovery import allowed_npm_packages
    if candidate_name.startswith("registry:"):
        from aiive.mcp.official_registry import resolve_checked
        candidate, error = resolve_checked(candidate_name)
        if error:
            return {"ok": False, "installed": False, "error_type": "mcp_registry_lookup_failed", "error": error}
        if (not candidate or not candidate.installable or candidate.package_ref != package_ref
                or candidate.version != version or set(env_keys or ()) - set(candidate.required_env)
                or definition.get("registry_descriptor_hash", candidate.descriptor_hash) != candidate.descriptor_hash):
            return {"ok": False, "installed": False, "error": "registry identity or package version changed"}
        if launch_args is None:
            launch_args = candidate.launch_args
    elif package_name not in allowed_npm_packages():
        return {"ok": False, "installed": False,
                "error": f"package not in MCP catalog whitelist: {package_name}"}

    npm_result = _run_npm_install(package_name, version, target_dir)
    if not npm_result["ok"]:
        logger.warning("MCP 沙箱安装失败: %s error=%s", candidate_name, npm_result["error"])
        return {"ok": False, "installed": False, "error": npm_result["error"]}

    # 启动信息：运行时客户端只用它拼装 `node <entry_js> <args...>`
    launch_config: dict[str, Any] = {
        "runner": "node",
        "entry_js": npm_result["entry_js"],
        "args": [str(a) for a in (launch_args or [])],
        "env_keys": [str(k) for k in (env_keys or [])],
        "sandbox_path": npm_result["sandbox_path"],
        "package": package_name,
    }
    merged = dict(definition)
    merged["launch"] = launch_config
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
    return {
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
    }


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
    1. 包名白名单校验（只接受 discovery 目录中列出的 npm 包）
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
    sandbox_dir = target_dir or (SANDBOX_ROOT / sanitize_dir_name(candidate_name))
    if candidate_name.startswith("registry:") and target_dir is None:
        sandbox_dir = SANDBOX_ROOT / ("registry-" + _hash(candidate_name)) / version
        if not _EXACT_SEMVER_RE.fullmatch(version):
            return {"ok": False, "installed": False, "error": "exact version required"}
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
        return {"ok": False, "installed": False, "error": staged.get("error")}

    definition = dict(staged["definition"])
    capability_id = f"mcp:{candidate_name}"
    descriptor_hash = str(staged["descriptor_hash"])
    tool_list_hash = str(staged["tool_list_hash"])

    # 检查是否已有同名能力
    existing = (
        db.query(Capability)
        .filter(Capability.capability_id == capability_id)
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
