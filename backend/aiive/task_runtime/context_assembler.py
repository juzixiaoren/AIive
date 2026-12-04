"""独立 Task Context；从不加载 Conversation raw history 或 Tool Event。"""
from __future__ import annotations

import json
import hashlib
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from aiive.core.message_time import as_utc, timestamp
from aiive.core.scheduling_time import user_timezone
from aiive.db.models import AgentRun, AgentTask, TaskEvidence
from aiive.prompts import get_prompt_registry
from aiive.skills.catalog import SkillService, selected_skill_ids
from aiive.task_runtime.workspace import backend_workspaces, local_workspace
from aiive.task_runtime.evidence import EvidenceStore, FULL_OBSERVATION_TOOLS
from aiive.task_runtime.tool_injection import build_tool_view, discovery_state
from aiive.tools.registry import ToolRegistry


def _evidence_entry(db: Session, item: TaskEvidence, capability: str, reporting: bool) -> dict[str, Any]:
    page_tools = {"read_continuation_report", "read_task_artifact", "read_task_evidence"} if reporting else FULL_OBSERVATION_TOOLS
    summary = item.summary if capability in page_tools and len(item.summary) <= 32000 else item.summary[:1600]
    entry: dict[str, Any] = {"id": item.id, "action_id": item.action_id, "kind": item.kind, "summary": summary}
    if reporting and capability in {"fetch_web_page", "web_search"}:
        try:
            data, more = EvidenceStore.read(db, item, 0, 12_000)
        except OSError:
            entry["source_excerpt_unavailable"] = True
        else:
            entry["source_excerpt"] = data.decode("utf-8", errors="ignore")
            entry["source_excerpt_truncated"] = more
    return entry


