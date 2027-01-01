"""Worker 控制调用：以原生工具暴露给模型，由 Runtime 直接处理，不生成 AgentAction。"""
from __future__ import annotations

from copy import deepcopy
from typing import Any, ClassVar, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from aiive.core.function_calling import function_definition
from aiive.core.function_spec import FunctionSpec, FunctionSpecs
from aiive.db.models import AgentTask
from aiive.task_runtime.schemas import (
    ControlDecision, HandoffContext, HandoffReference, ReferenceId, ReportNote, TaskInputKey, VerificationClaim, WorkerPlan, WorkerStopReason,
)
from aiive.task_runtime.watch_contract import WATCH_PROPOSAL
from aiive.tool_discovery import DEFAULT_LIMIT, MAX_LIMIT, MAX_QUERY_CHARS
from aiive.tools.registry import CapabilitySafetySchema
from aiive.tools.tool_validation import ToolArgumentIssue, ToolValidationResult, validate_tool_params


class _Args(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")


class ReportArgs(_Args):
    summary: str = Field(min_length=1, pattern=r"\S", description="直接交付给用户的完整正文，支持 Markdown。长篇成果也可以保存为产物并说明位置。")
    artifact_refs: list[ReferenceId] = Field(default_factory=list, description="可选，本任务的产物 ID 或已完成直接子任务标为 deliverable 的产物 ID。省略时关联本任务产物。")
    report_status: Literal["succeeded", "partial", "failed"] = Field(
        default="succeeded", description="succeeded 表示验收条件全部满足；否则用 partial 或 failed。",
    )
    stop_reason: WorkerStopReason | None = Field(
        default=None, description="主动停止的原因。提供时 report_status 必须是 partial 或 failed。",
    )
    risks: list[ReportNote] = Field(default_factory=list, description="需要用户知晓的风险。")
    unresolved: list[ReportNote] = Field(default_factory=list, description="未解决或待用户决定的事项。")


class FinishArgs(ReportArgs):
    verification_claims: list[VerificationClaim] = Field(
        default_factory=list,
        description="仅显式客观验收项需要 criterion_id 和 refs（证据或产物 ID）。自然语言要求由正文直接回答。",
    )


class AskUserArgs(_Args):
    question: str = Field(min_length=1, description="向用户提出的一个具体问题，包含必要的背景和选项。")


class WatchArgs(_Args):
    watch: dict[str, Any] = Field(description="等待一个条件成立后恢复任务：时间、文件、节点或事件。")


class StoredFinishArgs(FinishArgs):
    """Keep validating explicit evidence selections from earlier conversations."""
    evidence_refs: list[ReferenceId] = Field(default_factory=list)


class ToolQueryArgs(_Args):
    query: str = Field(min_length=1, max_length=MAX_QUERY_CHARS, description="准确工具 ID 或目标描述。")


class SearchCapabilitiesArgs(_Args):
    """Also accepts the ID and search filters used by earlier conversations."""
    query: str = Field(default_factory=str, min_length=1, max_length=MAX_QUERY_CHARS, description="关键词或目标描述。")
    capability_id: str = Field(default_factory=str, min_length=1, description="已知工具的准确 ID。")
    namespace_ids: list[str] = Field(
        default_factory=list, max_length=MAX_LIMIT, description="只在指定命名空间内搜索；省略时全局搜索。",
    )
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT, description="最多返回的匹配数量。")


class DescribeCapabilityArgs(_Args):
    capability_id: str = Field(min_length=1, description="要加载或刷新定义的工具 ID。")


class SearchSkillsArgs(_Args):
    query: str = Field(min_length=1, max_length=MAX_QUERY_CHARS, description="按主题或 Skill ID 搜索。")
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)


class SkillArgs(_Args):
    skill_id: str = Field(min_length=1, max_length=128, description="task_search_skills 返回的 Skill ID。")


