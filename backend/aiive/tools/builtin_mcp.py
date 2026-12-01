"""Domain tool handlers (implementation) split from builtin_tools."""

from typing import Any, override

from aiive.tools.base import BaseTool, DatabaseTool

from sqlalchemy.orm import Session



def persist_capability_plan(db: Session, goal: str, *, include_registry: bool = False) -> dict[str, Any]:
    """Evaluate the existing MCP catalog and stage the plan in the caller transaction."""
    from aiive.core.llm_client import default_llm_client
    from aiive.db.models import CapabilityPlan
    from aiive.mcp.capability_planner import CapabilityPlanner

    llm = default_llm_client()
    planner = CapabilityPlanner(llm, include_registry=include_registry)

    plan = planner.plan_from_goal(goal)
    evaluations = plan.candidates

    db_plan = CapabilityPlan(
        goal=plan.goal,
        goal_summary=plan.goal_summary,
        missing_capability_type=plan.missing_capability_type,
        candidates=[{
            "name": e.candidate_name, "source": e.source, "version": e.version,
            "risk_verdict": e.risk_score.verdict,
            "risk_overall": e.risk_score.overall,
            "recommendation": e.recommendation,
        } for e in evaluations],
        risk_scores=[{
            "candidate": e.candidate_name, "verdict": e.risk_score.verdict,
            "overall": e.risk_score.overall,
            "source_trust": e.risk_score.source_trust,
            "permission_risk": e.risk_score.permission_risk,
        } for e in evaluations],
        selected_candidate=plan.selected,
        status=plan.status,
    )
    db.add(db_plan)
    db.flush()

    return {
        "ok": True,
        "plan_id": db_plan.id,
        "goal_summary": plan.goal_summary,
        "missing_type": plan.missing_capability_type,
        "candidates_found": len(evaluations),
        "selected": plan.selected,
        "risk_summary": plan.risk_summary,
        "status": plan.status,
    }


class PlanCapabilityTool(DatabaseTool):
    @override
    def _run(self, db: Session, goal: str):
        return persist_capability_plan(db, goal, include_registry=True)


class SearchMcpTool(BaseTool):
    @override
    def _run(self, goal: str = ""):
        """根据目标搜索匹配的 MCP 候选服务器。

        参数:
            goal: 用户目标描述文本

        返回:
            MCP 候选服务器信息列表，每项包含 name、source、version、description 等
        """
        from aiive.mcp.discovery import search_mcp_candidates
        from aiive.mcp.official_registry import search
        remote, error = search(goal)
        candidates = remote + search_mcp_candidates(goal)
        return {"catalog": "official_registry_and_builtin", "registry_error": error, "has_match": bool(candidates), "candidates": [
            {"name": c.name, "source": c.source, "version": c.version, "description": c.description,
             "descriptor_hash": c.descriptor_hash, "transport": c.transport, "package_ref": c.package_ref, "installable": c.installable,
             "launch_args": c.launch_args, "risk_notes": c.risk_notes, "declared_tools": c.declared_tools, "required_env": c.required_env}
            for c in candidates
        ]}


class InstallMcpSandboxTool(DatabaseTool):
    @override
    def _run(self,
        db: Session,
        candidate_name: str,
        version: str,
        launch_args: list[str] | None = None,
        env_keys: list[str] | None = None,
    ):
        """将 MCP 候选服务器安装到沙箱环境。

        流程:
        1. 搜索匹配的候选
        2. 调用 install_sandbox 安装到数据库

        参数:
            candidate_name: 候选服务器名称

        返回:
            安装结果字典
        """
        from aiive.mcp.discovery import get_candidate_by_name
        from aiive.mcp.installer import install_sandbox
        if candidate_name.startswith("registry:"):
            from aiive.mcp.official_registry import resolve_checked
            c, error = resolve_checked(candidate_name)
            if error:
                return {"ok": False, "error_type": "mcp_registry_lookup_failed", "error": error}
        else:
            c = get_candidate_by_name(candidate_name)
        if c is None or c.version != version:
            return {"ok": False, "error_type": "mcp_catalog_candidate_changed",
                    "error": "Search the catalog again and use its exact name and version."}
        if not c.installable:
            return {"ok": False, "error": c.risk_notes or "candidate_not_installable"}
        requested_env = set(env_keys or ())
        undeclared_env = requested_env - set(c.required_env)
        if undeclared_env:
            return {
                "ok": False,
                "error": f"MCP env keys not declared by catalog: {sorted(undeclared_env)}",
            }
        result = install_sandbox(
            db, c.name, c.package_ref, c.version, c.transport, c.declared_tools,
            {
                "name": c.name, "source": c.source, "description": c.description,
                "risk_notes": c.risk_notes, "trust_level": c.definition_trust_level,
                "homepage": c.homepage, "registry_descriptor_hash": c.descriptor_hash,
            },
            launch_args=c.launch_args if launch_args is None else launch_args,
            env_keys=sorted(requested_env),
        )
        if result.get("ok"):
            result.update(usable=False, next_step="manage_mcp_capability: verify then enable",
                          version=c.version, source=c.source)
        return result


class ManageMcpCapabilityTool(DatabaseTool):
    @override
    def _run(self, db: Session, capability_id: str, action: str):
        from aiive.capability.lifecycle import CapabilityLifecycleService

        service = CapabilityLifecycleService(db)
        handlers = {"verify": service.verify, "enable": service.enable, "disable": service.disable}
        if not capability_id.startswith("mcp:") or action not in handlers:
            return {"ok": False, "error": "invalid_mcp_lifecycle_request"}
        return handlers[action](capability_id)
