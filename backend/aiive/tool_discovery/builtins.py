"""Explicit discovery namespaces for the backend's built-in Worker tools."""
from dataclasses import replace

from aiive.tool_discovery.documents import DiscoveryMetadata

_GROUPS = (
    ("attachments", "对话附件", "浏览、搜索和分段读取对话附件",
     ("list_thread_attachments", "read_attachment")),
    ("task-files", "任务成果", "查找和读取当前任务的证据、成果与日志",
     ("read_continuation_report", "list_task_files", "read_task_evidence", "read_task_artifact", "save_task_artifact", "read_experience_episode")),
    ("utilities", "后端实用工具", "回显消息、运行后端命令或操作文件",
     ("echo", "register_json_transform", "run_shell", "shell_session", "read_file", "list_files", "search_files",
      "edit_file", "write_file", "apply_patch", "safe_delete", "read_text_file")),
    ("reminders", "提醒与通知", "创建、确认或取消提醒，管理通知和旧调度任务",
     ("schedule_reminder", "remind_alert", "confirm_reminder", "snooze_reminder",
      "list_reminders", "cancel_reminder", "list_tasks", "cancel_task",
      "dismiss_notifications", "show_notifications")),
    ("memory", "记忆与历史", "查询和维护长期记忆、会话历史及回忆证据",
     ("remember_or_update", "forget", "forget_status", "run_memory_maintenance",
      "memory_search", "memory_timeline", "memory_event_log", "history_search")),
    ("knowledge", "文档与知识库", "读取文件正文，导入和检索持久化知识库",
     ("read_document", "ingest_document", "reindex_document", "search_knowledge", "read_knowledge_chunk")),
    ("web", "公开网页研究", "搜索公开网页并提取正文",
     ("web_search", "fetch_web_page", "http_request", "manage_http_credential")),
    ("integrations", "MCP 集成管理", "搜索官方 Registry 与内置目录，规划、安装、验证和启用 MCP",
     ("search_mcp", "install_mcp_sandbox", "plan_capability", "manage_mcp_capability")),
    ("selfdev", "AIive 维护", "维护 AIive 源码、定向验证、统一 PR 与部署后核验",
     ("create_selfdev_plan", "apply_patch_to_inactive_slot", "promote_slot",
      "get_promotion_status", "get_runtime_identity", "rollback_slot", "run_selfdev_tests",
      "publish_task_pr", "get_task_pr_status")),
    ("runtime-state", "运行状态", "查询节奏和注意力，记录工作状态",
     ("query_rhythm", "query_attention", "update_working_state", "report_harness_issue")),
)

_NAMESPACES = {
    capability_id: DiscoveryMetadata(f"builtin:{namespace_id}", name, description)
    for namespace_id, name, description, capability_ids in _GROUPS
    for capability_id in capability_ids
}
_DETAILS = {
    "read_document": {
        "aliases": ("文档解析", "document reader"),
        "use_cases": ("从 PDF 或 Word 文件中提取纯文本",),
        "input_concepts": ("PDF", "DOCX", "Markdown", "CSV"),
        "output_concepts": ("纯文本", "文件元数据"),
        "tags": ("document extraction",),
    },
    "web_search": {"aliases": ("上网搜索", "internet search"), "tags": ("web research",)},
    "fetch_web_page": {
        "aliases": ("读取网页正文", "open web page"),
        "output_concepts": ("网页正文", "next_offset", "content_hash"),
        "tags": ("web research", "pagination"),
    },
    "http_request": {
        "aliases": ("HTTP 请求", "调用 API", "JSON-RPC", "api request"),
        "use_cases": ("向公开 HTTP 接口发送自定义方法和请求头", "POST JSON-RPC"),
        "input_concepts": ("HTTP 方法", "URL", "请求头", "JSON body"),
        "output_concepts": ("状态码", "响应头", "响应体"),
    },
    "manage_http_credential": {
        "aliases": ("HTTPS 凭据", "凭据管理", "配置凭据", "api credential", "credentials"),
        "use_cases": ("新增、更新、列出或删除 http_request 使用的 HTTPS 凭据", "无需重启即可热生效"),
        "input_concepts": ("凭据名称", "绑定主机", "Authorization"),
        "output_concepts": ("凭据名称", "绑定主机", "是否已设置"),
    },
    "create_selfdev_plan": {
        "aliases": ("源码调查", "plan a code change", "self improvement"),
        "output_concepts": ("真实源码上下文", "用户目标"),
    },
    "apply_patch_to_inactive_slot": {
        "aliases": ("旧版槽位补丁", "legacy slot patch"),
        "output_concepts": ("部署候选槽位", "已应用操作"),
    },
    "run_selfdev_tests": {
        "aliases": ("AIive 自进化", "定向测试", "targeted tests"),
        "use_cases": ("在真实源码目录运行定向测试并报告执行结果",),
        "output_concepts": ("targeted_test_report", "tests_passed"),
    },
    "promote_slot": {"aliases": ("发布候选", "promote candidate", "switch active slot")},
    "get_promotion_status": {"aliases": ("部署进度", "promotion status", "deployment status")},
    "get_runtime_identity": {
        "aliases": ("运行版本", "runtime identity", "loaded slot"),
        "output_concepts": ("active slot pointer", "deployment state", "prompt fingerprint"),
    },
    "rollback_slot": {"aliases": ("回滚部署", "release rollback", "revert active slot")},
}


def builtin_discovery(capability_id: str) -> DiscoveryMetadata:
    return replace(_NAMESPACES[capability_id], **_DETAILS.get(capability_id, {}))