class LoadSkillArgs(SkillArgs):
    offset: int = Field(default=0, ge=0, description="续读长说明时传 next_offset，单位为字符。")


class UpdatePlanArgs(_Args):
    plan: WorkerPlan = Field(
        default_factory=list,
        description="新的工作计划，每项一个步骤说明；传空列表清空计划。",
    )


class UpdateHandoffArgs(_Args):
    handoff_update: HandoffContext = Field(description="Worker 的工作笔记：决定、事实、用户约束、放弃的方案和先前尝试。")


class FindSourcesArgs(_Args):
    source_kind: Literal["message", "task"] = Field(default="message", description="查会话消息还是先前的任务。")
    query: str = Field(default="", description="空格分隔的关键词，匹配任一词，优先返回命中词更多的来源。省略则按时间倒序浏览。")
    offset: int = Field(default=0, ge=0, le=100_000, description="下一页用 next_offset，只有 null 表示没有后续页。")


class ReadHistoryArgs(_Args):
    after_sequence: int = Field(default=0, ge=0, description="从该事件序号之后开始读取。")
    inputs_only: bool = Field(default=False, description="只查用户补充和父任务答复，找回摘要未保留的细节。")
    sequence: int | None = Field(default=None, ge=1, description="读取某条事件的完整内容时传其 sequence。")
    offset: int = Field(default=0, ge=0, description="与 sequence 一起使用，按 next_offset 续读同一事件。")


class ReadHandoffMessageArgs(_Args):
    reference_id: str = Field(min_length=1, max_length=36, description="task_find_sources 或 handoff 中可见的消息 ID。")
    offset: int = Field(default=0, ge=0)


class ReadInputArgs(_Args):
    input_key: TaskInputKey = Field(description="task.inputs 中需要续读的字段名。")
    offset: int = Field(default=0, ge=0, description="从该 JSON 字符偏移开始，下一页使用 next_offset。")


class SpawnSubagentArgs(_Args):
    goal: str = Field(min_length=1, max_length=4000, description="独立子任务及具体问题")
    expected_result: str = Field(min_length=1, max_length=2000, description="需要返回的结论、证据或产物")
    context_refs: list[HandoffReference] = Field(default_factory=list, max_length=12)
    read_only: bool = Field(default=True, description="只读调查。需要修改时明确设为 false，权限继承父任务")


class GetSubagentArgs(_Args):
    subagent_id: str = Field(min_length=1, max_length=36)
    cursor: str = Field(default="", max_length=100, description="续读子任务报告时传 result.next_cursor。")


class AnswerSubagentArgs(_Args):
    subagent_id: str = Field(min_length=1, max_length=36)
    question_sequence: int = Field(ge=1, description="task_get_subagent 返回的当前问题序号。")
    answer: str = Field(min_length=1, max_length=8000, pattern=r"\S", description="根据已知事实或用户回复给子任务的答复。")


