"""Outbox job type 目录；不再让 Worker 依赖 memory 子系统配置。"""
from aiive.memory.recall_config import ENABLED_OUTBOX_JOB_TYPES as _LEGACY_TYPES

AGENT_TASK_JOB_TYPES: frozenset[str] = frozenset({"agent_task_run"})
MAIN_AGENT_TASK_TERMINAL = "main_agent_task_terminal"
# 知识库维护：孤儿分块/失效文档/对象引用的幂等清理（复用 Outbox，不另建任务框架）
KNOWLEDGE_JOB_TYPES: frozenset[str] = frozenset({"knowledge_maintenance"})
# 自进化上游：从真实运行证据中发现改进候选（只生成候选，不改代码、不晋升）
IMPROVEMENT_JOB_TYPES: frozenset[str] = frozenset({"improvement_discovery", "experience_capture"})
# 长期目标：规则满足后的一次决策（入队即幂等，重试不重复调用模型）
GOAL_TRIGGER_JOB_TYPES: frozenset[str] = frozenset({
    "goal_trigger_decision",
    # 真实运行事件（任务终态/知识维护/自进化）→ 活动计划匹配，匹配成功才入队决策
    "goal_event_dispatch",
})
ENABLED_OUTBOX_JOB_TYPES: frozenset[str] = (
    _LEGACY_TYPES
    | AGENT_TASK_JOB_TYPES
    | KNOWLEDGE_JOB_TYPES
    | IMPROVEMENT_JOB_TYPES
    | GOAL_TRIGGER_JOB_TYPES
    | {MAIN_AGENT_TASK_TERMINAL}
)

TOOL_OPERATION_TYPES = frozenset({"tool_operation"})
