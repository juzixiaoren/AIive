"""Main Agent 唯一可见的 Persistent Task 元工具。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import Annotated, Any, Literal, TypedDict, override

from fastapi.encoders import jsonable_encoder
from pydantic import Field

from aiive.context.run_context import MAX_WEB_SEARCH_CALLS_PER_TURN, RunContext
from aiive.control.scope import TaskScope
from aiive.db.base import SessionLocal
from aiive.task_runtime.read_repository import TaskReadRepository
from aiive.task_runtime.report_pages import REPORT_PAGE_CHARS, report_overview, report_page
from aiive.task_runtime.repository import TaskRepository
from aiive.tools.page_limits import ARTIFACT_PAGE_BYTES
from aiive.tools.base import BaseTool
from aiive.tools.quick_web_search import QUICK_WEB_SEARCH_TIMEOUT_SECONDS, QuickWebSearchTool
from aiive.tools.registry import CapabilitySafetySchema, ToolDefinition, ToolRegistry


TASK_STATUS_INLINE_CHARS = 4000
TASK_DETAILS_PAGE_CHARS = 1800


def _require_context(ctx: RunContext | None) -> RunContext:
    if ctx is None or not ctx.thread_id:
        raise ValueError("task_meta_tool_requires_run_context")
    return ctx


class ToolAllowlist(TypedDict):
    only: Annotated[list[Annotated[str, Field(pattern=r"^\S+$")]], Field(min_length=1, max_length=128)]


class ToolReceiptCriterion(TypedDict):
    tool_result: Annotated[str, Field(min_length=1, max_length=255, pattern=r"^\S+$")]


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
        acceptance_criteria: list[str | ToolReceiptCriterion] | None = None,
        constraints: list[str] | None = None,
        allowed_capabilities: list[str] | None = None,
        only_tools: list[str] | None = None,
        required_capabilities: list[str] | None = None,
        allow_secrets: bool | None = None,
        env: dict[str, str | None] | None = None,
        target_node_id: str = "",
        attachment_ids: list[str] | None = None,
        full_read_attachment_ids: list[str] | None = None,
        skill_ids: list[str] | None = None,
        handoff_context: dict[str, Any] | None = None,
        verification_contract: dict[str, Any] | None = None,
        ctx: RunContext | None = None,
        *, standalone: bool = False, selfdev: bool = False, publish_pr: bool = False, promote: bool = False, rollback: bool = False,
        capability_gap_task_id: str = "", read_only: bool = False,
        tool_access: Literal["default", "none"] | ToolAllowlist = "default",
    ) -> dict[str, Any]:
        run_ctx = _require_context(ctx)
        acceptance: list[str] = []
        contract = dict(verification_contract or {})
        criteria = list(contract.get("criteria", []))
        for index, item in enumerate(acceptance_criteria or [], start=1):
            if isinstance(item, str):
                acceptance.append(item)
                continue
            tool = item["tool_result"]
            description = f"取得 {tool} 的成功调用回执"
            acceptance.append(description)
            criteria.append({"id": f"receipt_{index}", "acceptance_index": index, "description": description,
                             "verification": "tool_result", "capability_id": tool, "auto_bind_receipt": True})
        if tool_access == "none":
            only_tools = []
        elif isinstance(tool_access, dict):
            only_tools = tool_access["only"]
        references = list(attachment_ids or [])
        references.extend(aid for aid in full_read_attachment_ids or [] if aid not in references)
        raw_brief: dict[str, Any] = {
            "acceptance_criteria": acceptance,
            "constraints": constraints or [],
            "required_capabilities": required_capabilities or [],
            "skill_ids": list(dict.fromkeys([*([skill_id] if skill_id else []), *(skill_ids or [])])),
            "handoff_context": handoff_context or {},
            "verification_contract": {**contract, "criteria": criteria},
            "scope": {
                **({"allowed_capabilities": allowed_capabilities} if allowed_capabilities is not None else {}),
                **({"capability_policy": "explicit", "allowed_capabilities": only_tools}
                   if only_tools is not None else {}),
                "allow_secrets": False if only_tools is not None else allow_secrets,
                "env": env or {},
                "read_only": read_only,
            },
            "initial_input": {
                **({"standalone": True} if standalone else {}),
                **({"selfdev": True} if selfdev or capability_gap_task_id else {}),
                **({"publish_pr_requested": True} if publish_pr else {}),
                **({"promote_requested": True} if promote else {}),
                **({"rollback_requested": True} if rollback else {}),
                "attachment_ids": references,
                "full_read_attachment_ids": full_read_attachment_ids or [],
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
                            "already_delegated": True, "execution_scope": TaskScope.from_brief(existing.task_brief).receipt()}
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
                "execution_scope": TaskScope.from_brief(task.task_brief).receipt(),
                "skill_ids": raw_brief["skill_ids"],
                "summary": "任务已进入持久执行队列；结束后对话会跟进，状态、审批和产物也可在任务中心查看。",
            }
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()



class ReadToolResultTool(BaseTool):
    """续读前台工具输出。Worker 的 TaskArtifact 由 get_task_status 单独处理。"""

    @override
    def _run(self, artifact_ref: str, offset: int = 0, ctx: RunContext | None = None) -> dict[str, Any]:
        from sqlalchemy import func

        from aiive.db.models import Artifact
        from aiive.forget.concurrency import acquire_forget_shared_lock
        from aiive.forget.durable_sources import persist_sources, references_visible

        run = _require_context(ctx)
        with SessionLocal() as db:
            acquire_forget_shared_lock(db)
            row = db.query(
                Artifact.turn_record_id, func.substr(Artifact.content, offset + 1, TASK_DETAILS_PAGE_CHARS + 1),
            ).filter_by(thread_id=run.thread_id, ref=artifact_ref, kind="tool_result").first()
            source_turn, text = row if row is not None else (None, "")
            if not source_turn or not references_visible(db, {"turn_record": [source_turn]}):
                return {"ok": False, "error": "tool_result_unavailable",
                        "instruction": "使用本会话前台工具返回的 artifact_ref。Worker 产物请用 get_task_status 和 artifact_id。"}
            if run.turn_record_id and source_turn != run.turn_record_id:
                persist_sources(db, "experience_turn_context", run.turn_record_id, {"source_turn_record_id": source_turn})
                db.commit()
            return {"artifact_ref": artifact_ref, "offset": offset, "content": text[:TASK_DETAILS_PAGE_CHARS],
                    "next_offset": offset + TASK_DETAILS_PAGE_CHARS if len(text) > TASK_DETAILS_PAGE_CHARS else None}


class FindTasksTool(BaseTool):
    @override
    def _run(self, query: str = "", ctx: RunContext | None = None) -> dict[str, Any]:
        from aiive.forget.concurrency import acquire_forget_shared_lock
        from aiive.task_runtime.read_repository import TaskReadRepository, inherit_sources

        run = _require_context(ctx)
        with SessionLocal() as db:
            acquire_forget_shared_lock(db)
            rows = TaskReadRepository(db).tasks(run.thread_id, limit=11, query_text=query.strip())
            if run.turn_record_id:
                inherit_sources(db, "experience_turn_context", run.turn_record_id,
                                [("agent_task", task.id) for task in rows[:10]])
            result = {"tasks": [{"task_id": task.id, "title": task.title[:120], "status": task.status}
                                for task in rows[:10]], "more_matches": len(rows) > 10}
            db.commit()
            return result


class GetTaskStatusTool(BaseTool):
    @override
    def _run(
        self,
        task_id: str,
        details_cursor: str = "",
        report_cursor: str = "",
        evidence_id: str = "",
        evidence_offset: int = 0,
        artifact_id: str = "",
        artifact_offset: int = 0,
        artifact_max_bytes: int = ARTIFACT_PAGE_BYTES,
        ctx: RunContext | None = None,
    ) -> dict[str, Any]:
        run_ctx = _require_context(ctx)
        db = SessionLocal()
        try:
            from aiive.forget.concurrency import acquire_forget_shared_lock
            acquire_forget_shared_lock(db)
            reader = TaskReadRepository(db)
            task = reader.get_task(task_id)
            if task is None or task.thread_id != run_ctx.thread_id:
                raise ValueError("task_not_found")
            report = task.report or {}
            if report_cursor:
                return {"task_id": task.id, "report_page": report_page(
                    task.id, report.get("summary") or "", limit=REPORT_PAGE_CHARS, cursor=report_cursor,
                )}
            if evidence_id:
                from aiive.task_runtime.evidence import EvidenceStore
                from aiive.tools.task_file_tools import read_text_task_file

                evidence = reader.get_evidence(task.id, evidence_id)
                return {"task_id": task.id, "evidence": read_text_task_file(
                    evidence, EvidenceStore.read, db, evidence_offset, TASK_DETAILS_PAGE_CHARS,
                )}
            if artifact_id:
                from aiive.task_runtime.evidence import ArtifactStore
                from aiive.tools.task_file_tools import read_text_task_file

                artifact = reader.get_artifact(task.id, artifact_id)
                return {"task_id": task.id, "artifact": read_text_task_file(
                    artifact, ArtifactStore.read, db, artifact_offset, artifact_max_bytes,
                )}
            from aiive.task_runtime.subagents import list_subagents

            artifacts = [
                {"id": item.id, "name": item.name, "artifact_type": item.artifact_type,
                 "mime_type": item.mime_type, "content_size": item.content_size}
                for item in reader.delivery_artifacts(task)
            ]
            result: dict[str, Any] = {
                "task_id": task.id,
                "title": task.title,
                "status": task.status,
                "created_at": task.created_at.isoformat(),
                "completed_at": task.completed_at.isoformat() if task.completed_at else None,
                "usage": task.usage or {},
                "execution_scope": TaskScope.from_brief(task.task_brief).receipt(),
                "artifact_count": len(artifacts),
                "artifacts": artifacts[:5],
            }
            from aiive.task_runtime.capability_gap import gap_evidence
            source_gap = ((task.task_brief or {}).get("initial_input") or {}).get("capability_gap")
            if isinstance(source_gap, dict):
                result["repair_source_task_id"] = source_gap.get("source_task_id")
            gap = gap_evidence(db, task)
            if gap:
                result["capability_gap"] = {key: gap[key] for key in ("source_task_id", "missing", "unmatched_query")}
            state = task.task_state or {}
            if task.status == "queued" and state.get("development_wait"):
                result["waiting_for"] = state["development_wait"]
            if checkout := state.get("development_workspace"):
                result["development"] = {k: checkout[k] for k in ("base", "branch", "commit", "integrated") if k in checkout}
            publication = state.get("github_publication")
            if publication:
                result["github_pr"] = {key: publication.get(key) for key in ("repository", "number", "head", "current_head", "state", "ci")}
            repair = reader.active_repair(task.id)
            if repair is not None:
                from aiive.selfdev.repair_guard import RepairJournal, default_state_dir

                journal = RepairJournal(default_state_dir() / "runs").read(repair.id)
                result["selfdev_progress"] = {
                    "action_id": repair.id, "action_status": repair.status,
                    **{key: journal[key] for key in ("phase", "status", "updated_at") if key in journal},
                }
            if "stop_reason" in report:
                result["stop_reason"] = report["stop_reason"]
            approvals = jsonable_encoder([
                {key: getattr(item, key) for key in ("id", "action_id", "tool_name", "status", "risk_snapshot",
                                                      "preconditions", "effects", "expires_at", "created_at")}
                for item in reader.pending_approvals(task.id)
            ], sqlalchemy_safe=False)
            details: dict[str, Any] = {"report": task.report, "pending_approvals": approvals}
            children = list_subagents(reader, task)
            if children:
                details["subagents"] = [
                    {key: item[key] for key in ("task_id", "title", "status")} for item in children
                ]
            if len(artifacts) > 5:
                details["remaining_artifacts"] = artifacts[5:]
            if task.status == "blocked_user":

                signals = reader.signals(task.id, [
                    "task_blocked_user", "task_watching", "task_execution_paused", "user_input_received",
                ], limit=1)
                if signals and signals[0].event_type != "user_input_received":
                    result["waiting_for"] = {"event": signals[0].event_type, **signals[0].payload}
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
            # A versioned entry cursor lets callers skip the whole raw envelope.
            # Do not send a second copy of the summary or a page full of opaque IDs.
            if not details_cursor:
                result["report"] = {
                    **report_overview(task),
                    "evidence_count": len(report.get("evidence_refs") or []),
                    "deliverable_count": len(report.get("artifact_refs") or []),
                } if report else None
                result["pending_approval_count"] = len(approvals)
                result["details_page"] = {"offset": 0, "content": "", "total_chars": len(serialized),
                                          "next_cursor": f"{version}:0"}
                return result
            cursor_version, _, cursor_offset = details_cursor.partition(":")
            if cursor_version != version:
                raise ValueError("task_details_changed")
            offset = int(cursor_offset)
            if not 0 <= offset < len(serialized):
                raise ValueError("invalid_task_details_cursor")
            end = min(offset + TASK_DETAILS_PAGE_CHARS, len(serialized))
            return {
                "task_id": task.id, "status": task.status, "usage": result["usage"],
                **({"stop_reason": result["stop_reason"]} if "stop_reason" in result else {}),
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
            task = repo.send_input(task_id, content, user_event_id=run_ctx.source_event_ids[0] if run_ctx.source_event_ids else "")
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
                # Full contracts remain available by ID. Keep the search page focused on selection.
                fields = ("capability_id", "description", "namespace_id", "executor_node_id", "risk_level",
                          "requires_confirmation", "writes_external_world", "uses_network", "can_delete", "can_access_secret")
                result["tools"] = [{key: item[key] for key in fields if item.get(key)} for item in result["tools"]]
                return result
            from aiive.desktop.connection_manager import desktop_connection_manager
            from aiive.desktop.node_service import desktop_node_service

            devices = [{"node_id": node.id, "name": node.name, "platform": node.platform,
                        "online": node.status == "online" and desktop_connection_manager.is_connected(node.id)}
                       for node in desktop_node_service.list_nodes(db)]
            return {"desktop_devices": devices, "namespaces": [
                group.summary(key) for key, group in sorted(registry.discovery_index().groups.items())
            ]}



def build_main_agent_registry(*, require_handoff_choices: bool = False) -> ToolRegistry:
    """Chat turns choose the handoff explicitly. Existing direct callers keep recent context by default."""
    registry = ToolRegistry()
    registry.register(_registration(
        "list_skills",
        "列出可用于持久任务的 Skill、相关能力和联网要求。",
        {},
        ListSkillsTool,
    ))
    registry.register(_registration(
        "search_worker_capabilities",
        "空参数列出已登记电脑的名称、节点 ID、在线状态和工具命名空间。按关键词搜索能力，按 capability_id 查看定义或加载指定转换。"
        + "包含内置工具、在线桌面与已启用的 MCP。本轮可绑定已验证的 JSON 转换。需要设备授权的能力可用于持久任务；本机文件与网络访问由服务器环境决定。",
        {
            "query": {"type": "str", "description": "工具关键词、用途或命名空间名称"},
            "capability_id": {"type": "str", "description": "精确能力 ID，转换加载后按 bound_tools 中的名称调用"},
            "target_node_id": {"type": "str", "description": "可选，与 delegate_task 的桌面节点一致"},
        },
        SearchWorkerCapabilitiesTool,
    ))
    access = {
        "tool_access": {
            "required": True,
            "description": '通常填 "default"，包括指定操作方式、材料、只读或不联网。只有用户明确排除其他工具时填 {"only": ["工具ID"]}。明确禁用全部业务工具填 "none"。限制工具时禁子委派，任务控制仍可用。',
        },
    } if require_handoff_choices else {
        "only_tools": {
            "type": "list", "items": {"type": "string", "minLength": 1}, "maxItems": 128,
            "description": "仅允许这些业务工具，空列表禁止全部业务工具。",
        },
    }
    # delegate_task 对主 Agent 可见的参数只有用户意图和显式工具限制。目录、网络、凭据、环境、
    # 交接上下文、验证契约和 Skill 由 Runtime / Worker 侧处理，保留在 DelegateTaskTool
    # 的内部接口中；title 由 Runtime 生成。
    registry.register(_registration(
        "delegate_task",
        "委派给后台 Worker 持续执行并交付。Worker 可自行调查目录、工具和 Skill。交接材料时传引用，由 Worker 读取。",
        {
            "goal": {"type": "str", "required": True, "minLength": 1, "maxLength": 20000, "pattern": r"\S",
                     "description": "用户要的结果和关键决定。不要复制附件正文或工具输出。"},
            "standalone": {
                "type": "bool", "required": require_handoff_choices,
                "description": "只看当前用户原话及本条附件就能完成时填 true。需要之前的材料、约束、选择或执行结果，或不确定时填 false，带上近期对话。",
            },
            **access,
            "attachment_ids": {
                "type": "list", "items": {"type": "string", "minLength": 1}, "maxItems": 5,
                "description": "本次要处理的聊天附件 ID，含沿用的旧附件。从附件引用取值，不填文件名。",
            },
            "constraints": {
                "type": "list",
                "maxItems": 64, "description": "用户明确说过的约束；用户没有说过的不写。",
            },
            "acceptance_criteria": {
                "type": "list",
                "maxItems": 64, "description": "仅写用户明确提出的验收标准。一般用文字。仅当用户要求取得指定工具的成功回执时用 tool_result 填精确工具 ID。内容、质量或执行效果仍须单独写成文字。",
            },
            "full_read_attachment_ids": {
                "type": "list", "items": {"type": "string"}, "maxItems": 5,
                "description": "仅在用户明确要求全文审阅时传入相应附件 ID。系统核对读取覆盖范围。",
            },
            "read_only": {"type": "bool", "description": "用户明确只要求阅读或审查时设为 true。"},
            "selfdev": {"type": "bool", "default": False,
                        "description": "审查或修改 AIive 自身源码时设为 true，首轮加载开发与部署差异。不会授予发布或部署权限。"},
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
        "read_tool_result", "分页读取本会话中大型前台工具结果的原文，首次只传 artifact_ref，后续按 next_offset 续读。",
        {
            "artifact_ref": {"type": "str", "required": True, "pattern": "^artifact://[0-9a-f]{12}$"},
            "offset": {"type": "int", "minimum": 0, "description": "原文字符偏移"},
        },
        ReadToolResultTool,
    ))
    registry.register(_registration(
        "find_tasks", "查找本会话已委派任务的 ID、标题与状态，按最近更新排序。空参数查最近任务，匹配超过十项时用更具体的关键词。",
        {"query": {"type": "str", "description": "任务标题或目标中的连续文字"}}, FindTasksTool,
    ))
    registry.register(_registration(
        "get_task_status",
        "查询当前对话任务的原始目标、验收标准、状态、用量、报告、子任务和待审批项。详情较长时返回 details_page，"
        + "报告正文按 report.next_cursor 传 report_cursor 续读，后续用 report_page.next_cursor。"
        + "只在需要原始引用清单、长目标等时，将 details_page.next_cursor 传入 details_cursor 按页读 JSON。"
        + "如返回 task_details_changed，去掉游标重新查询。"
        + "传报告中的 evidence_id 可读取原始证据文本，按 evidence.next_offset 续读。"
        + "artifacts 列出优先交付的产物 ID，剩余项在详情 remaining_artifacts 中。传 artifact_id 可分页读取文本产物，"
        + "按 artifact.next_offset 续读，非文本产物返回工作中心下载提示。",
        {
            "task_id": {"type": "str", "required": True, "minLength": 1},
            "report_cursor": {"type": "str", "pattern": "^[0-9a-f]{64}:[0-9]{1,10}$"},
            "details_cursor": {
                "type": "str", "minLength": 18, "maxLength": 27,
                "pattern": "^[0-9a-f]{16}:[0-9]{1,10}$",
                "description": "上一页 details_page.next_cursor 的原值；首次查询省略。",
            },
            "evidence_id": {"type": "str", "minLength": 1, "maxLength": 64},
            "evidence_offset": {"type": "int", "minimum": 0},
            "artifact_id": {"type": "str", "minLength": 1, "maxLength": 64},
            "artifact_offset": {"type": "int", "minimum": 0},
            "artifact_max_bytes": {"type": "int", "minimum": 16, "maximum": ARTIFACT_PAGE_BYTES},
        },
        GetTaskStatusTool,
    ))
    registry.register(_registration(
        "cancel_task", "取消当前对话所属的持久任务；不会重复执行已经在途的未知外部副作用。",
        {"task_id": {"type": "str", "required": True, "minLength": 1}},
        CancelTaskTool,
    ))
    registry.register(_registration(
        "send_task_input", "向进行中的任务转交用户补充或回答。正在执行的 Worker 在下一轮收到，等待回答的 Worker 自动恢复。",
        {
            "task_id": {"type": "str", "required": True, "minLength": 1},
            "content": {"type": "str", "required": True, "minLength": 1},
        },
        SendTaskInputTool,
    ))
    from aiive.tools.harness_issue import register_harness_issue
    from aiive.tools.attachment_tools import register_attachment_tools
    from aiive.tools.operation_executor import GetToolOperationStatusTool
    from aiive.tools.registry import get_tool_registry

    register_harness_issue(registry)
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
        "get_runtime_identity", "fetch_web_page", "http_request", "manage_http_credential",
        "schedule_reminder", "list_reminders", "cancel_reminder",
        "confirm_reminder", "snooze_reminder", "memory_search", "memory_timeline", "remember_or_update",
        "history_search", "read_experience_episode", "forget", "forget_status",
    ):
        tool = builtin.get(name)
        if tool is not None:
            registry.register(tool)
    return registry
