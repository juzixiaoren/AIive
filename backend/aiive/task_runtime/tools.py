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
from aiive.task_runtime.router import SELFDEV_TASK_TYPES, device_task_type, normalize_task_brief
from aiive.task_runtime.schemas import TaskBudget, ActionProposal
from aiive.task_runtime.goal_plan import GoalPlan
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
        task_type: str = "general",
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
        isolation_mode: str = "shared",
        env: dict[str, str | None] | None = None,
        deterministic_action: dict[str, Any] | None = None,
        target_node_id: str = "",
        budgets: dict[str, Any] | None = None,
        goal_plan: dict[str, Any] | None = None,
        attachment_ids: list[str] | None = None,
        ctx: RunContext | None = None,
        *, publish_pr: bool = False, capability_gap_task_id: str = "",
    ) -> dict[str, Any]:
        run_ctx = _require_context(ctx)
        if capability_gap_task_id and (
            task_type != "self_improvement" or goal_plan is not None or deterministic_action or target_node_id
        ):
            raise ValueError("capability_gap_requires_self_improvement_worker")
        if publish_pr and (not allow_network or goal_plan is not None or task_type not in SELFDEV_TASK_TYPES):
            raise ValueError("publish_pr_requires_selfdev_task_with_network")
        if goal_plan is not None:
            if attachment_ids:
                raise ValueError("goal_plan_attachment_authorization_not_supported")
            return _delegate_goal(
                run_ctx,
                goal=goal,
                title=title,
                raw_plan=goal_plan,
                acceptance_criteria=acceptance_criteria or [],
                constraints=constraints or [],
                budgets=budgets,
                scope={
                    "allowed_roots": allowed_roots or [], "allowed_capabilities": allowed_capabilities or [],
                    "allowed_hosts": allowed_hosts or [], "allow_network": bool(allow_network),
                    "allow_secrets": allow_secrets, "isolation_mode": isolation_mode, "env": env or {},
                },
            )
        selected_skill = None
        if skill_id:
            from aiive.skills.catalog import SkillService

            with SessionLocal() as skill_db:
                selected_skill = SkillService(skill_db).get(skill_id)
            if selected_skill is None:
                raise ValueError("skill_not_found")
        effective_task_type = (
            selected_skill.default_task_type
            if selected_skill is not None and task_type == "general"
            else task_type
        )
        if allowed_capabilities:
            # 调用方显式给出的能力列表是真实授权约束，保持 restricted。
            effective_capabilities = list(allowed_capabilities)
            capability_policy = "restricted"
        else:
            # Skill 只提供指令与网络需求，不再用技能 profile 缩小可发现能力面。
            effective_capabilities = []
            capability_policy = "unified"
        raw_brief = {
            "acceptance_criteria": acceptance_criteria or [],
            "constraints": constraints or [],
            "required_capabilities": required_capabilities or [],
            "scope": {
                "allowed_roots": allowed_roots or [],
                "allowed_capabilities": effective_capabilities,
                "capability_policy": capability_policy,
                "allowed_hosts": allowed_hosts or [],
                "allow_network": allow_network if allow_network is not None else bool(
                    selected_skill and selected_skill.requires_network
                ),
                "allow_secrets": allow_secrets,
                "isolation_mode": isolation_mode,
                "env": env or {},
            },
            "initial_input": {
                **({"publish_pr_requested": True} if publish_pr else {}),
                "attachment_ids": attachment_ids if attachment_ids is not None else [],
                **({"user_timezone": run_ctx.user_timezone} if run_ctx.user_timezone else {}),
                **({"skill_id": selected_skill.skill_id} if selected_skill else {}),
                **({"deterministic_action": deterministic_action} if deterministic_action else {}),
            },
        }
        effective_task_type = device_task_type(effective_task_type, target_node_id)
        brief = normalize_task_brief(effective_task_type, raw_brief)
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
                            "task_type": existing.task_type, "already_delegated": True}
                brief["initial_input"]["capability_gap"] = evidence
            task = TaskRepository(db).create_task(
                task_id=repair_id,
                thread_id=run_ctx.thread_id,
                source_turn_record_id=run_ctx.turn_record_id or None,
                goal=goal,
                title=title or None,
                task_type=effective_task_type,
                task_brief=brief,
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
                "task_type": task.task_type,
                "skill_id": selected_skill.skill_id if selected_skill else None,
                "summary": "任务已进入持久执行队列；结束后对话会跟进，状态、审批和产物也可在任务中心查看。",
            }
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()



