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
    def _run(self, goal: str = "", npm_package: str = ""):
        from dataclasses import asdict

        from aiive.mcp.discovery import discover

        candidates, sources = discover(goal, npm_package=npm_package)
        return {"catalog": "dynamic_mcp", "sources": sources,
                "has_match": bool(candidates),
                "candidates": [asdict(candidate) for candidate in candidates]}


class InstallMcpSandboxTool(DatabaseTool):
    @override
    def _run(self,
        db: Session,
        candidate_name: str,
        version: str,
        launch_args: list[str] | None = None,
        env_keys: list[str] | None = None,
        candidate_descriptor_hash: str = "",
        registry_version: str = "",
    ):
        from aiive.mcp.installer import InstallIdentityError, install_sandbox, resolve_install_candidate

        try:
            c = resolve_install_candidate(candidate_name, version, candidate_descriptor_hash, registry_version)
        except InstallIdentityError as exc:
            return exc.result()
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
                "homepage": c.homepage, "candidate_descriptor_hash": c.descriptor_hash,
                "registry_version": c.registry_version,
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
