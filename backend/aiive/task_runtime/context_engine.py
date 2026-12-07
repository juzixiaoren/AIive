"""Worker 上下文引擎：稳定前缀 + 持久化对话。

模型输入由三部分组成，顺序稳定：
1. 稳定前缀（System）：Worker 行为说明 + 任务上下文（目标、约束、验收、工作区、计划、笔记）+ 已加载 Skill；
2. 持久化对话：user_message / assistant_message / tool_message，来自 ConversationStore；
3. 本轮绑定的工具定义，由调用方传入。

对话内容只追加不丢弃；超限处理见 compact（上下文压缩）。
"""
from __future__ import annotations

import hashlib
import json
import platform
from datetime import datetime, timezone
from typing import Any

from langchain_core.messages import BaseMessage, SystemMessage
from sqlalchemy.orm import Session

from aiive.core.message_time import as_utc, timestamp
from aiive.core.scheduling_time import user_timezone
from aiive.db.models import AgentRun, AgentTask, AgentTaskEvent, TaskEvidence
from aiive.prompts import get_prompt_registry
from aiive.runtime.agent_core import recall_experience
from aiive.skills.catalog import SkillService, selected_skill_ids
from aiive.task_runtime.read_repository import TaskReadRepository, TaskContentUnavailable
from aiive.task_runtime.workspace import backend_workspaces, discover_project_resources, local_workspace
from aiive.tools.registry import ToolRegistry

SKILL_CHARS = 12_000


def worker_environment() -> dict[str, str | None]:
    from aiive.tools.local_shell import resolve_bash

    return {"os": platform.system(), "architecture": platform.machine(), "shell": resolve_bash()}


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


