"""Task capability/secret scope 的确定性校验。

Worker 的文件与网络访问由真实文件系统与服务器网络环境决定；
TaskScope 只保留 capability 白名单与密钥授权语义。
"""
from __future__ import annotations

import os
import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Historical Alembic migration 4f638a2c19de only.
PATH_ARGUMENTS = frozenset({"path", "source", "destination", "cwd", "file_path", "target_file"})
URL_ARGUMENTS = frozenset({"url"})
TASK_READ_CAPABILITIES = frozenset({
    "read_continuation_report", "list_task_files", "read_task_evidence", "read_task_artifact", "get_promotion_status",
    "read_experience_episode", "report_harness_issue",
})
# 兼容旧 restricted 任务，本机文件与 Shell 基础能力默认可用，不受任务级 allowed_capabilities 限制。
# IDs 对应 tools/builtin_tools.py 中实际注册的工具；不包含 MCP/Desktop/业务能力。
WORKER_LOCAL_CAPABILITIES = frozenset({
    "read_file", "list_files", "search_files", "edit_file", "write_file", "apply_patch",
    "safe_delete", "read_text_file", "run_shell", "shell_session",
})
ALWAYS_ALLOWED_CAPABILITIES = TASK_READ_CAPABILITIES | WORKER_LOCAL_CAPABILITIES


def _normalize_remote_path(value: str) -> str:
    raw = value.strip().replace("\\", "/")
    is_unc = raw.startswith("//")
    raw = re.sub(r"/+", "/", raw)
    if is_unc:
        raw = "/" + raw
    raw = posixpath.normpath(raw)
    if raw == ".":
        return ""
    if len(raw) > 3:
        raw = raw.rstrip("/")
    return raw.casefold() if re.match(r"^[a-zA-Z]:/", raw) or raw.startswith("//") else raw


def path_within(candidate: str, root: str) -> bool:
    """Pure path utility retained for historical migrations and diagnostics; not used to gate Worker paths."""
    candidate_n = _normalize_remote_path(candidate)
    root_n = _normalize_remote_path(root)
    if not candidate_n or not root_n:
        return False
    return candidate_n == root_n or candidate_n.startswith(root_n.rstrip("/") + "/")


def blocked_local_path(path: Path) -> bool:
    """Legacy system-path helper retained for non-Worker diagnostics; Worker tools do not call it."""
    from aiive.config import settings

    if os.name == "nt":
        windows = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        defaults = (windows, Path(windows.anchor) / "System Volume Information")
    else:
        defaults = tuple(Path(root) for root in ("/bin", "/sbin", "/usr", "/etc", "/boot", "/dev", "/proc", "/sys", "/lib", "/lib64"))
    roots = defaults if settings.aiive_task_denied_paths is None else tuple(Path(root) for root in settings.aiive_task_denied_paths)
    target = path.expanduser().resolve()
    return any(root.is_absolute() and target.is_relative_to(root.resolve()) for root in roots)


@dataclass(frozen=True)
class TaskScope:
    allowed_capabilities: frozenset[str] = frozenset()
    allow_secrets: bool = False
    env: dict[str, str | None] = field(default_factory=dict)
    # unified：不按任务类型/技能预置能力白名单，全部可用能力都可被发现和执行。
    # restricted：调用方显式给出 allowed_capabilities，作为授权白名单强制执行。
    capability_policy: str = "restricted"

    @classmethod
    def from_brief(cls, brief: dict[str, Any], *, full_trust: bool = False) -> "TaskScope":
        raw = brief.get("scope")
        raw = raw if isinstance(raw, dict) else {}
        policy = str(raw.get("capability_policy", "restricted" if raw.get("allowed_capabilities") else "unified"))
        allow_secrets = raw.get("allow_secrets")
        if allow_secrets is None:
            allow_secrets = full_trust and policy == "unified" and not raw.get("read_only")
        return cls(
            allowed_capabilities=frozenset(str(v) for v in raw.get("allowed_capabilities", []) if v),
            allow_secrets=bool(allow_secrets),
            env=dict(raw.get("env") or {}),
            capability_policy=policy if policy in {"unified", "restricted", "explicit"} else "explicit",
        )

    @property
    def execution_ids(self) -> frozenset[str]:
        if self.capability_policy == "restricted":
            return self.allowed_capabilities | ALWAYS_ALLOWED_CAPABILITIES
        return self.allowed_capabilities

    def allows_capability(self, capability_id: str) -> bool:
        return self.capability_policy == "unified" or capability_id in self.execution_ids

    def receipt(self) -> dict[str, Any]:
        return {
            "policy": self.capability_policy,
            "tool_allowlist": None if self.capability_policy == "unified" else sorted(self.execution_ids),
            "subdelegation": self.capability_policy != "explicit",
            "boundary": "仅限制业务工具调用。任务控制调用仍可用，未建立操作系统或网络沙盒。文字约束和只读意图不等于权限封禁。",
        }

    def validate_arguments(
        self, capability_id: str, arguments: dict[str, Any], *, path_parameters: tuple[str, ...] = (),
    ) -> list[str]:
        del path_parameters  # retained for call-site compatibility; never gates paths
        issues: list[str] = []
        if not self.allows_capability(capability_id):
            issues.append(f"capability_not_in_task_scope:{capability_id}")
        if capability_id == "desktop_exec" and arguments.get("env") and not self.allow_secrets:
            issues.append("secret_environment_not_allowed")
        return issues

    def as_envelope(self) -> dict[str, Any]:
        return {
            "allowed_capabilities": sorted(self.allowed_capabilities),
            "allow_secrets": self.allow_secrets,
            "capability_policy": self.capability_policy,
        }


def action_resource_keys(
    capability_id: str,
    arguments: dict[str, Any],
    node_id: str | None,
    *,
    mutates_resources: bool = False,
    path_parameters: tuple[str, ...] = (),
) -> list[str]:
    prefix = f"node:{node_id}:" if node_id else "server:"
    keys: set[str] = set()
    if mutates_resources:
        keys.update({
            prefix + "path:" + _normalize_remote_path(str(value))
            for name, value in arguments.items()
            if name in path_parameters and isinstance(value, str) and value
        })
    if any(marker in capability_id for marker in ("gui", "foreground", "screen", "keyboard", "mouse")):
        keys.add(prefix + "gui:foreground")
    if capability_id.startswith("selfdev_") or "slot" in capability_id or capability_id == "run_selfdev_tests":
        keys.add("server:selfdev:lifecycle")
    return sorted(keys)
