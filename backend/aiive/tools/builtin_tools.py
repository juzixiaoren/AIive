"""
内置工具注册模块：定义所有系统内置工具的类并将其注册到 ToolRegistry。
每个工具映射到一个真实的服务或操作，涵盖提醒、记忆、文件、知识库、MCP、自进化等功能。

工具分类：
- 基础工具：echo
- 提醒/任务：schedule_reminder, remind_alert, confirm_reminder, snooze_reminder, list_tasks, cancel_task, show_notifications
- 记忆管理：remember_or_update, forget, run_memory_maintenance
- 记忆召回（V2 Agent-Initiated，只读，结果作证据返回）：memory_search, memory_timeline, memory_event_log
- 文件操作：safe_delete, read_text_file
- 知识库：ingest_document, reindex_document, search_knowledge
- MCP 集成：search_mcp, install_mcp_sandbox
- 自进化：create_selfdev_plan, apply_patch_to_inactive_slot, promote_slot, rollback_slot, run_selfdev_tests
- 节奏/注意力：query_rhythm, query_attention
"""

import logging
from dataclasses import replace
from typing import Any

from aiive.context.run_context import require_ctx as require_ctx
from aiive.db.base import SessionLocal as SessionLocal  # noqa: PLC0414 - 显式再导出，见下方说明
from aiive.memory.memory_types import MEMORY_KEY_GUIDE

# SessionLocal 以同名别名显式再导出：测试与 tests/support.py 依赖
# `aiive.tools.builtin_tools.SessionLocal` 命名空间契约做 monkeypatch（把会话重定向到
# 隔离测试库）；同名 re-export 同时让 basedpyright 放行其他模块对该符号的引用
# （reportPrivateLocalImportUsage）。PLC0414（别名未改名）是本模式的预期告警。

logger = logging.getLogger(__name__)
from aiive.tools.forget_tool import ForgetTool, ForgetStatusTool
from aiive.tools.base import BaseTool, CancellationPolicy, DatabaseTool
from aiive.tools.registry import (
    CapabilitySafetySchema,
    ToolDefinition,
    ToolRegistry,
)


def _build_safety(capability_id: str, **overrides: Any) -> CapabilitySafetySchema:
    """构建工具的安全配置 schema。

    使用默认安全配置作为基础，允许通过 overrides 覆盖特定字段。

    参数:
        capability_id: 工具能力标识符
        **overrides: 需要覆盖的安全字段（如 risk_level、writes_external_world 等）

    返回:
        构建好的 CapabilitySafetySchema 实例
    """
    base: dict[str, Any] = dict(
        capability_id=capability_id,
        definition_source="local_builtin",
        definition_trust_level="trusted",
        risk_level="low",
        requires_confirmation=False,
        writes_external_world=False,
        can_access_secret=False,
        can_delete=False,
    )
    base.update(overrides)
    # 不在此处预计算 descriptor_hash：交由 registry.register 统一补算，
    # 使指纹覆盖 description/parameters，让 descriptor_changed 防护对内置工具生效。
    fields = CapabilitySafetySchema.__dataclass_fields__
    return CapabilitySafetySchema(**{k: v for k, v in base.items() if k in fields})


# Domain classes own their business methods; registration adds immutable definitions.
from aiive.tools.derived_capabilities import RegisterJsonTransformTool
from aiive.tools.builtin_basic import (
    EchoTool,
)
from aiive.tools.builtin_shell import RunShellTool, ShellSessionTool
from aiive.tools.shell_sessions import DEFAULT_WAIT_SECONDS, MAX_WAIT_SECONDS
from aiive.tools.workspace_files import ApplyPatchTool, EditFileTool, ListFilesTool, ReadFileTool, SearchFilesTool, WriteFileTool
from aiive.tools.builtin_files import (
    ReadTextFileTool,
    SafeDeleteTool,
)
from aiive.tools.builtin_knowledge import (
    IngestDocumentTool,
    ReadDocumentTool,
    ReindexDocumentTool,
    SearchKnowledgeTool,
)
from aiive.tools.builtin_mcp import (
    InstallMcpSandboxTool,
    ManageMcpCapabilityTool,
    PlanCapabilityTool,
    SearchMcpTool,
)
from aiive.tools.builtin_memory_recall import (
    HistorySearchTool,
    MemoryEventLogTool,
    MemorySearchTool,
    MemoryTimelineTool,
)
from aiive.tools.builtin_memory_write import (
    RememberOrUpdateTool,
    RunMemoryMaintenanceTool,
)
from aiive.tools.builtin_reminders import (
    CancelTaskTool,
    CancelReminderTool,
    ConfirmReminderTool,
    DismissNotificationsTool,
    ListTasksTool,
    ListRemindersTool,
    RemindAlertTool,
    ScheduleReminderTool,
    ShowNotificationsTool,
    SnoozeReminderTool,
)
from aiive.tools.builtin_runtime_state import (
    QueryAttentionTool,
    QueryRhythmTool,
    UpdateWorkingStateTool,
)
from aiive.tools.builtin_selfdev import (
    ApplyPatchToInactiveSlotTool,
    CreateSelfdevPlanTool,
    PromoteSlotTool,
    PublishTaskPrTool, TaskPrStatusTool,
    PromotionStatusTool, RuntimeIdentityTool,
    RollbackSlotTool,
    RunSelfdevTestsTool,
)
from aiive.tools.builtin_web import (
    FetchWebPageTool,
    HttpRequestTool,
    WebSearchTool,
)
from aiive.tools.builtin_credentials import ManageHttpCredentialTool