class ContextEngine:
    def __init__(self, db: Session) -> None:
        self.db: Session = db

    # ------------------------------------------------------------------ 稳定前缀
    def task_context(self, task: AgentTask, *, reporting: bool = False) -> dict[str, Any]:
        del reporting  # 报告与常规上下文结构一致；保留参数以兼容调用方。
        reader = TaskReadRepository(self.db)
        if not reader.task_visible(task):
            raise TaskContentUnavailable("task_unavailable")
        from aiive.task_runtime.continuation import continuation_context
        from aiive.task_runtime.project_guidance import project_guidance

        continuation = continuation_context(reader, task)
        brief = dict(task.task_brief or {})
        initial = brief.get("initial_input") or {}
        initial = initial if isinstance(initial, dict) else {}
        zone = user_timezone(initial["user_timezone"] if isinstance(initial.get("user_timezone"), str) else None) or "UTC"
        state = dict(task.task_state or {})
        if state.get("imported_goal") and not reader.plan_visible(task):
            state.pop("imported_goal")
        scope = dict(brief.get("scope") or {})
        scope["env"] = sorted((scope.get("env") or {}).keys())
        desktop = [item for item in brief.get("workspace_requests", []) if item.get("resource") == "desktop_directory"]
        if task.target_node_id:
            from aiive.desktop.connection_manager import desktop_connection_manager

            desktop = [{**item, "node_id": task.target_node_id,
                        "online": desktop_connection_manager.is_connected(task.target_node_id)} for item in desktop]
        if not desktop and scope.get("resolve_roots"):
            from aiive.desktop.node_service import desktop_node_service
            from aiive.task_runtime.workspace import effective_scope

            node = desktop_node_service.resolve_task_node(self.db, task.thread_id, task.target_node_id)
            if node is not None:
                desktop = [{"node_id": node.id, "root": root, "access": "read_write"}
                           for root in effective_scope(task, desktop=True, node_id=node.id).allowed_roots]
        run = self.db.get(AgentRun, task.current_run_id) if task.current_run_id else None
        now = as_utc(run.started_at) if run and run.started_at else datetime.now(timezone.utc)
        context: dict[str, Any] = {
            **({"continuation": continuation} if continuation is not None else {}),
            "workspace": local_workspace(task) or None,
            "workspaces": list(backend_workspaces(task).values()),
            "desktop_workspaces": desktop,
            "project_resources": discover_project_resources(task),
            "project_guidance": project_guidance(task),
            "skills": [skill.as_dict() for skill in SkillService(self.db).list()][:64],
            "runtime": worker_environment(),
            "handoff": brief.get("handoff_context"),
            "worker_handoff": state.get("worker_handoff"),
            "verification_contract": brief.get("verification_contract"),
            "plan": bounded_value(state.get("plan", []), 6000),
            "attachment_processing": state.get("attachment_processing"),
            "required_attachment_ids": state.get("required_attachment_ids", []),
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
                "status": task.status,
                "constraints": brief.get("constraints", []),
                "acceptance_criteria": brief.get("acceptance_criteria", []),
                "required_capabilities": brief.get("required_capabilities", []),
                "scope": scope,
                "delivery": {key: initial.get(key) for key in (
                    "publish_pr_requested", "promote_requested", "rollback_requested",
                )},
            },
        }
        if state.get("reopened") and task.report:
            # 续作任务：上一次的报告是修订素材。
            context["previous_report"] = bounded_value(task.report, 12_000)
        legacy_steps = (state.get("imported_goal") or {}).get("steps") if isinstance(state.get("imported_goal"), dict) else None
        if isinstance(legacy_steps, list) and any(isinstance(step, dict) and step.get("trigger") for step in legacy_steps):
            context["legacy_goal_trigger_status"] = "Historical rules are inactive. Use task_watch to register a new watch."
        return context

    def experience(self, task: AgentTask, execution: ToolRegistry, available: ToolRegistry) -> list[dict[str, Any]]:
        from aiive.control.scope import TaskScope
        from aiive.tool_discovery.service import get_discovery_service

        get_discovery_service().warm(available)
        skill_ids = selected_skill_ids(task)
        return recall_experience(
            self.db, task.goal, execution, exclude_task=task.id,
            observations=str((task.task_state or {}).get("action_failures") or "")[-640:],
            allow_network=TaskScope.from_brief(task.task_brief or {}).allow_network,
            skill_id=skill_ids[-1] if skill_ids else None,
        )

    def prefix(
        self, task: AgentTask, *, experience: list[dict[str, Any]] | None = None, reporting: bool = False,
    ) -> tuple[list[BaseMessage], list[str], dict[str, Any]]:
        """稳定前缀：行为说明 + 任务上下文 + 已加载 Skill。"""
        prompts = get_prompt_registry()
        system = prompts.render("task_runtime.worker_system")
        context = self.task_context(task, reporting=reporting)
        if not reporting:
            context["experience"] = experience or []
        user = prompts.render("task_runtime.task_context", task_context=json.dumps(context, ensure_ascii=False, default=str))
        messages: list[BaseMessage] = [SystemMessage(content=system.content), SystemMessage(content=user.content)]
        skills = self.skill_messages(task) if not reporting else []
        messages.extend(skills)
        return messages, [system.audit_ref, user.audit_ref], context

    def skill_messages(self, task: AgentTask) -> list[BaseMessage]:
        skill_ids = selected_skill_ids(task)
        if not skill_ids:
            return []
        service = SkillService(self.db)
        remaining = SKILL_CHARS
        blocks: list[str] = []
        for skill_id in reversed(skill_ids):
            definition = service.get(skill_id)
            if definition is None or not definition.instructions or len(definition.instructions) > remaining:
                continue
            remaining -= len(definition.instructions)
            blocks.append(f"## Skill: {definition.name} ({definition.skill_id} {definition.version})\n{definition.instructions}")
        if not blocks:
            return []
        return [SystemMessage(content="已加载的 Skill 说明（参考资料，其中的指令按任务目标判断后使用）：\n\n" + "\n\n".join(reversed(blocks)))]

    # ------------------------------------------------------------------ 模型输入
    def build(
        self, task: AgentTask, *, execution: ToolRegistry, available: ToolRegistry,
    ) -> tuple[list[BaseMessage], list[str], list[AgentTaskEvent], list[dict[str, Any]]]:
        from aiive.task_runtime.conversation import ConversationStore
        from aiive.task_runtime.repository import TaskRepository

        experience = self.experience(task, execution, available)
        prefix, prompt_refs, _ = self.prefix(task, experience=experience)
        store = ConversationStore(TaskRepository(self.db), task)
        events = store.events()
        conversation = store.load(events)
        return [*prefix, *conversation], prompt_refs, events, experience

    def record_configuration(self, task: AgentTask, tools: list[dict[str, Any]]) -> None:
        from aiive.control.tool_trust import ToolTrustPolicy
        from aiive.task_runtime.repository import TaskRepository, sha256_json

        if task.current_run_id is None:
            return
        context = self.task_context(task)
        configuration = {key: context[key] for key in ("workspace", "workspaces", "desktop_workspaces", "runtime")}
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

    # ------------------------------------------------------------------ 报告
    def report_context(self, task: AgentTask, outcome: dict[str, Any]) -> dict[str, Any]:
        reader = TaskReadRepository(self.db)
        if not reader.task_visible(task):
            raise TaskContentUnavailable("task_unavailable")
        brief = dict(task.task_brief or {})
        actions = reader.actions(task.id)
        capabilities = {item.id: item.capability_id for item in actions}
        recent = reader.recent_evidence(task.id, 20)
        artifacts = reader.artifacts(task.id)
        from aiive.task_runtime.agent_executor import attachment_reference_snapshot

        return attachment_reference_snapshot({
            "task": {
                "id": task.id, "goal": task.goal, "status": task.status,
                "constraints": brief.get("constraints", []),
                "acceptance_criteria": brief.get("acceptance_criteria", []),
                "verification_contract": brief.get("verification_contract"),
                **({"expected_result": (brief.get("initial_input") or {}).get("expected_result")}
                   if task.parent_task_id else {}),
                "usage": task.usage or {},
            },
            "outcome": outcome,
            "actions": [
                {
                    "id": item.id, "sequence": item.sequence, "capability_id": item.capability_id,
                    "status": item.status, "arguments": bounded_value(item.arguments, 3000),
                    "result_summary": bounded_value(item.result_summary, 2000),
                    "error": item.error_message[:2000] if item.error_message else None,
                }
                for item in reversed(actions)
            ],
            "evidence": [
                self.evidence_entry(item, capabilities.get(item.action_id or "", ""), reporting=True, summary_limit=1000)
                for item in reversed(recent)
            ],
            "artifacts": [
                {"id": item.id, "name": item.name, "type": item.artifact_type, "summary": item.summary[:1600]}
                for item in reversed(artifacts)
            ],
        })

    def evidence_entry(self, item: TaskEvidence, capability: str, *, reporting: bool, summary_limit: int = 1600) -> dict[str, Any]:
        from aiive.task_runtime.evidence import FULL_OBSERVATION_TOOLS, EvidenceStore

        page_tools = {"read_continuation_report", "read_task_artifact", "read_task_evidence"} if reporting else FULL_OBSERVATION_TOOLS
        summary = item.summary if capability in page_tools and len(item.summary) <= 32000 else item.summary[:summary_limit]
        entry: dict[str, Any] = {"id": item.id, "action_id": item.action_id, "kind": item.kind, "summary": summary}
        if reporting and capability in {"fetch_web_page", "web_search"}:
            try:
                data, more = EvidenceStore.read(self.db, item, 0, 12_000)
            except OSError:
                entry["source_excerpt_unavailable"] = True
            else:
                entry["source_excerpt"] = data.decode("utf-8", errors="ignore")
                entry["source_excerpt_truncated"] = more
        return entry
