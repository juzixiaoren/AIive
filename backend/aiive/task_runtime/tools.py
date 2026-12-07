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
    """创建持久任务。

    模型可见参数只有用户意图类（见 build_main_agent_registry 中 delegate_task 的 parameters）；
    其余参数属于 Runtime 内部接口，保留给服务端调用方，不由主 Agent 填写。
    """

    @override
    def _run(
        self,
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
            from aiive.db.models import Event, TurnRecord
            from aiive.task_runtime.capability_gap import prepare_gap_repair, link_gap_sources
            from aiive.task_runtime.workspace import selected_workspace_brief

            if allowed_roots is None and not workspace_requests and not target_node_id:
                turn = db.get(TurnRecord, run_ctx.turn_record_id) if run_ctx.turn_record_id else None
                origin = db.get(Event, turn.request_event_id) if (
                    turn and turn.source == "user" and turn.thread_id == run_ctx.thread_id and turn.request_event_id
                ) else None
                selected = (origin.payload or {}).get("workspace_path") if origin else None
                if isinstance(selected, str):
                    request = selected_workspace_brief(selected, read_only=read_only)
                    raw_brief["workspace_requests"] = [request]
                    raw_brief["scope"]["allowed_roots"] = [request["root"]]
                    raw_brief["scope"]["approve_outside_workspace"] = True
                elif not capability_gap_task_id:
                    raw_brief["scope"]["unrestricted_local"] = True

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
                "artifact_count": len(detail["artifacts"]),
            }
            from aiive.task_runtime.capability_gap import gap_evidence
            source_gap = ((task.task_brief or {}).get("initial_input") or {}).get("capability_gap")
            if isinstance(source_gap, dict):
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
            if "stop_reason" in report:
                result["stop_reason"] = report["stop_reason"]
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
            "hint": "Skill 由 Worker 在后台任务中自行搜索和加载，无需在委派时指定。实际执行受任务授权、服务端策略和审批约束。",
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
    # delegate_task 对主 Agent 可见的参数只有用户意图类。目录、能力、网络、凭据、环境、
    # 交接上下文、验证契约、Skill 和附件由 Runtime / Worker 侧处理，保留在 DelegateTaskTool
    # 的内部接口中；title 由 Runtime 生成。
    registry.register(_registration(
        "delegate_task",
        "把用户目标委派给后台 Worker 持续执行并交付。系统自动带入来源会话中的用户原话和可见材料，"
        + "Worker 自行调查目录、工具和 Skill，并自行决定如何验证。",
        {
            "goal": {"type": "str", "required": True, "minLength": 1,
                     "description": "用户目标，写清用户想要的结果。"},
            "constraints": {
                "type": "list",
                "description": "用户明确说过的约束；用户没有说过的不写。",
            },
            "acceptance_criteria": {
                "type": "list",
                "description": "用户明确提出的验收标准；用户没有提出时省略，不要替用户编造。",
            },
            "read_only": {"type": "bool", "description": "用户明确只要求阅读或审查时设为 true。"},
            "publish_pr": {"type": "bool", "default": False, "description": "用户明确要求时，提交经验证的草稿 PR 并检查 CI。"},
            "promote": {"type": "bool", "description": "用户明确要求晋升当次通过验证的候选时设为 true。"},
            "rollback": {"type": "bool", "description": "用户明确要求回滚运行版本时设为 true。"},
            # 以下两项暂保留给主 Agent：设备选择与能力缺口修复目前没有模型之外的入口。
            "target_node_id": {"type": "str", "description": "多个可用设备且用户已明确目标设备时，传该设备的节点 ID。"},
            "capability_gap_task_id": {"type": "str", "description": "补齐能力缺口时传 get_task_status 返回的 capability_gap.source_task_id。重复提交复用同一个修复任务。"},
        },
        DelegateTaskTool,
    ))
    registry.register(_registration(
        "get_task_status",
        "查询当前对话任务的原始目标、验收标准、状态、用量、报告和待审批项。详情较长时返回 details_page，"
        + "按顺序读取 JSON 文本 content；长目标和验收标准也可能在分页中。用同一 task_id 和 next_cursor 续读。"
        + "如返回 task_details_changed，去掉游标重新查询。"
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
