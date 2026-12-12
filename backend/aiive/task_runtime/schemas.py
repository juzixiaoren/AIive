"""Persistent Task 的稳定 API、事件和 Agent 输出契约。"""
from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from aiive.tool_discovery import DEFAULT_LIMIT, MAX_LIMIT, MAX_QUERY_CHARS

ReportNote = Annotated[str, Field(min_length=1, max_length=500)]
TaskInputKey = Literal["files", "capability_gap", "expected_result", "improvement_candidate_id",
                       "improvement_evidence", "experience_refs"]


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


class TaskScopeModel(BaseModel):
    # Historical scope keys (allowed_roots/allow_network/...) are ignored, never enforced.
    # read_only is a task-intent hint injected into Worker context; it is not a permission gate.
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    allowed_capabilities: list[str] = Field(default_factory=list, max_length=128)
    # 未指定时按派发当下的信任模式决定，显式限制始终保留。
    allow_secrets: bool | None = None
    read_only: bool = False
    env: dict[str, str | None] = Field(default_factory=dict)
    capability_policy: Literal["unified", "restricted"] = "unified"


# Legacy schema retained only for the Desktop Node workspace/delivery helpers in
# task_runtime.workspace; Worker task creation and execution no longer use it.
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
    # Historical workspace keys are ignored so old persisted briefs cannot gate new execution.
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="ignore")

    goal: str = Field(min_length=1, max_length=20_000)
    acceptance_criteria: list[str] = Field(default_factory=list, max_length=64)
    constraints: list[str] = Field(default_factory=list, max_length=64)
    required_capabilities: list[str] = Field(default_factory=list, max_length=128)
    scope: TaskScopeModel = Field(default_factory=TaskScopeModel)
    initial_input: dict[str, Any] = Field(default_factory=dict)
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


WorkerStopReason = Literal["no_progress", "deterministic_rejection", "unresolvable_blocker"]


class ControlDecision(BaseModel):
    """服务端内部的标准化控制决策；由已校验的原生工具调用转换，不暴露给模型。

    能力调用不再经过这个 DTO：模型直接按工具自己的输入 Schema 调用，
    Runtime 据此创建 AgentAction。这里只保留由 Runtime 直接处理的控制调用。
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    decision: Literal[
        "finish", "ask_user", "watch", "search_capabilities", "describe_capability",
        "search_skills", "load_skill", "unload_skill", "update_handoff", "update_plan", "read_handoff_message", "read_history", "find_sources",
        "spawn_subagent", "get_subagent", "answer_subagent", "list_subagents", "read_input",
    ]
    capability_id: str = ""
    summary: str = Field(default="", description="task_finish 的结果摘要。")
    plan: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(default_factory=list, max_length=32)
    # search_capabilities 的检索关键词；发现类决策只读，不产生 Action。
    query: str = Field(default="", max_length=MAX_QUERY_CHARS)
    namespace_ids: list[Annotated[str, Field(min_length=1, max_length=512)]] = Field(
        default_factory=list, max_length=MAX_LIMIT,
    )
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    report_status: Literal["succeeded", "partial", "failed"] = "succeeded"
    stop_reason: WorkerStopReason | None = None
    risks: list[ReportNote] = Field(default_factory=list, max_length=16)
    unresolved: list[ReportNote] = Field(default_factory=list, max_length=16)
    verification_claims: list[VerificationClaim] = Field(default_factory=list, max_length=192)
    skill_id: str = Field(default="", max_length=128)
    source_kind: Literal["message", "task"] = "message"
    handoff_update: HandoffContext | None = None
    reference_id: str = Field(default="", max_length=36)
    after_sequence: int = Field(default=0, ge=0)
    inputs_only: bool = False
    sequence: int | None = None
    offset: int = Field(default=0, ge=0)
    input_key: TaskInputKey | None = None
    question: str = ""
    watch: dict[str, Any] = Field(default_factory=dict)
    goal: str = ""
    expected_result: str = ""
    context_refs: list[HandoffReference] = Field(default_factory=list)
    subagent_id: str = ""
    cursor: str = ""
    question_sequence: int = 0
    answer: str = ""
    read_only: bool = True

    @model_validator(mode="after")
    def validate_decision_payload(self) -> "ControlDecision":
        if self.decision == "finish" and self.stop_reason is not None:
            if self.report_status not in {"partial", "failed"}:
                raise ValueError("stop_reason requires report_status partial or failed")
            if not self.summary.strip():
                raise ValueError("active stop requires a non-empty summary")
            if not any(item.strip() for item in self.unresolved):
                raise ValueError("active stop requires at least one unresolved item")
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
    report_usage: dict[str, int] | None = None
    report_incomplete: bool | None = None
    verification: list[dict[str, Any]] | None = None
