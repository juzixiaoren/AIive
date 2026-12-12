"""Desktop Node v2 协议和服务端权威 capability 定义。"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from aiive.tools.base import ToolError


DESKTOP_PROTOCOL_VERSION = 2


class DesktopDispatchPhase(StrEnum):
    """一次 Desktop 派发相对"请求已写往 Node"边界所处的阶段。

    NOT_SUBMITTED: 确认请求没有发出，副作用一定没有发生（确定性失败）。
    SUBMITTED: 请求已经发出（或无法确认是否发出），真实结果未知。
    TERMINAL: Node 已返回明确终态，按回执处理。
    """

    NOT_SUBMITTED = "not_submitted"
    SUBMITTED = "submitted"
    TERMINAL = "terminal"


@dataclass(frozen=True)
class DesktopCapabilityDefinition:
    description: str = ""
    input_schema: dict[str, Any] | None = None
    path_parameters: tuple[str, ...] = ()
    risk_level: str = "low"
    requires_confirmation: bool = False
    writes_external_world: bool = False
    can_delete: bool = False
    can_access_secret: bool = False
    effect_mode: str = "externally_reconcilable"
    resource_kind: str = "filesystem"
    timeout_seconds: float = 35


def _object(
    properties: dict[str, Any] | None = None, required: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties or {},
        "required": list(required),
        "additionalProperties": False,
    }


_PATH = {"type": "string", "minLength": 1}
_HASH = {"type": "string"}


# Node 只声明“支持哪些能力及参数 schema”；安全属性由服务器决定。
DESKTOP_CAPABILITIES: dict[str, DesktopCapabilityDefinition] = {
    "desktop_fs_search": DesktopCapabilityDefinition(
        path_parameters=("path",),
        description="递归查找文件名，或用 mode=content 搜索 UTF-8 文本。按 next_offset 续页。默认跳过依赖和缓存目录。",
        input_schema=_object({"path": _PATH, "query": {"type": "string", "minLength": 1},
                              "mode": {"type": "string", "enum": ["name", "content"], "default": "name"},
                              "offset": {"type": "integer", "minimum": 0, "default": 0},
                              "include_dependencies": {"type": "boolean", "default": False},
                              "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 80}}, ("path", "query")),
    ),
    "desktop_fs_deliver": DesktopCapabilityDefinition(
        path_parameters=("path",),
        description="将目标电脑指定的单个文件交付到当前任务的工作中心，可供用户下载，最大 1 MiB。",
        input_schema=_object({"path": _PATH}, ("path",)), writes_external_world=True,
        requires_confirmation=True, risk_level="high",
    ),
    "desktop_system_info": DesktopCapabilityDefinition(
        description="读取目标电脑的平台、用户主目录 home_directory 和临时目录 temp_directory。", input_schema=_object(), resource_kind="system",
    ),
    "desktop_fs_stat": DesktopCapabilityDefinition(
        path_parameters=("path",),
        description="读取目标电脑文件或目录的元数据。",
        input_schema=_object({"path": _PATH}, ("path",)),
    ),
    "desktop_fs_list": DesktopCapabilityDefinition(
        path_parameters=("path",),
        description="列出目标电脑目录，按 next_offset 续页。",
        input_schema=_object({
            "path": _PATH,
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200},
        }, ("path",)),
    ),
    "desktop_fs_read_text": DesktopCapabilityDefinition(
        path_parameters=("path",),
        description="按字节偏移读取目标电脑 UTF-8 文本，下一页必须使用返回的 next_offset，避免拆开多字节字符。",
        input_schema=_object({
            "path": _PATH,
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "max_bytes": {"type": "integer", "minimum": 1, "maximum": 262144, "default": 8192},
        }, ("path",)),
    ),
    "desktop_fs_read_binary": DesktopCapabilityDefinition(
        path_parameters=("path",),
        description="按偏移有界读取目标电脑二进制文件并返回 Base64。",
        input_schema=_object({
            "path": _PATH,
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "max_bytes": {"type": "integer", "minimum": 1, "maximum": 1048576, "default": 262144},
        }, ("path",)),
    ),
    "desktop_fs_write_text": DesktopCapabilityDefinition(
        path_parameters=("path",),
        description="在目标电脑原子写入 UTF-8 文本。",
        input_schema=_object({
            "path": _PATH, "content": {"type": "string"}, "expected_sha256": _HASH,
            "create_parents": {"type": "boolean", "default": True},
        }, ("path", "content")),
        risk_level="medium", writes_external_world=True,
    ),
    "desktop_fs_write_binary": DesktopCapabilityDefinition(
        path_parameters=("path",),
        description="在目标电脑原子写入 Base64 二进制内容。",
        input_schema=_object({
            "path": _PATH, "content_base64": {"type": "string"}, "expected_sha256": _HASH,
            "create_parents": {"type": "boolean", "default": True},
        }, ("path", "content_base64")),
        risk_level="medium", writes_external_world=True,
    ),
    "desktop_fs_edit_text": DesktopCapabilityDefinition(
        path_parameters=("path",),
        description="在目标电脑文本文件中精确替换唯一匹配的片段，保留原有换行风格。替换所有匹配时传 replace_all=true。",
        input_schema=_object({
            "path": _PATH, "old_text": {"type": "string", "minLength": 1},
            "new_text": {"type": "string"}, "replace_all": {"type": "boolean", "default": False},
            "expected_sha256": _HASH,
        }, ("path", "old_text", "new_text")),
        risk_level="medium", writes_external_world=True,
    ),
    "desktop_fs_mkdir": DesktopCapabilityDefinition(
        path_parameters=("path",),
        description="在目标电脑创建目录。",
        input_schema=_object({
            "path": _PATH, "recursive": {"type": "boolean", "default": True},
        }, ("path",)),
        risk_level="medium", writes_external_world=True,
    ),
    "desktop_fs_copy": DesktopCapabilityDefinition(
        path_parameters=("source", "destination"),
        description="在目标电脑复制文件或目录。",
        input_schema=_object({
            "source": _PATH, "destination": _PATH,
            "overwrite": {"type": "boolean", "default": False},
        }, ("source", "destination")),
        risk_level="medium", writes_external_world=True,
    ),
    "desktop_fs_move": DesktopCapabilityDefinition(
        path_parameters=("source", "destination"),
        description="在目标电脑移动或重命名文件、目录。",
        input_schema=_object({"source": _PATH, "destination": _PATH}, ("source", "destination")),
        risk_level="medium", writes_external_world=True,
    ),
    "desktop_fs_delete": DesktopCapabilityDefinition(
        path_parameters=("path",),
        description="删除目标电脑文件或目录。",
        input_schema=_object({
            "path": _PATH,
            "mode": {"type": "string", "enum": ["trash", "permanent"], "default": "trash"},
        }, ("path",)),
        risk_level="high", writes_external_world=True, can_delete=True,
        effect_mode="non_repeatable_external",
    ),
    "desktop_exec": DesktopCapabilityDefinition(
        path_parameters=("cwd",),
        description=(
            '在目标电脑运行系统 Shell 命令。省略 cwd 时从用户主目录启动，指定目录时用目标电脑的绝对路径。Windows cmd 查符号引用示例：python "%AIIVE_CODE_NAVIGATOR%" '
            'references src/main.go 12 5。查定义用 definition。行和 UTF-16 列均从 1 开始。'
        ),
        input_schema=_object({
            "command": {"type": "string", "minLength": 1}, "cwd": _PATH,
            "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 600, "default": 120},
            "env": {"type": "object"},
        }, ("command",)),
        risk_level="high", requires_confirmation=True, writes_external_world=True,
        effect_mode="non_repeatable_external", resource_kind="shell",
        timeout_seconds=660,
    ),
}


def definition_for(capability_id: str) -> DesktopCapabilityDefinition | None:
    return DESKTOP_CAPABILITIES.get(capability_id)


def desktop_command_error(capability_id: str, result: Any) -> ToolError | None:
    """Node 的 committed 表示已写入日志，命令是否成功由退出码决定。"""
    if capability_id != "desktop_exec" or not isinstance(result, dict):
        return None
    code = result.get("exit_code")
    if code == 0:
        return None
    terminated = code is None
    return ToolError(
        "shell_terminated" if terminated else "shell_exit_nonzero",
        f"Desktop shell stopped ({result.get('signal') or 'no exit code'})" if terminated
        else f"Desktop shell exited with code {code}",
        side_effect_started=True, details=result,
    )


class DesktopActionEnvelope(BaseModel):
    """服务器发送给 Node 的不可变 Action 身份与约束。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    request_id: str
    action_id: str
    task_id: str
    run_id: str
    idempotency_key: str
    arguments_hash: str
    capability_id: str
    path_parameters: tuple[str, ...]
    params: dict[str, Any] = Field(default_factory=dict)
    preconditions: dict[str, Any] = Field(default_factory=dict)
    scope: dict[str, Any] = Field(default_factory=dict)
    timeout_seconds: float = Field(default=30, ge=1, le=3600)
    fencing_token: str