# 工具名 -> (内部决策名, 参数模型, 描述)
CONTROLS: dict[str, tuple[str, type[_Args], str]] = {
    "task_finish": ("finish", StoredFinishArgs, "提交交付结果，或说明停止原因并以 partial / failed 主动结束任务。复核未通过时返回具体问题。"),
    "task_ask_user": ("ask_user", AskUserArgs, "缺少必要信息时向用户提问并暂停任务；进度会保留。"),
    "task_watch": ("watch", WatchArgs, "等待一个条件成立后恢复任务。event 的 subagent_update 等待任一直接子任务完成或提问，无需 task_id。文件监听作用于指定的真实路径。"),
    "task_search_capabilities": ("search_capabilities", SearchCapabilitiesArgs, "按准确 ID 加载工具，或按目标搜索并加载首个授权匹配。已加载的工具直接调用。"),
    "task_describe_capability": ("describe_capability", DescribeCapabilityArgs, "按准确 ID 加载或刷新一个已授权工具的定义。"),
    "task_search_skills": ("search_skills", SearchSkillsArgs, "按主题或 ID 搜索可用的 Skill，返回摘要。"),
    "task_load_skill": ("load_skill", LoadSkillArgs, "加载一个 Skill，按 next_offset 续读说明。"),
    "task_unload_skill": ("unload_skill", SkillArgs, "停止使用一个 Skill。"),
    "task_update_plan": ("update_plan", UpdatePlanArgs, "替换或清空工作计划。"),
    "task_update_handoff": ("update_handoff", UpdateHandoffArgs, "保存或替换 Worker 的工作笔记，引用可见的来源 ID。"),
    "task_find_sources": ("find_sources", FindSourcesArgs, "在来源会话或先前任务中查找相关材料。"),
    "task_read_history": ("read_history", ReadHistoryArgs, "按 after_sequence 分页查任务事件。传 sequence 和 offset 读取事件原文或摘要引用的工具回执，不重新执行。"),
    "task_read_input": ("read_input", ReadInputArgs, "分页读取 task.inputs 中被截断的原始输入。"),
    "task_read_handoff_message": ("read_handoff_message", ReadHandoffMessageArgs, "按 ID 续读一条可见的会话消息。"),
    "spawn_subagent": ("spawn_subagent", SpawnSubagentArgs, "委派独立子任务。子 Agent 使用独立对话和继承的权限，返回 ID 后父任务可以继续工作。"),
    "task_get_subagent": ("get_subagent", GetSubagentArgs, "读取直接子任务的状态和待答问题。完成后按 result.next_cursor 续读报告。"),
    "task_answer_subagent": ("answer_subagent", AnswerSubagentArgs, "答复直接子任务当前的问题并恢复执行。需要用户决定时先用 task_ask_user 提问。"),
    "task_list_subagents": ("list_subagents", _Args, "列出当前任务的直接子任务及状态。"),
}
CONTROL_NAMES: frozenset[str] = frozenset(CONTROLS)
# 旧会话仍可重放按 ID 加载的调用，新会话只声明一个发现入口。
MODEL_CONTROL_NAMES = CONTROL_NAMES - {"task_describe_capability"}
# These controls have no external executor. Only the schema is deferred.
DEFERRED_CONTROLS = {
    "task_watch": "等待条件",
    "task_update_handoff": "保存笔记",
    "task_find_sources": "查找来源",
    "task_read_handoff_message": "读取来源消息",
    "task_read_history": "读取历史回执",
}


def bind_control(task: AgentTask, name: str) -> None:
    """Retain a requested control across runs, including calls from earlier conversations."""
    state = task.task_state or {}
    loaded = state.get("loaded_controls", [])
    if name in DEFERRED_CONTROLS and name not in loaded:
        task.task_state = {**state, "loaded_controls": [*loaded, name]}


# 结束当前 Run 的控制调用：必须单独发出。
TERMINAL_CONTROLS: frozenset[str] = frozenset({"task_finish", "task_ask_user", "task_watch"})


def _remove_generated_titles(schema: dict[str, Any]) -> None:
    """Only visit schema nodes, never parameter names or default values."""
    schema.pop("title", None)
    for group in ("properties", "$defs"):
        for child in schema.get(group, {}).values():
            _remove_generated_titles(child)
    for key in ("anyOf", "allOf", "oneOf"):
        for child in schema.get(key, []):
            _remove_generated_titles(child)
    if isinstance(schema.get("items"), dict):
        _remove_generated_titles(schema["items"])


def _input_schema(name: str, model: type[_Args]) -> dict[str, Any]:
    schema = model.model_json_schema()
    if name == "task_watch":
        watch = WATCH_PROPOSAL.json_schema()
        definitions = watch.pop("$defs", {})
        schema["properties"]["watch"] = watch
        if definitions:
            schema.setdefault("$defs", {}).update(definitions)
    _remove_generated_titles(schema)
    return schema