class TaskContextAssembler:
    def __init__(self, db: Session):
        self.db: Session = db

    def snapshot(
        self,
        task: AgentTask,
        capabilities: list[dict[str, Any]],
        *,
        registry: ToolRegistry | None = None,
        discovery_registry: ToolRegistry | None = None,
        reporting: bool = False,
    ) -> dict[str, Any]:
        """构造 Task Context 快照。

        capabilities 是常驻能力定义（不是全量清单）。可选工具通过
        tools.discovered / tools.loaded 暴露，且每次都按当前注册表重建，
        因此注册、卸载或定义变化不会被旧缓存掩盖。
        """
        from aiive.task_runtime.read_repository import TaskReadRepository, TaskContentUnavailable
        from aiive.task_runtime.continuation import continuation_context
        from aiive.task_runtime.handoff import origin_context
        from aiive.task_runtime.workspace import discover_project_resources
        reader = TaskReadRepository(self.db)
        if not reader.task_visible(task):
            raise TaskContentUnavailable("task_unavailable")
        continuation = continuation_context(reader, task)
        initial = (task.task_brief or {}).get("initial_input") or {}
        device_zone = initial.get("user_timezone") if isinstance(initial, dict) else None
        zone = user_timezone(device_zone if isinstance(device_zone, str) else None) or "UTC"
        current_run = self.db.get(AgentRun, task.current_run_id) if task.current_run_id else None
        if current_run is not None and (current_run.task_id != task.id or current_run.completed_at is not None):
            current_run = None
        previous_runs = self.db.query(AgentRun).filter(
            AgentRun.task_id == task.id, AgentRun.completed_at.is_not(None),
        )
        if current_run is not None:
            previous_runs = previous_runs.filter(AgentRun.run_index < current_run.run_index)
        runs = reader.filter_children(
            "agent_run", previous_runs.order_by(AgentRun.run_index.desc()).limit(20).all(),
        )[:5]
        now = datetime.now(timezone.utc)
        skill_ids = selected_skill_ids(task)
        skills: list[dict[str, Any]] = []
        if not reporting and skill_ids:
            service = SkillService(self.db)
            remaining = 12_000
            for skill_id in reversed(skill_ids):
                definition = service.get(skill_id)
                if definition is None:
                    skills.append({"skill_id": skill_id, "status": "unavailable"})
                    continue
                entry = definition.as_dict(include_instructions=True)
                if len(definition.instructions) > remaining:
                    entry.pop("instructions")
                    entry["status"] = "context_budget_exceeded"
                else:
                    remaining -= len(definition.instructions)
                skills.append(entry)
            skills.reverse()
        tool_view = {}
        experience = []
        if not reporting:
            execution, available = self._registries(task, registry, discovery_registry)
            from aiive.tool_discovery.service import get_discovery_service

            get_discovery_service().warm(available)
            from aiive.control.scope import TaskScope
            from aiive.runtime.agent_core import recall_experience

            experience = recall_experience(
                self.db, task.goal, execution, exclude_task=task.id,
                observations=str((task.task_state or {}).get("action_failures") or "")[-640:],
                allow_network=TaskScope.from_brief(task.task_brief or {}).allow_network,
                skill_id=skill_ids[-1] if skill_ids else None,
            )
            tool_view = build_tool_view(
                execution,
                capabilities,
                discovery_state(task.task_state or {}),
                discovery_registry=available,
            )
        actions = reader.actions(task.id)
        evidence = reader.recent_evidence(task.id, 20)
        capabilities_by_action = {a.id: a.capability_id for a in actions}
        artifacts = reader.artifacts(task.id)
        event_types = ["legacy_trigger_received", "user_input_received", "watch_triggered", "watch_failed", "approval_denied",
                       "task_recovered", "action_invalidated"]
        if not reporting:
            event_types.extend(("tool_search", "tool_describe", "worker_context", "verification_rejected", "action_replay_blocked"))
        events = reader.signals(task.id, event_types)
        # At the first decision after a wake, include new external observations after the saved cursor.
        # Pending/unknown actions, artifacts and receipts are always read from their authoritative tables.
        run_context = (current_run.input_snapshot or {}) if current_run else {}
        if "after_event_sequence" in run_context and "prompt_refs" not in run_context:
            after = run_context["after_event_sequence"]
            missed = reader.signals(task.id, event_types, limit=12, after_sequence=after)
            by_sequence = {e.sequence: e for e in [*events, *missed] if e.event_type in event_types}
            events = sorted(by_sequence.values(), key=lambda e: -e.sequence)[:12]
        state = dict(task.task_state or {})
        if state.get("imported_goal") and not reader.plan_visible(task):
            state.pop("imported_goal")
        brief = dict(task.task_brief or {})
        if brief.get("scope"):
            scope = dict(brief["scope"])
            scope["env"] = sorted((scope.get("env") or {}).keys())
            brief["scope"] = scope
        workspace = local_workspace(task)
        desktop = [item for item in brief.get("workspace_requests", []) if item["resource"] == "desktop_directory"]
        if task.target_node_id:
            from aiive.desktop.connection_manager import desktop_connection_manager

            desktop = [{**item, "node_id": task.target_node_id,
                        "online": desktop_connection_manager.is_connected(task.target_node_id)} for item in desktop]
        if not desktop and (brief.get("scope") or {}).get("resolve_roots"):
            from aiive.desktop.node_service import desktop_node_service
            from aiive.task_runtime.workspace import effective_scope

            node = desktop_node_service.resolve_task_node(self.db, task.thread_id, task.target_node_id)
            if node is not None:
                desktop = [{"node_id": node.id, "root": root, "access": "read_write"}
                           for root in effective_scope(task, desktop=True, node_id=node.id).allowed_roots]
        from aiive.task_runtime.budget import COUNTERS, consumed

        return {
            **({"continuation": continuation} if continuation is not None else {}),
            "workspace": workspace or None,
            "workspaces": list(backend_workspaces(task).values()),
            "action_batch_limit": (current_run.input_snapshot or {}).get("action_batch_limit") if current_run else None,
            "desktop_workspaces": desktop,
            "conversation_origin": origin_context(self.db, task),
            "project_resources": discover_project_resources(task),
            "handoff": brief.get("handoff_context"),
            "worker_handoff": state.get("worker_handoff"),
            "verification_contract": brief.get("verification_contract"),
            "temporal": {
                "current_time": timestamp(now, zone),
                "timezone": zone,
                "task_created_at": timestamp(task.created_at, zone),
                "task_age_seconds": max(0, int((now - as_utc(task.created_at)).total_seconds())) if task.created_at else None,
                "current_run": _run_time(current_run, zone) if current_run is not None else None,
                "completed_runs": [_run_time(run, zone) for run in runs],
            },
            "task": {
                "id": task.id,
                "goal": task.goal,
                "status": task.status,
                "brief": _bounded_value({key: value for key, value in brief.items() if key not in {"goal", "handoff_context", "verification_contract"}}, 20_000),
                "state": _compact_task_state(state),
                "budgets": task.budgets or {},
                "usage": task.usage or {},
                **({"utc_day_usage": {key: consumed(task, key) for key in COUNTERS}}
                   if (task.budgets or {}).get("period") == "day" else {}),
            },
            "actions": [
                {
                    "id": item.id,
                    "sequence": item.sequence,
                    "created_at": timestamp(item.created_at, zone),
                    "capability_id": item.capability_id,
                    "workspace_id": item.workspace_id,
                    "status": item.status,
                    "arguments": _bounded_value(item.arguments, 3000),
                    "result_summary": _bounded_value(item.result_summary, 2000),
                    "error": item.error_message[:2000] if item.error_message else None,
                }
                for item in reversed(actions)
            ],
            "evidence": [
                _evidence_entry(self.db, item, capabilities_by_action.get(item.action_id or "", ""), reporting)
                for item in reversed(evidence)
            ],
            "artifacts": [
                {"id": item.id, "name": item.name, "type": item.artifact_type, "summary": item.summary[:1600]}
                for item in reversed(artifacts)
            ],
            "signals": [
                {"id": item.id, "sequence": item.sequence, "created_at": timestamp(item.created_at, zone),
                 "event_type": item.event_type, "payload": _bounded_value(item.payload, 4000)}
                for item in reversed(events)
            ],
            "tools": tool_view,
            "skills": skills,
            "experience": experience,
        }

    def messages(
        self,
        task: AgentTask,
        capabilities: list[dict[str, Any]],
        *,
        registry: ToolRegistry | None = None,
        discovery_registry: ToolRegistry | None = None,
    ) -> tuple[list[dict[str, str]], dict[str, Any], list[str]]:
        snapshot = self.snapshot(
            task, capabilities, registry=registry, discovery_registry=discovery_registry,
        )
        messages, prompt_refs = self.render(snapshot)
        return messages, snapshot, prompt_refs

    def render(self, snapshot: dict[str, Any]) -> tuple[list[dict[str, str]], list[str]]:
        prompts = get_prompt_registry()
        system = prompts.render("task_runtime.worker_system")
        from copy import deepcopy

        prompt_snapshot = deepcopy(snapshot)
        evidence_ids = {item["id"] for item in prompt_snapshot["evidence"]}
        for action in prompt_snapshot["actions"]:
            result = action["result_summary"]
            if isinstance(result, dict) and result.get("evidence_id") in evidence_ids:
                result.pop("summary", None)
        for signal in prompt_snapshot["signals"]:
            if signal["event_type"] == "user_input_received" and isinstance(signal["payload"], dict):
                signal["payload"].pop("content", None)
        for group in ("resident", "available", "loaded"):
            for definition in prompt_snapshot["tools"].get(group, []):
                definition.pop("parameters", None)
                if definition.pop("input_schema", None) is not None and definition.get("status", "ready") == "ready":
                    definition.pop("description", None)
        # Binding and prompt metadata share the same exact selection snapshot.
        user = prompts.render(
            "task_runtime.task_context",
            task_context=json.dumps(prompt_snapshot, ensure_ascii=False, default=str),
        )
        return (
            [{"role": system.role, "content": system.content}, {"role": user.role, "content": user.content}],
            [system.audit_ref, user.audit_ref],
        )

    def _registries(
        self,
        task: AgentTask,
        registry: ToolRegistry | None,
        discovery_registry: ToolRegistry | None,
    ) -> tuple[ToolRegistry, ToolRegistry]:
        """返回（执行视图，发现视图）；调用方已提供的一侧直接复用。"""
        if registry is not None and discovery_registry is not None:
            return registry, discovery_registry
        from aiive.control.capability_broker import CapabilityBroker

        broker = CapabilityBroker(self.db)
        available = discovery_registry if discovery_registry is not None else broker.available_registry(task)
        return (
            registry if registry is not None else broker.registry_for(task, available=available),
            available,
        )