def _delegate_goal(
    run_ctx: RunContext,
    *,
    goal: str,
    title: str,
    raw_plan: dict[str, Any],
    acceptance_criteria: list[str],
    constraints: list[str],
    budgets: dict[str, Any] | None,
    scope: dict[str, Any],
) -> dict[str, Any]:
    """把结构化计划落成"待确认"的长期目标任务（不入执行队列）。"""
    from aiive.task_runtime.goal_plan import GOAL_TASK_TYPE, GoalPlan, summarize
    from aiive.task_runtime.goal_service import GoalService

    payload = dict(raw_plan)
    if run_ctx.user_timezone:
        payload.setdefault("timezone", run_ctx.user_timezone)
    if acceptance_criteria and not payload.get("acceptance"):
        payload["acceptance"] = acceptance_criteria
    # 先做纯模型校验：计划非法时不落库，直接把可读错误返回给主 Agent。
    GoalPlan.model_validate({**payload, "status": "proposed", "created_at": "1970-01-01T00:00:00+00:00"})
    db = SessionLocal()
    try:
        brief = normalize_task_brief(GOAL_TASK_TYPE, {
            "acceptance_criteria": list(payload.get("acceptance") or []),
            "constraints": constraints,
            "scope": scope,
            "initial_input": {"goal": True, **({"user_timezone": run_ctx.user_timezone} if run_ctx.user_timezone else {})},
        })
        task = TaskRepository(db).create_task(
            thread_id=run_ctx.thread_id,
            source_turn_record_id=run_ctx.turn_record_id or None,
            goal=goal,
            title=title or None,
            task_type=GOAL_TASK_TYPE,
            task_brief=brief,
            budgets=budgets,
            enqueue=False,
        )
        plan = GoalService(db).attach_plan(task, payload)
        db.commit()
        return {
            "task_id": task.id,
            "status": "proposed",
            "title": task.title,
            "summary": "长期目标计划已生成，等待用户确认后开始执行；确认前不会启动任何执行。",
            "plan": summarize(plan),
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
                "task_type": task.task_type,
                "status": task.status,
                "created_at": task.created_at.isoformat(),
                "completed_at": task.completed_at.isoformat() if task.completed_at else None,
                "usage": task.usage or {},
                "budgets": task.budgets or {},
                "artifact_count": len(detail["artifacts"]),
            }
            from aiive.task_runtime.capability_gap import gap_evidence
            source_gap = ((task.task_brief or {}).get("initial_input") or {}).get("capability_gap")
            if task.task_type in SELFDEV_TASK_TYPES and isinstance(source_gap, dict):
                result["repair_source_task_id"] = source_gap.get("source_task_id")
            gap = gap_evidence(db, task)
            if gap:
                result["capability_gap"] = {key: gap[key] for key in ("source_task_id", "missing", "unmatched_query")}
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
        from aiive.tool_discovery.service import get_discovery_service
        from aiive.db.models import Event
        from aiive.experience.families import family_for
        from aiive.experience.insights import source_payload
        from aiive.experience.retrieval import ExperienceInsightRetriever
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
                hints = (ExperienceInsightRetriever(db).tool_hints(family, query, registry)
                         if run_ctx.turn_record_id else [])
                result = get_discovery_service().search(registry, query, experience_hints=hints)
                if result.get("experience_uses"):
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
    deterministic_schema = ActionProposal.model_json_schema()
    deterministic_schema["properties"] = {key: value for key, value in deterministic_schema["properties"].items()
                                          if key in {"capability_id", "arguments", "preconditions", "effects", "summary"}}
    deterministic_schema["required"] = ["capability_id"]
    registry.register(_registration(
        "list_skills",
        "列出可用于持久任务的 Skill、相关能力和联网要求。",
        {},
        ListSkillsTool,
    ))
    registry.register(_registration(
        "search_worker_capabilities",
        "空参数列出已登记电脑的名称、节点 ID、在线状态和工具命名空间。按关键词搜索能力或按 capability_id 查看完整参数。"
        + "包含内置工具、在线桌面与已启用的 MCP。结果可用于 delegate_task，实际执行受任务范围约束。",
        {
            "query": {"type": "str", "description": "工具关键词、用途或命名空间名称"},
            "capability_id": {"type": "str", "description": "精确能力 ID，返回完整定义"},
            "target_node_id": {"type": "str", "description": "可选，与 delegate_task 的桌面节点一致"},
        },
        SearchWorkerCapabilitiesTool,
    ))
    registry.register(_registration(
        "delegate_task",
        "创建可跨会话、审批和重启持续执行的任务。复杂、全文文档或跨轮工作委托为任务；普通聊天附件问题可直接使用 read_attachment。",
        {
            "goal": {"type": "str", "required": True, "minLength": 1},
            "task_type": {"type": "str", "default": "general",
                          "description": "在用户电脑目录开发、查找或交付文件用 desktop_project，并传 allowed_roots。服务器编程用 coding，自修改用 self_improvement。"},
            "capability_gap_task_id": {"type": "str", "description": "自进化修复时传 get_task_status 返回的 capability_gap.source_task_id。自动关联原目标、验收条件和缺失证据；重复提交复用同一个修复任务。"},
            "skill_id": {
                "type": "str",
                "description": "可选 Skill ID；先用 list_skills 查询。",
            },
            "attachment_ids": {"type": "list", "description": "聊天附件任务的明确授权 ID 列表，仅用于 document_processing；目标文本不授予附件权限。"},
            "title": {"type": "str", "description": "简短任务标题，完整目标和约束请写入 goal 和 constraints。"},
            "acceptance_criteria": {"type": "list"},
            "constraints": {"type": "list"},
            "allowed_roots": {
                "type": "list",
                "description": "本机或桌面文件、Shell 工作目录、文件等待和知识摄取需要用户授权的最小绝对路径根。聊天附件用 attachment_ids。",
            },
            "allowed_capabilities": {
                "type": "list",
                "description": "非空时为任务的能力授权白名单；留空时由 Worker 在统一工具目录按需发现，仍受任务范围和审批约束。",
            },
            "required_capabilities": {
                "type": "list", "items": {"type": "string"},
                "description": "可选，只列没有替代方案的必需工具 ID。缺失时立即返回部分报告，无需调用 Worker 模型。",
            },
            "allowed_hosts": {"type": "list", "description": "可选联网域名白名单"},
            "allow_network": {"type": "bool", "default": False},
            "publish_pr": {"type": "bool", "default": False, "description": "自开发任务提交草稿 PR 并验收 CI。需要 allow_network=true。"},
            "allow_secrets": {"type": "bool", "default": False},
            "isolation_mode": {
                "type": "str", "enum": ["shared", "git_worktree"], "default": "shared",
                "description": "代码任务可显式要求独立 Git worktree",
            },
            "env": {"type": "dict", "description": "当前代码任务的 Bash 环境变量覆盖，null 表示移除"},
            "deterministic_action": {
                "schema": deterministic_schema,
                "type": "dict",
                "description": "可选；目标已完全确定时直接给出 capability_id/arguments/preconditions/effects，仍经过 Broker 与审批",
            },
            "target_node_id": {"type": "str", "description": "目标电脑的节点 ID。省略时使用线程绑定或唯一在线设备。"},
            "budgets": {"type": "dict", "schema": TaskBudget.model_json_schema()},
            "goal_plan": {
                "schema": GoalPlan.model_json_schema(),
                "type": "dict",
                "description": (
                    "长期目标计划（自然语言里的跨周/跨月目标用这个）："
                    "{summary, deadline, acceptance, timezone, steps:[{id, title, "
                    "kind(autonomous|interactive|approval_required), depends_on, acceptance, "
                    "schedule{kind:once|weekly, at|weekday+time, until}}]}。"
                    "提供后按提案处理，必须先经用户确认才会执行。"
                ),
            },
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
        "history_search", "forget", "forget_status",
    ):
        tool = builtin.get(name)
        if tool is not None:
            registry.register(tool)
    return registry