class ControlRegistry:
    """控制工具的模型定义与本地校验，和能力工具共用同一套参数校验。"""

    def __init__(self) -> None:
        self._specs: FunctionSpecs = FunctionSpecs()
        self._report_schema: dict[str, Any] = _input_schema("task_finish", ReportArgs)
        self._claim_schema: dict[str, Any] = _input_schema("task_finish", FinishArgs)
        self._query_schema: dict[str, Any] = _input_schema("task_search_capabilities", ToolQueryArgs)
        for name, (_, model, description) in CONTROLS.items():
            self._specs.register(FunctionSpec(
                CapabilitySafetySchema(name, "local_builtin", "trusted", "low"),
                description=description, input_schema=_input_schema(name, model),
            ))

    def definitions(self, task: AgentTask | None = None) -> list[dict[str, Any]]:
        """Expose controls with an applicable target. Validation still covers every control."""
        inactive = set(CONTROL_NAMES - MODEL_CONTROL_NAMES)
        if task is not None:
            from aiive.skills.catalog import selected_skill_ids

            brief = task.task_brief or {}
            state = task.task_state or {}
            loaded = set(state.get("loaded_controls", []))
            initial = brief.get("initial_input") or {}
            if state.get("has_subagents") or state.get("imported_goal") or initial.get("publish_pr_requested"):
                loaded.add("task_watch")
            if "task_find_sources" in loaded:
                loaded.add("task_read_handoff_message")
            inactive.update(DEFERRED_CONTROLS.keys() - loaded)
            if not state.get("has_subagents"):
                inactive.update(("task_get_subagent", "task_list_subagents", "task_answer_subagent"))
            if (brief.get("scope") or {}).get("capability_policy") == "explicit":
                inactive.add("spawn_subagent")
            if not selected_skill_ids(task):
                inactive.add("task_unload_skill")
            if not any(key in initial for key in get_args(TaskInputKey)):
                inactive.add("task_read_input")
        definitions: list[dict[str, Any]] = []
        for spec in self._specs.registrations():
            name = spec.safety.capability_id
            if name in inactive:
                continue
            function = function_definition(spec)
            if name == "task_search_capabilities":
                function["parameters"] = deepcopy(self._query_schema)
                function["description"] += " 以下控制工具按 ID 加载：" + "、".join(
                    f"{key}（{purpose}）" for key, purpose in DEFERRED_CONTROLS.items()
                )
            elif name == "task_finish":
                from aiive.task_runtime.verification import task_contract

                criteria = task_contract(task).worker_criteria if task is not None else []
                function["parameters"] = deepcopy(self._claim_schema if criteria or task is None else self._report_schema)
                if criteria:
                    claim = function["parameters"]["$defs"]["VerificationClaim"]
                    claim["properties"]["criterion_id"]["enum"] = [item.id for item in criteria]
            definitions.append({"type": "function", "function": function})
        return definitions

    def validate(self, name: str, arguments: object) -> ToolValidationResult:
        spec = self._specs.get(name)
        assert spec is not None
        result = validate_tool_params(spec, arguments)
        if not result.ok:
            return result
        try:
            self.proposal(name, result.validated_params)
        except ValidationError as error:
            return ToolValidationResult(ok=False, issues=[
                ToolArgumentIssue(
                    path=".".join(map(str, item["loc"])) or "$", code="invalid_argument",
                    message=item["msg"][:240], expected="valid control arguments",
                    received=type(item.get("input")).__name__,
                )
                for item in error.errors(include_url=False)
            ])
        return result

    def proposal(self, name: str, arguments: dict[str, Any]) -> ControlDecision:
        decision = CONTROLS[name][0]
        if name == "task_search_capabilities" and "capability_id" in arguments:
            decision = "describe_capability"
        return ControlDecision.model_validate({"decision": decision, **arguments}, strict=True)
