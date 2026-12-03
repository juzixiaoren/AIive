"""Persistent Task 的稳定 API、事件和 Agent 输出契约。"""
from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from aiive.config import WORKER_BUDGET_LIMITS, settings
from aiive.tool_discovery import DEFAULT_LIMIT, MAX_LIMIT, MAX_QUERY_CHARS

ReportNote = Annotated[str, Field(min_length=1, max_length=500)]


class FilePreconditions(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    exists: bool | None = Field(default=None, description="Expected existence of the path or source.")
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    size: int | None = Field(default=None, ge=0)
    mtime_ns: int | Annotated[str, Field(pattern=r"^-?[0-9]{1,20}$")] | None = Field(
        default=None, description="Expected nanosecond timestamp. Use a decimal string to preserve all digits on Desktop.",
    )
    file_id: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def consistent(self) -> "FilePreconditions":
        if self.exists is False and any(value is not None for value in (self.sha256, self.size, self.mtime_ns, self.file_id)):
            raise ValueError("a missing file has no version metadata")
        return self


class TaskStatus(StrEnum):
    QUEUED = "queued"
    DISPATCHING = "dispatching"
    RUNNING = "running"
    BLOCKED_APPROVAL = "blocked_approval"
    BLOCKED_USER = "blocked_user"
    BLOCKED_NODE = "blocked_node"
    RECONCILING = "reconciling"
    VERIFYING = "verifying"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunStatus(StrEnum):
    CREATED = "created"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class ActionStatus(StrEnum):
    PLANNED = "planned"
    VALIDATED = "validated"
    AWAITING_APPROVAL = "awaiting_approval"
    READY = "ready"
    DISPATCHED = "dispatched"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"
    INVALIDATED = "invalidated"


class TaskBudget(BaseModel):
    """新任务的 Worker 预算。省略预算、空对象或字段为 null 时使用服务器默认值。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    period: Literal["day", "lifetime"] = Field(default="day", description="UTC 配额周期；美元费用和绝对截止时间始终覆盖整个任务。")
    max_runs: int | None = Field(
        default=settings.aiive_worker_default_max_runs, ge=1, le=WORKER_BUDGET_LIMITS["max_runs"],
        description="配额周期内执行 Run 上限。等待后恢复或拆批可能开启新 Run；仅成稿的 Run 不计。",
    )
    max_model_calls: int | None = Field(
        default=settings.aiive_worker_default_max_model_calls, ge=1, le=WORKER_BUDGET_LIMITS["max_model_calls"],
        description="周期内 Worker 决策模型调用上限，包含能力发现与格式纠错调用，不含独立成稿。",
    )
    max_actions: int | None = Field(
        default=settings.aiive_worker_default_max_actions, ge=1, le=WORKER_BUDGET_LIMITS["max_actions"],
        description="周期内创建的 Action 上限，含随后被拦截或进入审批的 Action；续跑可执行已创建的 Action。",
    )
    max_actions_per_run: int | None = Field(
        default=settings.aiive_worker_default_max_actions_per_run, ge=1, le=WORKER_BUDGET_LIMITS["max_actions_per_run"],
        description="单次 Run 的 Action 批大小上限；本轮能力发现也占一个批位置。周期内 Action 上限见 max_actions。",
    )
    max_tool_failures: int | None = Field(
        default=None, ge=1, le=WORKER_BUDGET_LIMITS["max_tool_failures"],
        description="周期内工具执行失败次数上限；审批等待、取消、前置条件失效和执行结果未知不计入。",
    )
    max_total_tokens: int | None = Field(
        default=settings.aiive_worker_default_max_total_tokens or max(
            1000, min(2 * settings.aiive_llm_context_window, WORKER_BUDGET_LIMITS["max_total_tokens"]),
        ), ge=1000, le=WORKER_BUDGET_LIMITS["max_total_tokens"],
        description="Worker 决策模型周期内输入加输出 Token 上限，含纠错；独立成稿单独计量。",
    )
    max_wall_time_seconds: int | None = Field(
        default=settings.aiive_worker_default_max_wall_time_seconds, ge=1, le=WORKER_BUDGET_LIMITS["max_wall_time_seconds"],
        description="单次 Run 的执行时间上限；在 Worker 执行检查点生效。",
    )
    max_cost_usd: float | None = Field(
        default=None, ge=0.01, le=1_000_000,
        description="Worker 决策模型的估算美元费用上限，须配置输入与输出 Token 单价；不含第三方工具及独立成稿的费用。省略时不设美元上限。",
    )
    deadline_at: str | None = Field(
        default=None, description="可选的 ISO 8601 绝对截止时间，无时区按 UTC；与经过秒数上限同时生效，省略时不设绝对截止时间。",
    )

    @classmethod
    def for_new_task(cls, supplied: dict[str, Any] | None) -> "TaskBudget":
        return cls.model_validate({key: value for key, value in (supplied or {}).items()
                                   if value is not None or key not in cls.model_fields})

    @classmethod
    def from_stored(cls, stored: dict[str, Any] | None) -> "TaskBudget":
        # Persisted budgets were validated at creation, including limits accepted by older versions.
        values: dict[str, Any] = dict.fromkeys(cls.model_fields) | {"max_actions_per_run": 8, "period": "lifetime"} | (stored or {})
        return cls.model_construct(**values)


class TaskScopeModel(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    allowed_capabilities: list[str] = Field(default_factory=list, max_length=128)
    allowed_roots: list[str] = Field(default_factory=list, max_length=64)
    allowed_hosts: list[str] = Field(default_factory=list, max_length=64)
    allow_network: bool = False
    allow_secrets: bool = False
    env: dict[str, str | None] = Field(default_factory=dict)
    capability_policy: Literal["unified", "restricted"] = "unified"


WorkspaceId = Annotated[str, Field(min_length=1, max_length=36, pattern=r"^[a-z0-9][a-z0-9-]*$")]


class WorkspaceRequest(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", str_strip_whitespace=True)

    workspace_id: WorkspaceId | None = None
    purpose: str = Field(default="", max_length=240)
    resource: Literal["directory", "git_repository", "desktop_directory"]
    root: str = Field(min_length=1, max_length=4096)
    isolation: Literal["shared", "git_worktree", "snapshot"] = "shared"
    access: Literal["read_only", "read_write"] = "read_only"


ReferenceId = Annotated[str, Field(min_length=1, max_length=36)]


class HandoffReference(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    kind: Literal["message", "evidence", "artifact"]
    id: ReferenceId


class HandoffNote(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=600)
    sources: list[HandoffReference] = Field(default_factory=list, max_length=3)


class HandoffContext(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    decisions: list[HandoffNote] = Field(default_factory=list, max_length=8)
    relevant_facts: list[HandoffNote] = Field(default_factory=list, max_length=8)
    user_constraints: list[HandoffNote] = Field(default_factory=list, max_length=8)
    rejected_alternatives: list[HandoffNote] = Field(default_factory=list, max_length=8)
    previous_attempts: list[HandoffNote] = Field(default_factory=list, max_length=8)
    references: list[HandoffReference] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def bound_size(self) -> "HandoffContext":
        if len(self.model_dump_json()) > 12000:
            raise ValueError("handoff_context_too_large")
        return self


class VerificationCriterion(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: Annotated[str, Field(min_length=1, max_length=64)]
    description: str = Field(min_length=1, max_length=1000)
    verification: Literal["evidence", "artifact", "tool_result", "test", "agent_judgment"]
    acceptance_index: int | None = Field(default=None, ge=1, le=64)
    required: bool = True
    capability_id: str = Field(default="", max_length=255)


class VerificationContract(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    criteria: list[VerificationCriterion] = Field(default_factory=list, max_length=192)

    @model_validator(mode="after")
    def unique_ids(self) -> "VerificationContract":
        if len({item.id for item in self.criteria}) != len(self.criteria):
            raise ValueError("verification_criterion_ids_must_be_unique")
        return self

    def cover(self, acceptance: list[str]) -> "VerificationContract":
        """Resolve explicit links and legacy exact matches, then make gaps visible as judgments."""
        criteria = [item.model_copy() for item in self.criteria]
        used = {item.id for item in criteria}
        covered = set()
        for item in criteria:
            index = item.acceptance_index
            if index is not None:
                if index > len(acceptance):
                    raise ValueError("invalid_verification_acceptance_index")
                covered.add(index)
        for item in criteria:
            if item.acceptance_index is None:
                match = next((index for index, requirement in enumerate(acceptance, 1)
                              if index not in covered and requirement.strip() == item.description), None)
                if match is not None:
                    item.acceptance_index = match
                    covered.add(match)
            if item.acceptance_index is not None:
                item.required = True
        for index, requirement in enumerate(acceptance, 1):
            if index in covered:
                continue
            identity = f"acceptance-{index}"
            suffix = 1
            while identity in used:
                suffix += 1
                identity = f"acceptance-{index}-{suffix}"
            used.add(identity)
            criteria.append(VerificationCriterion(
                id=identity, description=requirement.strip()[:1000] or f"Acceptance requirement {index}",
                verification="agent_judgment", acceptance_index=index,
            ))
        return VerificationContract(criteria=criteria)


class VerificationClaim(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    criterion_id: str = Field(min_length=1, max_length=64)
    refs: list[ReferenceId] = Field(default_factory=list, max_length=10)
    rationale: str = Field(default="", max_length=2000)


class TaskBrief(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    goal: str = Field(min_length=1, max_length=20_000)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=64)
    constraints: list[str] = Field(default_factory=list, max_length=64)
    required_capabilities: list[str] = Field(default_factory=list, max_length=128)
    scope: TaskScopeModel = Field(default_factory=TaskScopeModel)
    initial_input: dict[str, Any] = Field(default_factory=dict)
    workspace_requests: list[WorkspaceRequest] = Field(default_factory=list, max_length=64)
    skill_ids: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(default_factory=list, max_length=6)
    handoff_context: HandoffContext = Field(default_factory=HandoffContext)
    verification_contract: VerificationContract = Field(default_factory=VerificationContract)


class WorkContinuation(BaseModel):
    """Server-owned references to the source work and its selected artifacts."""

    source_task_id: str
    artifact_ids: list[str] = Field(default_factory=list, max_length=5)
    evidence_ids: list[str] = Field(default_factory=list, max_length=5)

    @classmethod
    def from_state(cls, state: dict[str, Any] | None) -> WorkContinuation | None:
        value = (state or {}).get("work_continuation")
        return cls.model_validate(value) if value is not None else None


MAX_PROGRESS_DRAFT_CHARS = 8000


class ActionProposal(BaseModel):
    """服务端内部标准化决策 DTO；由已校验 Function Calling 转换，不直接暴露给模型。"""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    decision: Literal[
        "action", "finish", "ask_user", "watch", "search_capabilities", "describe_capability",
        "search_skills", "load_skill", "unload_skill", "update_handoff", "update_plan", "request_workspace", "read_handoff_message", "read_history",
    ]
    capability_id: str = ""
    descriptor_hash: str = ""
    workspace_id: WorkspaceId | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    preconditions: dict[str, Any] = Field(default_factory=dict)
    effects: dict[str, Any] = Field(default_factory=dict)
    summary: str = Field(default="", description="For a capability, summarize this Action only. For task_finish, summarize the outcome.")
    plan: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(default_factory=list, max_length=32)
    progress_draft: str = Field(
        default="", max_length=MAX_PROGRESS_DRAFT_CHARS,
        description="Optional checkpoint fragment. The nonblank fragments in one Action batch form a single new task draft, in call order.",
    )
    # search_capabilities 的检索关键词；发现类决策只读，不产生 Action。
    query: str = Field(default="", max_length=MAX_QUERY_CHARS)
    namespace_ids: list[Annotated[str, Field(min_length=1, max_length=512)]] = Field(
        default_factory=list, max_length=MAX_LIMIT,
    )
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    report_status: Literal["succeeded", "partial", "failed"] = "succeeded"
    risks: list[ReportNote] = Field(default_factory=list, max_length=16)
    unresolved: list[ReportNote] = Field(default_factory=list, max_length=16)
    verification_claims: list[VerificationClaim] = Field(default_factory=list, max_length=192)
    skill_id: str = Field(default="", max_length=128)
    handoff_update: HandoffContext | None = None
    reference_id: str = Field(default="", max_length=36)
    after_sequence: int = Field(default=0, ge=0)
    offset: int = Field(default=0, ge=0, le=100_000)
    workspace_request: WorkspaceRequest | None = None
    replace_workspace_id: WorkspaceId | None = None
    question: str = ""
    watch: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_decision_payload(self) -> "ActionProposal":
        if self.decision == "action" and not self.capability_id:
            raise ValueError("action decision requires capability_id")
        if self.preconditions:
            if not (self.arguments.get("path") or self.arguments.get("source") or self.arguments.get("file_path")):
                raise ValueError("file preconditions require a file path or source")
            self.preconditions = FilePreconditions.model_validate(self.preconditions, strict=True).model_dump(exclude_none=True)
        if self.decision == "ask_user" and not self.question.strip():
            raise ValueError("ask_user decision requires question")
        if self.decision == "watch" and not self.watch:
            raise ValueError("watch decision requires watch config")
        if self.decision in {"search_capabilities", "search_skills"} and not self.query.strip():
            raise ValueError("search_capabilities decision requires query")
        if self.decision == "describe_capability" and not self.capability_id.strip():
            raise ValueError("describe_capability decision requires capability_id")
        if self.decision in {"load_skill", "unload_skill"} and not self.skill_id.strip():
            raise ValueError("skill decision requires skill_id")
        if self.decision == "read_handoff_message" and not self.reference_id:
            raise ValueError("message reference required")
        if self.decision == "update_handoff" and self.handoff_update is None:
            raise ValueError("update_handoff requires handoff_update")
        if self.decision == "request_workspace" and self.workspace_request is None:
            raise ValueError("request_workspace requires workspace_request")
        return self


class TaskReport(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    status: Literal["succeeded", "partial", "failed"]
    summary: str
    completed_actions: int = 0
    evidence_refs: list[str] = Field(default_factory=list)
    artifact_refs: list[str] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    unresolved: list[str] = Field(default_factory=list)
    stop_reason: str | None = None
    budget_exhausted: bool | None = None
    report_usage: dict[str, int] | None = None
    report_incomplete: bool | None = None
    verification: list[dict[str, Any]] | None = None
