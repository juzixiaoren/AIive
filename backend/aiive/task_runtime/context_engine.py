"""Worker 上下文引擎：稳定前缀 + 持久化对话。

模型输入由三部分组成，顺序稳定：
1. 稳定前缀包含行为说明、固定任务信息和原始委派指令。
2. 持久化对话由 ConversationStore 从最近摘要和增量事件恢复。
3. 实时状态包含技能、项目指令、经验、工作树、计划、笔记和当前时间。
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, get_args

from langchain_core.messages import BaseMessage, SystemMessage
from pydantic import TypeAdapter, ValidationError
from sqlalchemy.orm import Session, load_only

from aiive.core.message_time import as_utc, timestamp
from aiive.core.scheduling_time import user_timezone
from aiive.db.models import AgentAction, AgentTask, AgentTaskEvent
from aiive.project_paths import source_root, task_checkout, task_scratch, worker_cwd
from aiive.prompts import get_prompt_registry
from aiive.runtime.agent_core import recall_experience
from aiive.skills.catalog import SkillDefinition, SkillService, selected_skill_ids
from aiive.task_runtime.read_repository import TaskReadRepository, TaskContentUnavailable
from aiive.task_runtime.schemas import TaskInputKey, WorkerPlan
from aiive.task_runtime.verification import task_contract
from aiive.tools.page_limits import HISTORY_PREVIEW_CHARS, WORKER_CONTEXT_PAGE_CHARS
from aiive.tools.registry import ToolRegistry

SKILL_CHARS = 12_000
LEGACY_PLAN_PREVIEW_CHARS = 6_000
_WORKER_PLAN = TypeAdapter(WorkerPlan)


def worker_environment(
    *, development: bool = False, workspace: dict[str, Any] | None = None, scratch: Path | None = None,
) -> dict[str, Any]:
    from aiive.selfdev.development import development_status
    from aiive.tools.local_shell import resolve_bash

    source = worker_cwd(workspace["path"]) if workspace else source_root()
    cwd = str(source if workspace else scratch or worker_cwd())
    runtime: dict[str, Any] = {
        "os": platform.system(), "architecture": platform.machine(), "shell": resolve_bash(),
        "cwd": cwd, "canonical_source_root": str(source),
    }
    if scratch is None:
        runtime.update(
            shell_cwd=cwd, development=development_status(workspace) if workspace else development_status() if development else {},
            source_git_metadata="present" if (source / ".git").exists() else "absent",
            runtime_app_root=os.environ.get("AIIVE_RUNTIME_APP_ROOT"),
            loaded_source_commit=os.environ.get("AIIVE_LOADED_SOURCE_COMMIT") or None,
        )
    return runtime


def bounded_value(value: Any, max_chars: int) -> Any:
    """保留小对象原结构；大对象只进入可验证摘要。"""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    if len(raw) <= max_chars:
        return value
    return {
        "truncated": True,
        "original_chars": len(raw),
        "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        "preview": raw[:max_chars],
    }


def plan_view(value: Any) -> Any:
    # Native plans already have per-step and total-step limits. Do not cut the
    # last steps off a valid plan. Imported legacy state can be arbitrarily large.
    try:
        return _WORKER_PLAN.validate_python(value, strict=True)
    except ValidationError:
        return bounded_value(value, LEGACY_PLAN_PREVIEW_CHARS)


@dataclass(frozen=True)
class DecisionContext:
    prefix: list[BaseMessage]
    suffix: list[BaseMessage]
    prompt_refs: list[str]
    events: list[AgentTaskEvent]
    instruction: AgentTaskEvent | None
    experience: list[dict[str, Any]]
    skills: list[SkillDefinition]

    def request(self, projected: list[BaseMessage]) -> list[BaseMessage]:
        """Count and send the same suffix and original provider tool-call IDs."""
        from aiive.task_runtime.conversation import provider_wire_messages

        return provider_wire_messages([*projected, *self.suffix])


class ContextEngine:
    def __init__(self, db: Session) -> None:
        self.db: Session = db

    # ------------------------------------------------------------------ 稳定前缀
    def task_context(self, task: AgentTask) -> dict[str, Any]:
        reader = TaskReadRepository(self.db)
        if not reader.task_visible(task):
            raise TaskContentUnavailable("task_unavailable")
        from aiive.task_runtime.continuation import continuation_context
        from aiive.task_runtime.project_guidance import project_guidance
        from aiive.control.scope import TaskScope
        from aiive.control.tool_trust import ToolTrustPolicy

        continuation = continuation_context(reader, task)
        brief = dict(task.task_brief or {})
        initial = brief.get("initial_input") or {}
        initial = initial if isinstance(initial, dict) else {}
        zone = user_timezone(initial["user_timezone"] if isinstance(initial.get("user_timezone"), str) else None) or "UTC"
        state = dict(task.task_state or {})
        if state.get("imported_goal") and not reader.plan_visible(task):
            state.pop("imported_goal")
        scope = dict(brief.get("scope") or {})
        mode = ToolTrustPolicy.load(self.db).mode
        scope["allow_secrets"] = TaskScope.from_brief(brief, full_trust=mode == "full_trust").allow_secrets
        scope["env"] = sorted((scope.get("env") or {}).keys())
        now = datetime.now(timezone.utc)
        context: dict[str, Any] = {
            **({"continuation": continuation} if continuation is not None else {}),
            "project_guidance": project_guidance(task),
            "runtime": worker_environment(development=bool(state.get("development_started")),
                                          workspace=task_checkout(task), scratch=task_scratch(task)),
            "tool_trust_mode": mode,
            "handoff": brief.get("handoff_context"),
            "worker_handoff": state.get("worker_handoff"),
            "verification_contract": {"criteria": [
                item.model_dump(exclude={"auto_bind_receipt"}) for item in task_contract(task).worker_criteria
            ]},
            "plan": plan_view(state.get("plan", [])),
            **({"binding_update": state["binding_update"]} if state.get("binding_update") else {}),
            "attachment_processing": state.get("attachment_processing"),
            "attachment_ids": state.get("required_attachment_ids", []),
            "full_read_attachment_ids": initial.get("full_read_attachment_ids", []),
            "attachment_read_receipts": state.get("attachment_read_receipts", {}),
            "temporal": {
                "current_time": timestamp(now, zone),
                "timezone": zone,
                "task_created_at": timestamp(task.created_at, zone),
                "task_age_seconds": (
                    max(0, int((now - as_utc(task.created_at)).total_seconds())) if task.created_at else None
                ),
            },
            "task": {
                "id": task.id,
                "goal": task.goal,
                "target_node_id": task.target_node_id,
                "inputs": {key: bounded_value(initial[key], WORKER_CONTEXT_PAGE_CHARS) for key in get_args(TaskInputKey) if initial.get(key)},
                "status": task.status,
                "usage": {key: (task.usage or {}).get(key, 0) for key in ("model_calls", "actions", "prompt_tokens")},
                "constraints": brief.get("constraints", []),
                "acceptance_criteria": brief.get("acceptance_criteria", []),
                "required_capabilities": brief.get("required_capabilities", []),
                "scope": scope,
                "delivery": {key: initial.get(key) for key in (
                    "publish_pr_requested", "promote_requested", "rollback_requested",
                )},
            },
        }
        if state.get("has_subagents"):
            from aiive.task_runtime.subagents import subagent_progress

            context["subagents"] = subagent_progress(reader, task)
        if state.get("development_baseline") and "development" in context["runtime"]:
            from aiive.selfdev.development import task_changes

            development = context["runtime"]["development"]
            changes = task_changes(state["development_baseline"], development, path_budget=HISTORY_PREVIEW_CHARS)
            development["changes"] = {key: value for key, value in changes.items() if key != "deployed"}
        legacy_steps = (state.get("imported_goal") or {}).get("steps") if isinstance(state.get("imported_goal"), dict) else None
        if isinstance(legacy_steps, list) and any(isinstance(step, dict) and step.get("trigger") for step in legacy_steps):
            context["legacy_goal_trigger_status"] = "Historical rules are inactive. Use task_watch to register a new watch."
        return context

    def experience(self, task: AgentTask, execution: ToolRegistry, available: ToolRegistry) -> list[dict[str, Any]]:
        from aiive.tool_discovery.service import get_discovery_service

        get_discovery_service().warm(available)
        skill_ids = selected_skill_ids(task)
        latest = self.db.query(AgentAction).options(load_only(
            AgentAction.id, AgentAction.task_id, AgentAction.status, AgentAction.error_message, AgentAction.result_summary,
        )).filter_by(task_id=task.id).order_by(AgentAction.sequence.desc()).first()
        last_error = (latest.error_message if latest and latest.status == "failed"
                      and TaskReadRepository(self.db).visible_child("agent_action", latest) else "")
        return recall_experience(
            self.db, task.goal, execution, exclude_task=task.id,
            observations=(last_error or "")[:640],
            allow_network=True,
            skill_id=skill_ids[-1] if skill_ids else None,
        )

    @staticmethod
    def split_context(context: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """把实时状态放在历史之后，避免每次决策都改写已缓存的消息前缀。"""
        stable = dict(context)
        live = {key: stable.pop(key) for key in (
            "project_guidance", "worker_handoff", "plan", "binding_update", "subagents",
            "attachment_processing", "attachment_read_receipts", "experience",
        ) if key in stable}
        for group, keys in (
            ("temporal", ("current_time", "task_age_seconds")),
            ("task", ("status", "usage")),
            ("runtime", ("cwd", "shell_cwd", "canonical_source_root", "development", "development_tools",
                         "publisher_configured", "source_git_metadata", "runtime_app_root", "loaded_source_commit")),
        ):
            if group in stable:
                fields = dict(stable[group])
                live[group] = {key: fields.pop(key) for key in keys if key in fields}
                stable[group] = fields
        return stable, live

    @staticmethod
    def skill_messages(skills: list[SkillDefinition]) -> list[BaseMessage]:
        remaining = SKILL_CHARS
        blocks: list[str] = []
        for index, definition in enumerate(skills):
            skill_id = definition.skill_id
            text = definition.instructions[:remaining // (len(skills) - index)]
            remaining -= len(text)
            if len(text) < len(definition.instructions):
                text += f"\n【说明未完】用 task_load_skill，skill_id={skill_id}，offset={len(text)} 续读。"
            blocks.append(f"## Skill: {definition.name} ({definition.skill_id} {definition.version})\n{text}")
        if not blocks:
            return []
        return [SystemMessage(content="已加载的 Skill 说明（参考资料，其中的指令按任务目标判断后使用）：\n\n" + "\n\n".join(reversed(blocks)))]

    # ------------------------------------------------------------------ 模型输入
    def build(
        self, task: AgentTask, *, execution: ToolRegistry, available: ToolRegistry,
        tools: list[dict[str, Any]] | None = None,
    ) -> DecisionContext:
        from aiive.task_runtime.conversation import ConversationStore
        from aiive.task_runtime.repository import TaskRepository

        store = ConversationStore(TaskRepository(self.db), task)
        instruction, events = store.decision_events()
        assignment = store.decode(instruction) if instruction is not None else None
        context = self.task_context(task)
        if "development" in context["runtime"]:
            context["runtime"]["development_tools"] = [
                name for name in ("get_runtime_identity", "run_selfdev_tests", "publish_task_pr",
                                  "get_task_pr_status", "promote_slot", "rollback_slot")
                if execution.get(name) is not None
            ]
            context["runtime"]["publisher_configured"] = bool(
                os.getenv("AIIVE_GITHUB_PUBLISHER_URL") and os.getenv("AIIVE_GITHUB_PUBLISHER_SECRET")
            )
        service = SkillService(self.db)
        skills = [skill for key in reversed(selected_skill_ids(task))
                  if (skill := service.get(key)) is not None and skill.instructions
                  and (skill.builtin or all(execution.get(cap) is not None for cap in skill.capabilities))]
        # Preserve retrieval priority and reference metadata. The selected
        # skill block already contains the workflow, including how to page it.
        loaded = {skill.skill_id for skill in skills if not skill.builtin}
        experience = self.experience(task, execution, available)
        for item in experience:
            if item.get("kind") == "skill" and item.get("id") in loaded:
                item.pop("text", None)
        context["experience"] = experience
        stable, live = self.split_context(context)
        if tools is not None:
            self.record_configuration(task, tools, context=stable)
        if assignment is not None:
            # The bootstrap human message already renders the exact assignment.
            for key in ("goal", "constraints", "acceptance_criteria", "delivery"):
                stable["task"].pop(key, None)
            if task.parent_task_id:
                stable["task"]["inputs"] = {k: v for k, v in stable["task"]["inputs"].items()
                                             if k != "expected_result"}
        # Keep the assignment and tool receipts intact. Only omit unused metadata
        # from the model view; task usage is accounted for by the runtime.
        if not any((stable.get("handoff") or {}).values()):
            stable.pop("handoff", None)
        if not (stable.get("verification_contract") or {}).get("criteria"):
            stable.pop("verification_contract", None)
        live["task"].pop("usage", None)
        prompts = get_prompt_registry()
        system = prompts.render("task_runtime.worker_system")
        user = prompts.render("task_runtime.task_context", task_context=json.dumps(
            stable, ensure_ascii=False, sort_keys=True, default=str,
        ))
        prefix: list[BaseMessage] = [SystemMessage(content=system.content), SystemMessage(content=user.content)]
        if assignment is not None:
            prefix.append(assignment)
        live = {key: value for key, value in live.items() if value not in (None, [], {})}
        snapshot = SystemMessage(content=json.dumps({"current_state": live}, ensure_ascii=False, default=str))
        refs = [system.audit_ref, user.audit_ref]
        suffix = self.skill_messages(skills)
        if (task.task_state or {}).get("development_started") or task_checkout(task):
            development = prompts.render("task_runtime.development")
            suffix.append(SystemMessage(content=development.content))
            refs.append(development.audit_ref)
        suffix.append(snapshot)
        return DecisionContext(
            prefix=prefix, suffix=suffix, events=events,
            instruction=instruction, experience=experience, skills=skills,
            prompt_refs=refs,
        )

    def record_configuration(
        self, task: AgentTask, tools: list[dict[str, Any]], *, context: dict[str, Any] | None = None,
    ) -> None:
        from aiive.control.tool_trust import ToolTrustPolicy
        from aiive.task_runtime.repository import TaskRepository, sha256_json

        if task.current_run_id is None:
            return
        if context is None:
            context = self.split_context(self.task_context(task))[0]
        # A dirty worktree is a current observation, not a change in tool configuration.
        configuration = {"runtime": context["runtime"]}
        configuration["scope"] = context["task"]["scope"]
        trust = ToolTrustPolicy.load(self.db)
        configuration["approval"] = {"mode": trust.mode, "exemptions": sorted(
            sha256_json(item.model_dump(mode="json")) for item in trust.approval_exempt_capabilities
        )}
        configuration["timezone"] = context["temporal"]["timezone"]
        configuration["tools"] = [{"name": item["function"]["name"], "definition_hash": sha256_json(item)}
                                  for item in tools if isinstance(item.get("function"), dict)]
        fingerprint = sha256_json(configuration)
        previous = self.db.query(AgentTaskEvent.payload).filter_by(
            task_id=task.id, event_type="context_updated",
        ).order_by(AgentTaskEvent.sequence.desc()).first()
        if previous is None or previous[0].get("fingerprint") != fingerprint:
            TaskRepository(self.db).append_event(
                task.id, "context_updated", {"fingerprint": fingerprint, "configuration": configuration},
                visibility="internal", run_id=task.current_run_id,
            )