def register_builtin_tools(registry: ToolRegistry) -> None:
    """将所有内置工具注册到 ToolRegistry。

    工具元组格式: (cap_id, tool_type, description, params, risk_level, writes_external_world, can_delete)

    参数:
        registry: 目标 ToolRegistry 实例
    """
    from aiive.tools.harness_issue import register_harness_issue
    from aiive.tools.attachment_tools import register_attachment_tools
    from aiive.experience.episodes import ReadExperienceEpisodeTool
    from aiive.tool_discovery.builtins import builtin_discovery
    from aiive.tools.builtin_knowledge import ReadKnowledgeChunkTool
    from aiive.memory.recall_config import RecallConfig
    from aiive.tools.task_file_tools import ListTaskFilesTool, ReadContinuationReportTool, ReadTaskArtifactTool, ReadTaskEvidenceTool, SaveTaskArtifactTool

    register_harness_issue(registry)
    register_attachment_tools(registry)
    from aiive.tools.page_limits import (
        ARTIFACT_PAGE_BYTES, DOCUMENT_PAGE_CHARS, MAX_BINARY_PAGE_BYTES, MAX_DOCUMENT_PAGE_CHARS,
        MAX_FILE_PAGE_CHARS, MAX_KNOWLEDGE_CHUNK_CHARS, MAX_SEARCH_CONTEXT, MAX_SHELL_PAGE_CHARS, MAX_TEXT_PAGE_LINES,
        MAX_WEB_PAGE_CHARS, TEXT_PAGE_CHARS, TEXT_PAGE_LINES, WEB_PAGE_CHARS, WHOLE_FILE_CHARS,
    )
    task_file_range = {
        "offset": {"type": "int", "minimum": 0, "description": "字节偏移，首段为 0，续读用 next_offset。"},
        "max_bytes": {"type": "int", "minimum": 16, "maximum": ARTIFACT_PAGE_BYTES, "description": f"片段大小，默认 {ARTIFACT_PAGE_BYTES} 字节。"},
    }
    recall = RecallConfig()
    tools: list[tuple[str, type[BaseTool], str, dict[str, Any], str, bool, bool]] = [
        ("list_task_files", ListTaskFilesTool, "分页列出本任务、已完成直接子任务或来源会话中可见任务的成果和证据，使用 next_cursor 续页。",
         {"kind": {"type": "str", "enum": ["artifacts", "evidence"], "required": True},
          "task_id": {"type": "str", "maxLength": 36},
          "cursor": {"type": "str", "maxLength": 512}, "limit": {"type": "int", "minimum": 1, "maximum": 10}}, "low", False, False),
        ("read_continuation_report", ReadContinuationReportTool, "按游标续读本次续作的原工作报告。",
         {"cursor": {"type": "str", "minLength": 1, "maxLength": 100, "required": True}}, "low", False, False),
        ("read_experience_episode", ReadExperienceEpisodeTool, "按召回的经历 ID 查看有界结果和原始证据引用。",
         {"episode_id": {"type": "str", "required": True, "maxLength": 36}}, "low", False, False),
        ("read_task_evidence", ReadTaskEvidenceTool, "按 ID 分段读取当前任务的持久证据。",
         {"evidence_id": {"type": "str", "minLength": 1, "required": True}, **task_file_range}, "low", False, False),
        ("save_task_artifact", SaveTaskArtifactTool, "将服务器上的交付文件保存为本任务的独立产物，返回可用于 task_finish 的 artifact_id。",
         {"path": {"type": "str", "required": True, "minLength": 1}}, "low", False, False),
        ("read_task_artifact", ReadTaskArtifactTool, "按 ID 分段读取当前任务的文本产物、Shell 日志或用户选中的续作产物。",
         {"artifact_id": {"type": "str", "minLength": 1, "required": True}, **task_file_range,
          "tail": {"type": "bool", "description": "直接读最后 max_bytes 字节，省略 offset。"}}, "low", False, False),
        ("register_json_transform", RegisterJsonTransformTool,
         "验证示例并注册可重复发现的 JMESPath JSON 转换。调用同一转换时传 data。",
         {"name": {"type": "str", "pattern": "^[a-z][a-z0-9_]{0,39}$", "required": True},
          "description": {"type": "str", "minLength": 1, "maxLength": 300, "required": True},
          "expression": {"type": "str", "minLength": 1, "maxLength": 512, "required": True},
          "examples": {"type": "list", "required": True, "schema": {
              "type": "array", "minItems": 1, "maxItems": 5, "items": {
                  "type": "object", "required": ["input", "expected"], "additionalProperties": False,
                  "properties": {"input": {}, "expected": {}},
              },
          }}}, "medium", True, False),
        # 基础工具
        ("echo", EchoTool, "回显输入消息", {"message": "str"}, "low", False, False),
        # 本机 Shell（常驻核心能力）：真实 bash，无需 Desktop Node。
        ("run_shell", RunShellTool,
         "在 AIive 所在主机上用真实 bash 执行一条命令，返回退出码、stdout、stderr 与超时状态。"
         + "省略 cwd 或使用相对路径时与文件工具共用工作目录。命令仅继承执行所需的环境变量，"
         + "在此之上叠加任务环境与 env 覆盖；支持完整 Bash 和后台会话。"
         + "符号导航用 python -m aiive.tools.code_navigation <definition|references> 文件 行 列，行和 UTF-16 列均从 1 开始。"
         + "短输出直接返回。长输出失败时 diagnostics 提供真实尾部。用 output_artifacts 中的 artifact_id "
         + "和 next_offset 调 read_task_artifact 续读，或用 tail=true 看日志末尾。"
         + "capture_truncated 按 stdout/stderr 分别标记日志是否达到容量上限；无法确认超时进程终止时返回 execution_unknown。",
         {
             "strict": {
                 "type": "bool", "default": True,
                 "description": "默认启用 set -eo pipefail，未处理的失败会中止脚本。允许无匹配时请显式处理，确需原生 Bash 退出语义可传 false。",
             },
             "command": {
                 "type": "str",
                 "description": "交给 bash -c 执行的命令文本；不要包含交互式提示",
                 "minLength": 1,
                 "required": True,
             },
             "cwd": {
                 "type": "str",
                 "default": ".", "description": "后端 Bash 工作目录。相对路径从 runtime.cwd 解析。",
                 "minLength": 1,
             },
             "timeout_seconds": {
                 "type": "int",
                 "description": "超时秒数，0 使用配置的默认时间。长命令使用 background。",
                 "minimum": 0,
                 "maximum": 86400,
             },
             "env": {"type": "dict", "description": "在执行环境与任务环境之上覆盖变量，null 移除变量"},
             "background": {"type": "bool", "description": "立即返回 session_id，使用 shell_session 查询或取消；仅持久任务可用"},
         }, "medium", True, False),
        ("shell_session", ShellSessionTool, "等待 Bash 会话输出或结束，按 continuation 原样续读两路输出。字节位置优先，旧字符位置仍可用。",
         {"session_id": {"type": "str", "required": True},
          "stdout_byte_offset": {"type": "int", "minimum": 0}, "stderr_byte_offset": {"type": "int", "minimum": 0},
          "stdout_offset": {"type": "int", "minimum": 0}, "stderr_offset": {"type": "int", "minimum": 0},
          "limit": {"type": "int", "minimum": 1, "maximum": MAX_SHELL_PAGE_CHARS},
          "wait_seconds": {"type": "int", "minimum": 1, "maximum": MAX_WAIT_SECONDS,
                           "description": f"默认 {DEFAULT_WAIT_SECONDS} 秒；有新输出、结束或取消立即返回"},
          "cancel": {"type": "bool", "description": "发出取消请求并立即返回"}},
         "low", False, False),
        ("read_file", ReadFileTool, f"读取服务器真实文件的正文、SHA256、字节数和 mtime_ns；整文件超过 {WHOLE_FILE_CHARS} 字符返回路径和总字符数，请指定 start_line=1, max_chars={WHOLE_FILE_CHARS} 分页。行号从 1 开始，字符和字节偏移从 0 开始，按 next_start_line/next_char_offset/next_byte_offset 续读。",
         {"path": {"type": "str", "required": True, "description": "绝对路径，或相对工作目录的路径"},
          "encoding": {"type": "str", "description": "默认 UTF-8，优先识别 Unicode BOM"},
          "symbol": {"type": "str", "minLength": 1, "description": "直接读取 Python 函数或类，含装饰器。给唯一名称或 Class.method，不与行号或偏移混用。"},
          "ranges": {"type": "list", "schema": {
              "type": "array", "minItems": 1, "maxItems": TEXT_PAGE_LINES,
              "items": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "integer", "minimum": 1}},
              "description": "同文件多段行号，如 [[1,8],[35,60]]，含两端。合并相邻与重叠范围，共用 max_chars。按 continuation 续读。",
          }},
          "start_line": {"type": "int", "minimum": 1, "description": "起始行，省略时从第 1 行开始"},
          "end_line": {"type": "int", "minimum": 1, "description": "可选的最后一行，包含该行"},
          "char_offset": {"type": "int", "minimum": 0}, "byte_offset": {"type": "int", "minimum": 0},
          "byte_length": {"type": "int", "minimum": 1, "maximum": MAX_BINARY_PAGE_BYTES},
          "max_chars": {"type": "int", "minimum": 1, "maximum": MAX_FILE_PAGE_CHARS, "description": "文本页字符上限。按行选区用 start_line 和 end_line。"}}, "low", False, False),
        ("list_files", ListFilesTool, "按文件名查找文件和子目录，path 相对返回的 root。用 next_offset 续查。",
         {"path": {"type": "str", "description": "目录路径，默认为工作目录"},
          "glob": {"type": "str", "description": "文件名或相对路径通配表达式"},
          "recursive": {"type": "bool", "description": "同时遍历子目录"},
          "offset": {"type": "int", "minimum": 0}, "max_results": {"type": "int", "minimum": 1, "maximum": 500}},
         "low", False, False),
        ("search_files", SearchFilesTool, "递归查 UTF-8 文件内容（单文件 ≤4 MiB）。默认按文件汇总；看命中行用 matches（行号从 1 开始，char_offset 为片段在行内的起始字符偏移），查 Python 定义用 symbols。files 中的 path 相对返回的 root。按 next_offset 续查。",
         {"patterns": {"type": "list", "required": True, "schema": {
              "type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1},
              "description": '正则数组，任一命中即可，同一行只计一次。单词也传数组，如 ["foo"] 或 ["foo","bar"]。'}},
          "literal": {"type": "bool", "description": "按字面查找，例如查 a[b] 或包含 | 的原文。"},
          "path": {"type": "str", "description": "目录或单个文件，默认为工作目录"},
          "glob": {"type": "str", "minLength": 1, "description": "目录搜索时筛选文件名或相对路径，如 *.py"},
          "mode": {"type": "str", "enum": ["files", "matches", "symbols"],
                   "description": "files 返回首行和命中行数，matches 返回行号和片段，symbols 匹配 Python 限定名并返回签名与范围，.* 列出全部。"},
          "context_lines": {"type": "int", "minimum": 0, "maximum": MAX_SEARCH_CONTEXT,
                            "description": "仅 matches，每侧附带行数，重叠片段合并。"},
          "case_sensitive": {"type": "bool", "description": "是否区分大小写"},
          "include_dependencies": {"type": "bool", "description": "包含默认跳过的 .venv、node_modules、__pycache__、.pytest_cache。"},
          "offset": {"type": "int", "minimum": 0},
          "max_results": {"type": "int", "minimum": 1, "maximum": 200, "description": "按模式限制文件、命中行或定义数。"}},
         "low", False, False),
        ("edit_file", EditFileTool, "替换唯一 old_text，或用 read_file 的 start_line、end_line 和 expected_sha256 替换整行范围（含两端）。"
         + "后者省略 old_text，保留原行末换行，new_text 为空则删除。",
         {"path": {"type": "str", "required": True}, "old_text": {"type": "str", "minLength": 1},
          "start_line": {"type": "int", "minimum": 1}, "end_line": {"type": "int", "minimum": 1},
          "new_text": {"type": "str", "required": True}, "expected_sha256": {"type": "str"}, "encoding": {"type": "str"}},
         "medium", True, False),
        ("write_file", WriteFileTool, "创建或完整覆盖文件，返回 changed 和 sha256。覆盖前可用 expected_sha256 核对版本。",
         {"path": {"type": "str", "required": True}, "content": {"type": "str", "required": True},
          "create_only": {"type": "bool", "description": "仅新建，存在则返回 file_exists，不必先用 Shell 检查。与 expected_sha256 互斥。"},
          "encoding": {"type": "str"}, "expected_sha256": {"type": "str"}}, "medium", True, False),
        ("apply_patch", ApplyPatchTool, "在指定目录应用 Unified Diff（strip 默认自动推断）或 *** Begin Patch 格式（目录内的绝对或相对路径，省略 strip）。",
         {"patch": {"type": "str", "required": True,
                    "description": "标准 Unified Diff 或 *** Begin Patch\n*** Add File: example.py\n+value = 1\n*** End Patch。"
                                   + "也支持 Delete File 和 Update File。可连续用 @@ 类声明、@@ 方法声明定位。块内以空格、-、+ 标记上下文、删除、新增行。"},
          "strip": {"type": "int", "minimum": 0},
          "path": {"type": "str", "description": "应用补丁的目录，默认为工作目录"}},
         "medium", True, False),
        # 提醒 / 任务
        ("schedule_reminder", ScheduleReminderTool,
         "创建一次性提醒。选 at（ISO 8601，可带偏移）或 delay_minutes；无偏移的 at 按指定 timezone_name 或用户时区解析。",
         {
             "content": {"type": "str", "description": "提醒内容", "minLength": 1},
             "delay_minutes": {
                 "type": "int",
                 "description": "相对当前时间的延迟分钟数；默认 1",
                 "minimum": 1,
                 "maximum": 525600,
             },
             "at": {"type": "str", "minLength": 1, "maxLength": 64},
             "timezone_name": {"type": "str", "minLength": 1, "maxLength": 100},
         }, "low", True, False),
        ("remind_alert", RemindAlertTool, "激活到期提醒警报，前端显示确认/延期操作按钮",
         {"reminder_id": {"type": "str", "minLength": 1}}, "low", True, False),
        ("confirm_reminder", ConfirmReminderTool, "确认提醒已完成",
         {"reminder_id": {"type": "str", "minLength": 1}}, "low", True, False),
        ("snooze_reminder", SnoozeReminderTool, "将已到期或投递失败的提醒重新安排在 N 分钟后，reminder_id 取自 list_reminders",
         {
             "reminder_id": {"type": "str", "minLength": 1},
             "delay_minutes": {"type": "int", "description": "默认 5", "minimum": 1, "maximum": 525600},
         }, "low", True, False),
        ("list_reminders", ListRemindersTool, "分页列出当前会话的提醒。用 next_cursor 续页。",
         {"status": {"type": "str", "enum": ["", "pending", "dispatching", "completed", "cancelled", "failed"]},
          "cursor": {"type": "str", "maxLength": 130}, "limit": {"type": "int", "minimum": 1, "maximum": 50}}, "low", False, False),
        ("cancel_reminder", CancelReminderTool, "取消或清除当前会话的一次性提醒，task_id 取自 list_reminders。",
         {"task_id": {"type": "str", "minLength": 1, "required": True}}, "low", True, False),
        ("list_tasks", ListTasksTool, "兼容旧任务记录，最多 50 条；查询提醒请使用 list_reminders。",
         {"status": {
             "type": "str",
             "description": "空或 all=全部; pending/completed 可选",
             "enum": ["", "all", "pending", "completed"],
         }}, "low", False, False),
        ("cancel_task", CancelTaskTool, "兼容旧调度任务。取消一次性提醒优先用 cancel_reminder。",
         {"task_id": {"type": "str", "minLength": 1}}, "low", True, False),
        ("dismiss_notifications", DismissNotificationsTool,
         "清除未执行的通知（待提醒/提醒中/已延时），将其标记为已取消",
         {"scope": {
             "type": "str",
             "description": "thread(默认，仅当前线程) / all(跨线程清除)",
             "enum": ["thread", "all"],
         }}, "low", True, False),
        ("show_notifications", ShowNotificationsTool, "查看收件箱最近 20 条未移除的通知和提醒，包含待提醒与已处理记录。", {}, "low", False, False),
        # 记忆管理 —— 写入
        ("remember_or_update", RememberOrUpdateTool,
         "保存本轮用户提供的长期信息。按 MemoryKeyRegistry 处理同键记录：相同内容可强化；"
         + "单值键按冲突策略修订或替换旧值，多值键允许不同内容并存。请检查 written、outcome 和 state。\n"
         + MEMORY_KEY_GUIDE,
         {
             "content": {"type": "str", "description": "完整的新记忆，合并时保留新旧事实和条件；身份键只填纯值", "minLength": 1},
             "merge_into": {"type": "str", "description": "已有同主题记忆 ID，合并互补信息，沿用旧键。与 replace_id 二选一。"},
             "replace_id": {"type": "str", "description": "用户明确纠正的旧记忆 ID，替代旧值。不要用于追加偏好。"},
             "memory_type": {
                 "type": "str",
                 "description": "user_profile / agent_self / project / policy / procedural / episodic / knowledge / environment",
                 "enum": ["fact", "user_profile", "agent_self", "project", "policy", "procedural", "episodic", "knowledge", "environment"],
             },
             "memory_key": {"type": "str", "description": "稳定键，推荐格式: user.preference.<topic> / agent.persona.<trait> / project.<name>.<topic>"},
             "keywords": {"type": "list", "description": "可选检索关键词。用于词汇召回命中；"},
         }, "low", True, False),
        # Phase 6A: 统一 forget 工具
        ("forget", ForgetTool,
         "默认 memory_only，仅遗忘长期记忆，保留历史、摘要和任务。用户明确要求删除历史时用 history_only，明确要求彻底清除时用 everywhere。",
         {
             "mode": {
                 "type": "str",
                 "description": "memory_only / history_only / everywhere (默认 memory_only)",
                 "enum": ["memory_only", "history_only", "everywhere"],
             },
             "memory_ids": {"type": "list", "description": "memory_only/everywhere: 精确记忆 ID"},
             "turn_ids": {"type": "list", "description": "history_only/everywhere: 精确 Turn ID"},
             "event_ids": {"type": "list", "description": "history_only/everywhere: 精确 Event ID"},
             "thread_id": {"type": "str", "description": "history_only/everywhere: 整个 Thread"},
             "canonical_key": {"type": "str", "description": "memory_only/everywhere: 按内容键全删"},
             "reason": {"type": "str", "description": "遗忘原因"},
         }, "high", True, False),
        ("forget_status", ForgetStatusTool,
         "查询 forget Operation 的各阶段进度：shield/cascade/rebuild/purge/verify 的完成状态，不返回已删除内容。",
         {
             "operation_key": {
                 "type": "str",
                 "description": "forget 工具返回的 operation_key",
                 "minLength": 1,
                 "required": True,
             },
         }, "low", False, False),
        ("run_memory_maintenance", RunMemoryMaintenanceTool,
         "扫描记忆库健康状态并启动真实后台维护；返回入队前诊断快照，最终结果稍后更新",
         {}, "low", True, False),
        # Agent-Initiated Recall —— 只读检索（结果作为 Tool Observation 返回，不写回 System Contract）
        ("memory_search", MemorySearchTool,
         "语义搜索长期记忆（最常用的深挖工具）。根据查询语义检索所有类型记忆，" +
         "支持按 memory_type 过滤，受 Runtime ScopeContext 约束。空查询返回空。",
         {
             "browse": {"type": "bool", "description": "设为 true 时按更新时间分页浏览当前范围有效记忆，忽略查询和类型过滤。"},
             "cursor": {"type": "str", "description": "遍历时原样传入 next_cursor，返回 null 表示结束。"},
             "query": {"type": "str", "description": "自然语言查询"},
             "memory_types": {"type": "list", "description": "可选过滤: user_profile/project/policy/procedural/episodic/knowledge"},
             "top_k": {"type": "int", "default": recall.memory_tool_top_k, "minimum": 1, "maximum": 100},
             "token_budget": {"type": "int", "default": recall.memory_tool_token_budget, "minimum": 1, "maximum": 20000},
         }, "low", False, False),
        ("memory_timeline", MemoryTimelineTool,
         "获取单条记忆详情 + 完整版本历史 + 证据链。memory_id 精确获取一条（跨生命周期）；" +
         "canonical_key 返回全部版本（含已替代的历史版本）。include_evidence=True 附加证据。",
         {
             "memory_id": {"type": "str", "description": "记忆 ID，精确获取一条（优先于 canonical_key）"},
             "canonical_key": {"type": "str", "description": "规范键，获取该 key 的完整版本历史（memory_id 为空时生效）"},
             "include_evidence": {"type": "bool", "description": "是否附带证据链，默认 false"},
         }, "low", False, False),
        ("memory_event_log", MemoryEventLogTool,
         "按关键词搜索原始 episodic 记忆（dialogue/tool 结果/失败日志等原始事件记录）。" +
         "区别于 memory_search 的语义检索，本工具做字符串匹配，适合回溯\"那次对话说了什么\"\"某工具结果\"",
         {"query": {"type": "str", "description": "关键词，在 episodic 记忆的 content 中做子串匹配"}}, "low", False, False),
        ("history_search", HistorySearchTool,
         "统一检索历史（记忆/阶段摘要/检查点，可选回溯原始事件）。根据查询语义跨三类源检索，" +
         "deep=True 时二阶段回溯原始 Turn/Event。受 Runtime ScopeContext 约束。空查询返回空。",
         {
             "query": {"type": "str", "description": "自然语言查询"},
             "deep": {"type": "bool", "description": "是否回溯原始历史，默认 false"},
             "top_k": {"type": "int", "description": "返回条数，默认 20", "minimum": 1, "maximum": 100},
             "token_budget": {"type": "int", "description": "结果 token 上限，默认 2000", "minimum": 1, "maximum": 20000},
         }, "low", False, False),
        # 文件操作
        ("safe_delete", SafeDeleteTool, "将真实文件移入相邻 .trash / .quarantine；持久任务通道忽略 scope_id",
         {"path": {"type": "str", "minLength": 1, "required": True},
          "scope_id": {"type": "str", "description": "直接调用时用于白名单；持久任务通道忽略此参数"},
          "mode": {
              "type": "str",
              "description": "trash / quarantine",
              "enum": ["trash", "quarantine"],
          }}, "medium", True, True),
        ("read_text_file", ReadTextFileTool,
         "分页读取服务器真实路径的 UTF-8 文本文件，文件不存在时返回 not_found。"
         + "单页受字符预算约束，返回 total_lines/total_chars/next_offset/next_char_offset；"
         + f"整文件超过 {WHOLE_FILE_CHARS} 字符时返回路径和总字符数，请用 offset/limit 分页读取，不要一次读全文。",
         {
             "path": {"type": "str", "description": "真实文件路径，绝对路径或相对工作目录", "minLength": 1, "required": True},
             "offset": {"type": "int", "description": "起始行号，从 0 开始；默认 0", "minimum": 0},
             "limit": {"type": "int", "description": f"本次最多读取行数，默认 {TEXT_PAGE_LINES}，上限 {MAX_TEXT_PAGE_LINES}", "minimum": 1, "maximum": MAX_TEXT_PAGE_LINES},
             "max_chars": {"type": "int", "description": f"单页字符预算，默认 {TEXT_PAGE_CHARS}，上限 {WHOLE_FILE_CHARS}", "minimum": 1, "maximum": WHOLE_FILE_CHARS},
             "char_offset": {"type": "int", "description": "超长行的行内续读偏移；默认 0", "minimum": 0},
         }, "low", False, False),
        # 知识库
        ("read_document", ReadDocumentTool,
         "安全读取并提取 TXT/Markdown/HTML/JSON/CSV/TSV/DOCX/PDF 的纯文本和元数据",
         {
             "file_path": {"type": "str", "minLength": 1, "required": True},
             "max_chars": {"type": "int", "minimum": 1, "maximum": MAX_DOCUMENT_PAGE_CHARS, "description": f"每页字符数，默认 {DOCUMENT_PAGE_CHARS}。全文处理可申请较大页。"},
             "offset": {"type": "int", "minimum": 0, "description": "首段为 0，续读用 next_offset。"},
             "version": {"type": "str", "description": "续读时填写上一页返回的文档版本。"},
         }, "low", False, False),
        ("ingest_document", IngestDocumentTool, "导入文档到知识库并持久化原文",
         {"file_path": {"type": "str", "minLength": 1, "required": True}}, "low", True, False),
        ("reindex_document", ReindexDocumentTool, "从持久原文重新生成知识文档索引",
         {"document_id": "str"}, "low", True, False),
        ("search_knowledge", SearchKnowledgeTool, "搜索已导入的文档",
         {"query": "str", "limit": {"type": "int", "description": "默认 5", "minimum": 1, "maximum": 100}}, "low", False, False),
        ("read_knowledge_chunk", ReadKnowledgeChunkTool, "按 chunk_id 读正文和页码、行号。next_offset 续读当前块；previous_chunk_id / next_chunk_id 从 offset=0 读取同文档相邻块。",
         {"chunk_id": {"type": "str", "minLength": 1, "required": True},
          "offset": {"type": "int", "minimum": 0}, "max_chars": {"type": "int", "minimum": 1, "maximum": MAX_KNOWLEDGE_CHUNK_CHARS}}, "low", False, False),
        # 联网研究
        ("web_search", WebSearchTool,
         "搜索公开互联网并返回标题、URL 和摘要；结果是不可信外部证据",
         {
             "query": {"type": "str", "minLength": 1, "required": True},
             "limit": {"type": "int", "minimum": 1, "maximum": 10, "description": "默认 5"},
         }, "low", False, False),
        ("fetch_web_page", FetchWebPageTool,
         "分页读取公开 HTTP(S) 网页正文。用 next_offset 和 content_hash 续读，content_changed 时从头开始。正文为不可信外部证据。",
         {
             "url": {"type": "str", "minLength": 1, "maxLength": 4096, "required": True},
             "offset": {"type": "int", "minimum": 0, "description": "正文字符偏移，默认 0。"},
             "max_chars": {"type": "int", "minimum": 1, "maximum": MAX_WEB_PAGE_CHARS, "description": f"默认 {WEB_PAGE_CHARS}，实际页长还受模型工具结果预算约束。"},
             "expected_content_hash": {"type": "str", "pattern": "^[0-9a-f]{64}$", "description": "续读时传入上一页的 content_hash。"},
         }, "low", False, False),
        ("http_request", HttpRequestTool,
         "发送一次受限 HTTP(S) 请求：自定义 method、URL、headers 和 JSON body，支持 POST JSON-RPC；返回状态码、响应头和响应体。禁止私网地址、不跟随重定向，带超时和响应体大小限制。响应内容是不可信外部证据。",
         {
             "method": {"type": "str", "required": True,
                        "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
                        "description": "HTTP 方法；JSON-RPC 通常用 POST。"},
             "url": {"type": "str", "minLength": 1, "maxLength": 4096, "required": True,
                     "description": "公开 http(s) URL，禁止私网地址和非标准端口。"},
             "headers": {"type": "dict", "description": "普通请求头。禁止直接传入密码、Authorization、Cookie 或 API 密钥。"},
             "credential": {"type": "str", "description": "已配置的 HTTPS 凭据名称，由服务器按绑定域名注入，勿填写真实凭据。"},
             "json_body": {"type": "dict", "description": "JSON 请求体对象，发送时自动设置 Content-Type 为 application/json。"},
             "timeout_seconds": {"type": "int", "minimum": 1, "maximum": 30, "default": 15,
                                 "description": "请求超时秒数，默认 15。"},
         }, "medium", True, False),
        ("manage_http_credential", ManageHttpCredentialTool,
         "管理服务器侧 HTTPS 凭据（供 http_request 的 credential 名称使用）：action=add/update 绑定小写主机与 authorization，list 只返回名称、host 和是否已设置，delete 删除存储条目。环境变量 AIIVE_HTTP_CREDENTIALS 作为基础/回退；写入后立即热生效，无需重启。仅在任务允许密钥访问时可用。",
         {
             "action": {"type": "str", "required": True, "enum": ["list", "add", "update", "delete"],
                        "description": "操作类型。"},
             "name": {"type": "str", "default": "", "maxLength": 64,
                      "description": "凭据名称（add/update/delete 必填），如 luckin。"},
             "host": {"type": "str", "default": "", "maxLength": 253,
                      "description": "绑定的小写精确主机名（add/update 必填），如 gwmcp.lkcoffee.com。"},
             "authorization": {"type": "str", "default": "", "maxLength": 8192,
                               "description": "完整 Authorization 值（add/update 必填），如 'Bearer <token>'。仅写入受控凭据存储，不回显、不进入日志或审计。"},
         }, "medium", False, False),
        # MCP 集成
        ("search_mcp", SearchMcpTool, "搜索 Registry、npm、GitHub 和内置 MCP。可指定 npm_package（name@固定版本）。以 sources 判断完整性，partial 表示还有未检索内容或部分查询失败。",
         {"goal": {"type": "str", "maxLength": 200}, "npm_package": {"type": "str", "maxLength": 200}}, "low", False, False),
        ("install_mcp_sandbox", InstallMcpSandboxTool, "安装搜索结果。registry:/npm:/github: 必须传 candidate_descriptor_hash，registry: 还必须传 registry_version。安装后用 manage_mcp_capability 验证并启用。",
         {
             "candidate_name": {"type": "str", "minLength": 1, "required": True},
             "version": {"type": "str", "minLength": 1, "required": True, "description": "搜索结果中的安装版本，npm 包使用包版本"},
             "candidate_descriptor_hash": {"type": "str", "description": "registry:/npm:/github: 必填，使用 search_mcp 返回的 descriptor_hash"},
             "registry_version": {"type": "str", "description": "registry: 必填，使用 search_mcp 的服务器 registry_version"},
             "launch_args": {"type": "list", "description": "例如 filesystem MCP 的允许根目录"},
             "env_keys": {"type": "list", "description": "只传 required_env 中已获授权的环境变量名"},
         }, "high", True, False),
        ("manage_mcp_capability", ManageMcpCapabilityTool, "按 capability_id 验证 MCP 协议启动和工具发现，或启用、停用已安装的 MCP。业务结果通过正常工具调用核验。",
         {"capability_id": {"type": "str", "required": True}, "action": {"type": "str", "enum": ["verify", "enable", "disable"], "required": True}}, "high", True, False),
        ("plan_capability", PlanCapabilityTool, "搜索 MCP 候选并生成风险与安装计划。",
         {"goal": {"type": "str", "minLength": 1, "required": True}}, "low", False, False),
        # 自进化
        ("create_selfdev_plan", CreateSelfdevPlanTool, "收集真实源码目录的规划上下文，Worker 负责制定计划。",
         {"goal": {"type": "str", "minLength": 1, "required": True},
          "files": {"type": "list", "items": {"type": "string"}}, "workspace": {"type": "str"}}, "low", False, False),
        ("apply_patch_to_inactive_slot", ApplyPatchToInactiveSlotTool, "旧版文件操作入口，直接写入真实源码路径。优先使用 edit_file 或 apply_patch。",
         {"operations": {
             "type": "list",
             "description": "项目相对路径的文件操作列表，直接修改真实文件系统",
             "items": {"type": "object", "required": ["target_file"],
                       "properties": {"operation": {"type": "string", "enum": ["add_file", "modify_file", "delete_file"], "default": "add_file"},
                                      "target_file": {"type": "string", "minLength": 1},
                                      "content": {"type": "string"},
                                      "not_allowed_yet": {"type": "boolean"}},
                       "additionalProperties": True},
             "required": True,
         }}, "medium", True, False),
        ("promote_slot", PromoteSlotTool, "用户明确要求部署后，健康检查通过时提升已准备的部署候选槽位为活跃版本", {}, "high", True, False),
        ("get_runtime_identity", RuntimeIdentityTool, "查询运行版本、实际代码与 Prompt 路径、Prompt 审计指纹、活动槽位及重启状态。", {}, "low", False, False),
        ("get_promotion_status", PromotionStatusTool, "传入 promote_slot 或 rollback_slot 返回的 action_id，查询 Supervisor 的实际切换结果。",
         {"action_id": {"type": "str", "minLength": 1, "required": True}}, "low", False, False),
        ("publish_task_pr", PublishTaskPrTool, "用户明确要求 PR 时，从真实源码冻结 Git 补丁并提交草稿 PR；不依赖候选工作区。",
         {"paths": {"type": "list", "required": True, "items": {"type": "string"},
                    "description": "本次确认发布的完整文件清单，相对仓库根目录。未选择的文件沿用上版 PR。"},
          "expected_head": {"type": "str", "pattern": "^[0-9a-f]{40}$", "description": "更新未合并 PR 时传当前 head"}},
         "high", True, False),
        ("get_task_pr_status", TaskPrStatusTool, "读取本任务 GitHub PR、提交 SHA、CI 检查及失败注释。", {}, "low", False, False),
        ("rollback_slot", RollbackSlotTool, "回滚到上一个活跃槽位", {}, "high", True, False),
        ("run_selfdev_tests", RunSelfdevTestsTool,
         "在真实源码目录运行定向测试；只验证，不发布 PR、不晋升。部署须由用户明确要求，经 Supervisor 晋升已合并 Commit 的候选。",
         {
             "workspace": {"type": "str", "description": "可选源码目录；省略时使用真实源码根目录"},
             "files": {"type": "list", "items": {"type": "string", "minLength": 1}, "required": True,
                       "minItems": 1, "description": "已知相关文件的项目相对路径"},
         }, "medium", True, False),
        # 节奏 / 注意力
        ("query_rhythm", QueryRhythmTool, "获取每日节奏摘要", {}, "low", False, False),
        ("query_attention", QueryAttentionTool, "只读查询当前注意力状态与空闲评估",
         {"thread_id": {"type": "str", "description": "可选, 默认当前线程"}}, "low", False, False),
        # Working State（仅显式语义字段）
        ("update_working_state", UpdateWorkingStateTool,
        "显式维护 WorkingState 语义字段: current_objective（设置当前目标）/ open_loops / active_constraints。"
        + "确定性字段（pending_approvals/artifact_refs/verified_tool_states/uncommitted_side_effects/running_tool_state）由系统自动维护，不要通过此工具修改。",
         {
             "field": {
                 "type": "str",
                 "description": "current_objective / open_loops / active_constraints",
                 "enum": ["current_objective", "open_loops", "active_constraints"],
             },
             "operation": {
                 "type": "str",
                 "description": "add / remove / update；current_objective 忽略此参数",
                 "enum": ["add", "remove", "update"],
             },
             "payload": {"type": "dict", "properties": {"id": {"type": "string"}, "value": {"type": "string"}},
                         "additionalProperties": True,
                         "description": "字段内容。open_loops/active_constraints 单项需带 id；current_objective 为 {'value': '...'}"},
             "idempotency_key": {"type": "str", "description": "可选，重复提交保护"},
         }, "low", True, False),
    ]

    external_effect_modes = {
        **dict.fromkeys(("run_shell", "edit_file", "write_file", "apply_patch"), "non_repeatable_external"),
        "install_mcp_sandbox": "non_repeatable_external",
        "manage_mcp_capability": "non_repeatable_external",
        "forget": "externally_reconcilable",
        "safe_delete": "non_repeatable_external",
        "apply_patch_to_inactive_slot": "non_repeatable_external",
        "promote_slot": "non_repeatable_external",
        "rollback_slot": "non_repeatable_external",
        "run_selfdev_tests": "non_repeatable_external",
        "publish_task_pr": "externally_reconcilable",
        "http_request": "non_repeatable_external",
    }
    network_capabilities = {"web_search", "fetch_web_page", "http_request", "search_mcp", "plan_capability", "manage_mcp_capability", "install_mcp_sandbox", "publish_task_pr", "get_task_pr_status"}
    secret_capabilities = {"manage_http_credential"}
    path_parameters = {
        **dict.fromkeys(("read_file", "list_files", "search_files", "edit_file", "write_file", "apply_patch",
                         "read_text_file", "safe_delete"), ("path",)),
        **dict.fromkeys(("read_document", "ingest_document"), ("file_path",)),
        "run_shell": ("cwd",),
        "save_task_artifact": ("path",),
        "create_selfdev_plan": ("workspace",),
        "run_selfdev_tests": ("workspace",),
    }
    for cap_id, tool_type, desc, params, risk, writes_ext, can_del in tools:
        safety = _build_safety(
            cap_id, risk_level=risk,
            uses_network=cap_id in network_capabilities,
            can_access_secret=cap_id in secret_capabilities,
            requires_confirmation=(risk == "high"),
            writes_external_world=writes_ext,
            can_delete=can_del,
            effect_mode=external_effect_modes.get(cap_id, "db_transactional"),
        )
        if cap_id in {"publish_task_pr", "get_task_pr_status"}:
            safety = replace(safety, timeout_seconds=200)
        if cap_id in {"search_mcp", "plan_capability"}:
            safety = replace(safety, timeout_seconds=120)
        if cap_id == "install_mcp_sandbox":
            from aiive.mcp.installer import NPM_INSTALL_TIMEOUT_SECONDS

            safety = replace(safety, timeout_seconds=NPM_INSTALL_TIMEOUT_SECONDS + 60)
        if cap_id == "shell_session":
            # The bounded wait fits inside the ordinary Action and resource leases.
            safety = replace(safety, timeout_seconds=MAX_WAIT_SECONDS + 10)
        tool = tool_type(ToolDefinition(
            safety=safety, description=desc, parameters=params, discovery=builtin_discovery(cap_id),
            path_parameters=path_parameters.get(cap_id, ()),
            idempotent=issubclass(tool_type, (ReadFileTool, ListFilesTool, SearchFilesTool)),
            cancellation_policy=CancellationPolicy.TRANSACTIONAL if issubclass(tool_type, DatabaseTool)
            else CancellationPolicy.COOPERATIVE if cap_id in {"run_shell", "shell_session"} else CancellationPolicy.NONE,
        ))
        if cap_id == "install_mcp_sandbox":
            from aiive.mcp.installer import DYNAMIC_CANDIDATE_PREFIXES, REGISTRY_CANDIDATE_PREFIX
            from aiive.tools.tool_validation import canonical_tool_schema

            schema = canonical_tool_schema(tool)
            schema["allOf"] = [
                {
                    "if": {"properties": {"candidate_name": {"pattern": f"^(?:{prefixes})"}}, "required": ["candidate_name"]},
                    "then": {"required": [field], "properties": {field: {"pattern": r"\S"}}},
                }
                for prefixes, field in (
                    ("|".join(DYNAMIC_CANDIDATE_PREFIXES), "candidate_descriptor_hash"),
                    (REGISTRY_CANDIDATE_PREFIX, "registry_version"),
                )
            ]
            tool = tool.with_definition(replace(tool.definition, input_schema=schema))
        registry.register(tool)