def _run_time(run: AgentRun, zone: str) -> dict[str, Any]:
    start, end = run.started_at, run.completed_at
    return {
        "run_index": run.run_index,
        "status": run.status,
        "created_at": timestamp(run.created_at, zone),
        "started_at": timestamp(start, zone),
        "completed_at": timestamp(end, zone),
        "duration_seconds": (as_utc(end) - as_utc(start)).total_seconds() if start and end else None,
    }


def _bounded_value(value: Any, max_chars: int) -> Any:
    """保留小对象原结构；大对象只进入可验证摘要，避免 Task Prompt 再次膨胀。"""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    if len(raw) <= max_chars:
        return value
    return {
        "truncated": True,
        "original_chars": len(raw),
        "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
        "preview": raw[:max_chars],
    }


def _compact_task_state(state: dict[str, Any]) -> dict[str, Any]:
    compact = dict(state)
    # 工具发现状态已在 snapshot.tools 中按当前注册表重建，这里不重复注入原始记录。
    compact.pop("quota_window", None)
    compact.pop("tool_discovery", None)
    compact.pop("searched_tool_queries", None)
    compact.pop("seen_tool_definitions", None)
    compact.pop("workspaces", None)
    compact.pop("worker_handoff", None)
    compact.pop("loaded_skill_ids", None)
    compact.pop("action_failures", None)
    compact.pop("validation_feedback", None)
    compact.pop("validation_messages", None)
    inputs = state.get("inputs")
    if isinstance(inputs, list):
        compact["inputs"] = [
            _bounded_value(item, 1500) for item in inputs[-10:]
        ]
        if len(inputs) > 10:
            compact["older_input_count"] = len(inputs) - 10
    imported_goal = compact.get("imported_goal")
    legacy_steps = imported_goal.get("steps") if isinstance(imported_goal, dict) else None
    if isinstance(legacy_steps, list) and any(isinstance(step, dict) and step.get("trigger") for step in legacy_steps):
        compact["legacy_goal_trigger_status"] = "Historical rules are inactive. Use task_watch to register a new watch."
    for key in ("plan", "last_decision", "imported_goal"):
        if key in compact:
            compact[key] = _bounded_value(compact[key], 6000)
    # Progress cursors are recovery state, never hide them inside a JSON preview.
    progress = compact.pop("attachment_processing", None)
    required = compact.pop("required_attachment_ids", None)
    result = _bounded_value(compact, 32_000)
    if progress is not None:
        result["attachment_processing"] = progress
    if required is not None:
        result["required_attachment_ids"] = required
    return result
