"""Main Agent 唯一可见的 Persistent Task 元工具。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import override, Any

from fastapi.encoders import jsonable_encoder

from aiive.context.run_context import MAX_WEB_SEARCH_CALLS_PER_TURN, RunContext
from aiive.db.base import SessionLocal
from aiive.task_runtime.repository import TaskRepository
from aiive.task_runtime.schemas import (
    HandoffContext, TaskBudget, VerificationContract, WorkspaceRequest,
)
from aiive.tools.base import BaseTool
from aiive.tools.quick_web_search import QUICK_WEB_SEARCH_TIMEOUT_SECONDS, QuickWebSearchTool
from aiive.tools.registry import CapabilitySafetySchema, ToolDefinition, ToolRegistry


TASK_STATUS_INLINE_CHARS = 4000
TASK_DETAILS_PAGE_CHARS = 1800


def _require_context(ctx: RunContext | None) -> RunContext:
    if ctx is None or not ctx.thread_id:
        raise ValueError("task_meta_tool_requires_run_context")
    return ctx


class DelegateTaskTool(BaseTool):
    @override
    def _run(self,
        goal: str,
        skill_id: str = "",
        title: str = "",
        acceptance_criteria: list[str] | None = None,
        constraints: list[str] | None = None,
        allowed_roots: list[str] | None = None,
        allowed_capabilities: list[str] | None = None,
        required_capabilities: list[str] | None = None,
        allowed_hosts: list[str] | None = None,
        allow_network: bool | None = None,
        allow_secrets: bool = False,
        env: dict[str, str | None] | None = None,
        target_node_id: str = "",
        budgets: dict[str, Any] | None = None,
        attachment_ids: list[str] | None = None,
        skill_ids: list[str] | None = None,
        workspace_requests: list[dict[str, Any]] | None = None,
        handoff_context: dict[str, Any] | None = None,
        verification_contract: dict[str, Any] | None = None,
        ctx: RunContext | None = None,
        *, publish_pr: bool = False, promote: bool = False, rollback: bool = False,
        read_only: bool = False, capability_gap_task_id: str = "",
    ) -> dict[str, Any]:
        run_ctx = _require_context(ctx)
        raw_brief: dict[str, Any] = {
            "acceptance_criteria": acceptance_criteria or [],
            "constraints": constraints or [],
            "required_capabilities": required_capabilities or [],
            "workspace_requests": workspace_requests or [],
            "skill_ids": list(dict.fromkeys([*([skill_id] if skill_id else []), *(skill_ids or [])])),
            "handoff_context": handoff_context or {},
            "verification_contract": verification_contract or {},
            "scope": {
                **({"allowed_roots": allowed_roots} if allowed_roots is not None else {}),
                **({"allowed_capabilities": allowed_capabilities} if allowed_capabilities is not None else {}),
                **({"allowed_hosts": allowed_hosts} if allowed_hosts is not None else {}),
                **({"allow_network": allow_network} if allow_network is not None else {}),
                "allow_secrets": allow_secrets,
                "read_only": read_only,
                "env": env or {},
            },
            "initial_input": {
                **({"publish_pr_requested": True} if publish_pr else {}),
                **({"promote_requested": True} if promote else {}),
                **({"rollback_requested": True} if rollback else {}),
                "attachment_ids": attachment_ids or [],
                **({"user_timezone": run_ctx.user_timezone} if run_ctx.user_timezone else {}),
            },
        }
        db = SessionLocal()
        try:
            from aiive.task_runtime.capability_gap import prepare_gap_repair, link_gap_sources

            repair_id = None
            parent = None
            evidence = {}
            if capability_gap_task_id:
                parent, repair_id, evidence, existing = prepare_gap_repair(db, run_ctx.thread_id, capability_gap_task_id)
                if existing is not None:
                    return {"task_id": existing.id, "status": existing.status, "title": existing.title,
                            "already_delegated": True}
                raw_brief["initial_input"]["capability_gap"] = evidence
            task = TaskRepository(db).create_task(
                task_id=repair_id,
                thread_id=run_ctx.thread_id,
                source_turn_record_id=run_ctx.turn_record_id or None,
                goal=goal,
                title=title or None,
                task_brief=raw_brief,
                budgets=budgets,
                target_node_id=target_node_id or None,
            )
            if parent is not None:
                link_gap_sources(db, task.id, parent, evidence)
            db.commit()
            return {
                "task_id": task.id,
                "status": task.status,
                "title": task.title,
                "skill_ids": raw_brief["skill_ids"],
                "summary": "任务已进入持久执行队列；结束后对话会跟进，状态、审批和产物也可在任务中心查看。",
            }
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()



class GetTaskStatusTool(BaseTool):
    @override
    def _run(
        self,
        task_id: str,
        details_cursor: str = "",
        evidence_id: str = "",
        evidence_offset: int = 0,
        ctx: RunContext | None = None,
    ) -> dict[str, Any]:
        run_ctx = _require_context(ctx)
        db = SessionLocal()
        try:
            from aiive.forget.concurrency import acquire_forget_shared_lock
            acquire_forget_shared_lock(db)
            repo = TaskRepository(db)
            task = repo.get_task(task_id)
            if task is None or task.thread_id != run_ctx.thread_id:
                raise ValueError("task_not_found")
            if evidence_id:
                from aiive.task_runtime.evidence import EvidenceStore
                from aiive.task_runtime.read_repository import TaskReadRepository
                from aiive.tools.task_file_tools import read_text_task_file

                evidence = TaskReadRepository(db).get_evidence(task.id, evidence_id)
                return {"task_id": task.id, "evidence": read_text_task_file(
                    evidence, EvidenceStore.read, db, evidence_offset, TASK_DETAILS_PAGE_CHARS,
                )}
            detail = repo.detail(task, include_events=False)
            result: dict[str, Any] = {
                "task_id": task.id,
                "title": task.title,
                "status": task.status,
                "created_at": task.created_at.isoformat(),
                "completed_at": task.completed_at.isoformat() if task.completed_at else None,
                "usage": task.usage or {},
                "budgets": task.budgets or {},
                "artifact_count": len(detail["artifacts"]),
            }
            from aiive.task_runtime.capability_gap import gap_evidence
            source_gap = ((task.task_brief or {}).get("initial_input") or {}).get("capability_gap")
            if isinstance(source_gap, dict):
                result["repair_source_task_id"] = source_gap.get("source_task_id")
            gap = gap_evidence(db, task)
            if gap:
                result["capability_gap"] = {key: gap[key] for key in ("source_task_id", "missing", "unmatched_query")}
            pause = (task.task_state or {}).get("budget_pause")
            if isinstance(pause, dict):
                result["budget_pause"] = pause
            report = task.report or {}
            repair = next((action for action in reversed(detail["actions"])
                           if action["capability_id"] == "run_selfdev_repair"
                           and action["status"] in {"dispatched", "running", "unknown"}), None)
            if repair is not None:
                from aiive.selfdev.repair_guard import RepairJournal, default_state_dir

                journal = RepairJournal(default_state_dir() / "runs").read(repair["id"])
                result["selfdev_progress"] = {
                    "action_id": repair["id"], "action_status": repair["status"],
                    **{key: journal[key] for key in ("phase", "status", "updated_at") if key in journal},
                }
            for key in ("budget_exhausted", "stop_reason"):
                if key in report:
                    result[key] = report[key]
            approvals = jsonable_encoder([
                item for item in detail["approvals"] if item["status"] == "pending"
            ], sqlalchemy_safe=False)
            details = {
                "report": task.report,
                "pending_approvals": approvals,
            }
            if task.last_error:
                details["last_error"] = task.last_error
            request = {"goal": task.goal, "acceptance_criteria": (task.task_brief or {}).get("acceptance_criteria") or []}
            if len(json.dumps(request, ensure_ascii=False)) > TASK_STATUS_INLINE_CHARS // 2:
                details.update(request)
            else:
                result.update(request)
            inline = {**result, **details}
            if not details_cursor and len(json.dumps(inline, ensure_ascii=False)) <= TASK_STATUS_INLINE_CHARS:
                return inline

            # 页游标绑定本次详情内容，防止任务或审批更新时把两份快照拼在一起。
            serialized = json.dumps(details, ensure_ascii=False, sort_keys=True)
            version = hashlib.sha256(f"{task.id}:{serialized}".encode()).hexdigest()[:16]
            offset = 0
            if details_cursor:
                cursor_version, _, cursor_offset = details_cursor.partition(":")
                if cursor_version != version:
                    raise ValueError("task_details_changed")
                offset = int(cursor_offset)
                if not 0 < offset < len(serialized):
                    raise ValueError("invalid_task_details_cursor")
            end = min(offset + TASK_DETAILS_PAGE_CHARS, len(serialized))
            return {
                **result,
                "pending_approval_count": len(approvals),
                "details_page": {
                    "content": serialized[offset:end],
                    "offset": offset,
                    "total_chars": len(serialized),
                    "next_cursor": f"{version}:{end}" if end < len(serialized) else None,
                },
            }
        finally:
            db.close()



class CancelTaskTool(BaseTool):
    @override
    def _run(self, task_id: str, ctx: RunContext | None = None) -> dict[str, Any]:
        run_ctx = _require_context(ctx)
        db = SessionLocal()
        try:
            repo = TaskRepository(db)
            task = repo.get_task(task_id)
            if task is None or task.thread_id != run_ctx.thread_id:
                raise ValueError("task_not_found")
            task = repo.cancel_task(task_id)
            db.commit()
            return {"task_id": task.id, "status": task.status}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()



class SendTaskInputTool(BaseTool):
    @override
    def _run(self, task_id: str, content: str, ctx: RunContext | None = None) -> dict[str, Any]:
        run_ctx = _require_context(ctx)
        db = SessionLocal()
        try:
            repo = TaskRepository(db)
            task = repo.get_task(task_id)
            if task is None or task.thread_id != run_ctx.thread_id:
                raise ValueError("task_not_found")
            task = repo.send_input(task_id, content)
            db.commit()
            return {"task_id": task.id, "status": task.status, "input_accepted": True}
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()



def _registration(
    capability_id: str,
    description: str,
    parameters: dict[str, Any],
    tool_type: type[BaseTool],
) -> BaseTool:
    return tool_type(ToolDefinition(
        safety=CapabilitySafetySchema(
            capability_id=capability_id,
            definition_source="task_runtime",
            definition_trust_level="trusted_core",
            risk_level="low",
            allowed_instruction_sources=["trusted_user_command"],
            effect_mode="db_transactional",
        ),
        description=description,
        parameters=parameters,
    ))


class ListSkillsTool(BaseTool):
    @override
    def _run(self) -> dict[str, Any]:
        from aiive.skills.catalog import SkillService

        with SessionLocal() as db:
            skills = [skill.as_dict() for skill in SkillService(db).list()]
        return {
            "skills": skills,
            "hint": "将选中的 skill_id 传给 delegate_task 以加载工作指引和联网需求。实际执行受任务授权、服务端策略和审批约束。",
        }


class SearchWorkerCapabilitiesTool(BaseTool):
    @override
    def _run(
        self, query: str = "", capability_id: str = "", target_node_id: str = "",
        ctx: RunContext | None = None,
    ) -> dict[str, Any]:
        from aiive.desktop.registry_overlay import build_registry_for_thread
        from aiive.runtime.agent_core import discover_capabilities
        from aiive.db.models import Event
        from aiive.experience.families import family_for
        from aiive.experience.insights import source_payload
        from aiive.forget.concurrency import acquire_forget_shared_lock
        from aiive.forget.durable_sources import persist_sources

        run_ctx = _require_context(ctx)
        with SessionLocal() as db:
            registry = build_registry_for_thread(db, run_ctx.thread_id, target_node_id or None)
            if capability_id:
                definition = registry.definition(capability_id)
                return {"capability_id": capability_id, "available": definition is not None, "definition": definition}
            if query.strip():
                request = db.get(Event, run_ctx.source_event_ids[0]) if run_ctx.source_event_ids else None
                family = family_for(str(request.payload.get("content") or "")) if request else "general"
                acquire_forget_shared_lock(db)
                result = discover_capabilities(db, registry, registry, query, family)
                if result.get("experience_uses") and run_ctx.turn_record_id:
                    refs = source_payload(db, result["experience_uses"])
                    persist_sources(db, "experience_turn_context", run_ctx.turn_record_id, {
                        "source_turn_record_id": refs.get("turn_record", []),
                        "source_event_ids": refs.get("event", []),
                        "memory_ids": refs.get("memory_record", []),
                    })
                    db.commit()
                return result
            from aiive.desktop.connection_manager import desktop_connection_manager
            from aiive.desktop.node_service import desktop_node_service

            devices = [{"node_id": node.id, "name": node.name, "platform": node.platform,
                        "online": node.status == "online" and desktop_connection_manager.is_connected(node.id)}
                       for node in desktop_node_service.list_nodes(db)]
            return {"desktop_devices": devices, "namespaces": [
                group.summary(key) for key, group in sorted(registry.discovery_index().groups.items())
            ]}



def build_main_agent_registry() -> ToolRegistry:
    """User-facing task, attachment, reminder, memory and privacy controls."""
    registry = ToolRegistry()
    registry.register(_registration(
        "list_skills",
        "列出可用于持久任务的 Skill、相关能力和联网要求。",
        {},
        ListSkillsTool,
    ))
    registry.register(_registration(
        "search_worker_capabilities",
        "空参数列出已登记电脑的名称、节点 ID、在线状态和工具命名空间。按关键词搜索能力或按 capability_id 查看完整参数。"
        + "包含内置工具、在线桌面与已启用的 MCP。本轮可绑定已验证的 JSON 转换。需要工作区、网络或设备授权的能力可用于持久任务。",
        {
            "query": {"type": "str", "description": "工具关键词、用途或命名空间名称"},
            "capability_id": {"type": "str", "description": "精确能力 ID，返回完整定义"},
            "target_node_id": {"type": "str", "description": "可选，与 delegate_task 的桌面节点一致"},
        },
        SearchWorkerCapabilitiesTool,
    ))
    registry.register(_registration(
        "delegate_task",
        "委派目标，后台持续执行并交付。自动关联用户消息和可见材料。"
        + "可补充明确的约束、验收和交付意图。仅在任务创建者明确要求时传入 budgets。",
        {
            "goal": {"type": "str", "required": True, "minLength": 1},
            "capability_gap_task_id": {"type": "str", "description": "自进化修复时传 get_task_status 返回的 capability_gap.source_task_id。自动关联原目标、验收条件和缺失证据；重复提交复用同一个修复任务。"},
            "skill_id": {
                "type": "str",
                "description": "可选 Skill ID；先用 list_skills 查询。",
            },
            "attachment_ids": {"type": "list", "description": "需要逐项处理的附件 ID。来源会话中的可见附件可由 Worker 自行发现。"},
            "title": {"type": "str", "description": "简短任务标题，完整目标和约束请写入 goal 和 constraints。"},
            "acceptance_criteria": {"type": "list"},
            "constraints": {"type": "list"},
            "allowed_roots": {
                "type": "list",
                "description": "用户显式限定的绝对路径根。省略时使用可用的项目和已配置的目录。",
            },
            "allowed_capabilities": {
                "type": "list",
                "description": "显式能力白名单。省略时 Worker 按需发现可用工具。",
            },
            "required_capabilities": {
                "type": "list", "items": {"type": "string"},
                "description": "可选，列出用户明确要求使用的能力 ID。",
            },
            "allowed_hosts": {"type": "list", "description": "可选联网域名白名单"},
            "allow_network": {"type": "bool", "description": "显式允许或禁用通用网络访问。省略时按已配置的连接和工具授权解析。"},
            "publish_pr": {"type": "bool", "default": False, "description": "用户明确要求时，使用已配置的 GitHub Publisher 提交经验证的草稿 PR 并检查 CI。"},
            "promote": {"type": "bool", "description": "用户明确要求晋升当次通过验证的候选时设为 true。"},
            "rollback": {"type": "bool", "description": "用户明确要求回滚运行版本时设为 true。"},
            "allow_secrets": {"type": "bool", "default": False},
            "read_only": {"type": "bool", "description": "用户明确只要求阅读或审查时设为 true。"},
            "workspace_requests": {
                "type": "list", "schema": {"type": "array", "items": WorkspaceRequest.model_json_schema()},
                "description": "可选，明确指定目录、桌面目录、隔离方式或访问范围。访问 AIive 项目时可自动创建隔离候选。",
            },
            "skill_ids": {"type": "list", "items": {"type": "string"}, "description": "用户选定的初始 Skill ID。"},
            "handoff_context": {
                "type": "dict", "schema": HandoffContext.model_json_schema(),
                "description": "交接关键用户决定、事实、限制、排除方案、已尝试路径和来源 ID。",
            },
            "verification_contract": {
                "type": "dict", "schema": VerificationContract.model_json_schema(),
                "description": "可验证的验收条件与所需证据类型。",
            },
            "env": {"type": "dict", "description": "当前代码任务的 Bash 环境变量覆盖，null 表示移除"},
            "target_node_id": {"type": "str", "description": "目标电脑的节点 ID。桌面目录请求省略节点时使用线程绑定或唯一在线设备。"},
            "budgets": {"type": "dict", "schema": TaskBudget.model_json_schema()},
        },
        DelegateTaskTool,
    ))
    registry.register(_registration(
        "get_task_status",
        "查询当前对话任务的原始目标、验收标准、状态、预算、用量、报告和待审批项。详情较长时返回 details_page，"
        + "按顺序读取 JSON 文本 content；长目标和验收标准也可能在分页中。用同一 task_id 和 next_cursor 续读。"
        + "如返回 task_details_changed，去掉游标重新查询。budget_exhausted 为 true 时，报告仅基于已完成的行动。"
        + "传报告中的 evidence_id 可读取原始证据文本，按 evidence.next_offset 续读。",
        {
            "task_id": {"type": "str", "required": True, "minLength": 1},
            "details_cursor": {
                "type": "str", "minLength": 18, "maxLength": 27,
                "pattern": "^[0-9a-f]{16}:[0-9]{1,10}$",
                "description": "上一页 details_page.next_cursor 的原值；首次查询省略。",
            },
            "evidence_id": {"type": "str", "minLength": 1, "maxLength": 64},
            "evidence_offset": {"type": "int", "minimum": 0},
        },
        GetTaskStatusTool,
    ))
    registry.register(_registration(
        "cancel_task", "取消当前对话所属的持久任务；不会重复执行已经在途的未知外部副作用。",
        {"task_id": {"type": "str", "required": True, "minLength": 1}},
        CancelTaskTool,
    ))
    registry.register(_registration(
        "send_task_input", "向等待用户信息的持久任务追加输入并唤醒它。",
        {
            "task_id": {"type": "str", "required": True, "minLength": 1},
            "content": {"type": "str", "required": True, "minLength": 1},
        },
        SendTaskInputTool,
    ))
    from aiive.tools.attachment_tools import register_attachment_tools
    from aiive.tools.operation_executor import GetToolOperationStatusTool
    from aiive.tools.registry import get_tool_registry

    register_attachment_tools(registry)
    registry.register(_registration(
        "get_tool_operation_status",
        "按 operation_id 查询当前对话的工具操作。仅 committed 返回确认结果。",
        {"operation_id": {"type": "str", "required": True, "minLength": 1, "maxLength": 36}},
        GetToolOperationStatusTool,
    ))
    builtin = get_tool_registry()
    search = builtin.get("web_search")
    assert search is not None
    registry.register(QuickWebSearchTool(ToolDefinition(
        safety=replace(search.safety, timeout_seconds=QUICK_WEB_SEARCH_TIMEOUT_SECONDS),
        description=f"即时搜索公开网页，每轮最多请求 {MAX_WEB_SEARCH_CALLS_PER_TURN} 次，每次最多返回 3 条带来源链接的外部证据。",
        parameters={"query": {"type": "str", "minLength": 1, "pattern": r"\S", "required": True}},
    )))
    for name in (
        "get_runtime_identity", "fetch_web_page", "schedule_reminder", "list_reminders", "cancel_reminder",
        "confirm_reminder", "snooze_reminder", "memory_search", "memory_timeline", "remember_or_update",
        "history_search", "read_experience_episode", "forget", "forget_status",
    ):
        tool = builtin.get(name)
        if tool is not None:
            registry.register(tool)
    return registry