class DesktopActionAck(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    request_id: str
    action_id: str
    status: Literal["received", "started"]


_LEGACY_ERROR_CODES = frozenset({
    "access_denied", "connection_error", "desktop_envelope_invalid", "desktop_node_offline",
    "desktop_operation_timeout", "file_not_found", "invalid_arguments", "invalid_tool_arguments",
    "main_loop_unavailable", "network_error", "network_timeout", "path_not_found", "permission_denied",
    "rate_limited", "resource_busy",
})


def classify_pending_error(error: str, error_type: str = "", status: str = "", result: Any = None) -> str:
    """Preserve a Node error code, with a fallback for message-only v2 receipts."""
    if not error_type and isinstance(result, dict) and isinstance(result.get("error_type"), str):
        error_type = result["error_type"][:128]
    tag = error.partition(":")[0]
    if (status == "unknown" or tag.startswith("execution_unknown") or error_type.startswith("execution_unknown")
            or "desktop_node_disconnected" in {tag, error_type}):
        return "execution_unknown"
    if status == "cancelled" or "cancelled_before_start" in {tag, error_type}:
        return "cancelled"
    if error_type:
        return error_type
    if tag.startswith("precondition_"):
        return "precondition_failed"
    # Legacy message-only receipts only identify known tags and native errno codes.
    if tag in _LEGACY_ERROR_CODES or (tag.startswith("E") and tag.isascii() and tag.isupper()
                                     and tag.replace("_", "").isalnum()):
        return tag
    return "execution_failed"


class DesktopJournalEntry(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    action_id: str
    idempotency_key: str
    arguments_hash: str
    status: Literal["received", "started", "committed", "failed", "cancelled", "unknown"]
    result_hash: str = ""
    result: Any = None
    error: str = ""
    error_type: str = Field(default="", max_length=128)

    @model_validator(mode="after")
    def validate_terminal_receipt(self) -> "DesktopJournalEntry":
        if self.status == "committed" and (
            len(self.result_hash) != 64
            or any(char not in "0123456789abcdefABCDEF" for char in self.result_hash)
        ):
            raise ValueError("committed desktop journal entry requires SHA-256 result_hash")
        return self


class DesktopCancelEnvelope(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")
    action_id: str
    request_id: str
    fencing_token: str
