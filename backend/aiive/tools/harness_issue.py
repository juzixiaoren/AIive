"""Optional diagnostics recorded by the normal Turn/Action audit trail."""
from typing import Any, override

from aiive.context.run_context import RunContext
from aiive.tool_discovery.builtins import builtin_discovery
from aiive.tools.base import BaseTool
from aiive.tools.registry import CapabilitySafetySchema, ToolDefinition, ToolRegistry


class ReportHarnessIssueTool(BaseTool):
    @override
    def _run(
        self, description: str, evidence_refs: list[str] | None = None, ctx: RunContext | None = None,
    ) -> dict[str, Any]:
        if not ctx or not (ctx.task_id or ctx.turn_record_id):
            raise ValueError("missing_issue_source")
        if not description.strip():
            raise ValueError("empty_issue_description")
        # Capture consumes the committed call only. Never copy its text into an unscoped log.
        return {"status": "reported", "verified": False}


def register_harness_issue(registry: ToolRegistry) -> None:
    registry.register(ReportHarnessIssueTool(ToolDefinition(
        safety=CapabilitySafetySchema("report_harness_issue", "local_builtin", "trusted", "low"),
        description="可选。报告 AIive 的工具、上下文或运行机制问题，成功任务也可报告。作为待核实线索，不触发修复。避免敏感信息。",
        parameters={
            "description": {"type": "str", "required": True, "minLength": 1, "maxLength": 2000},
            "evidence_refs": {"type": "list", "maxItems": 10, "items": {"type": "string", "maxLength": 128},
                              "description": "可选，相关回执 ID，仅作定位提示。"},
        },
        discovery=builtin_discovery("report_harness_issue"),
    )))
