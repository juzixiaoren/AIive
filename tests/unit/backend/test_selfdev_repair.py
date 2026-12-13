"""SelfDev source context, targeted validation and record persistence."""

import json
from pathlib import Path


from tests.support import FakeLLMClient
from aiive.selfdev.planner import SelfDevPlanner
from aiive.selfdev.project_reader import (
    ContextFile,
    ProjectContext,
    ProjectReader,
    format_context_for_prompt,
)
from aiive.selfdev.repair_records import persist_repair_run


def test_targeted_tests_have_one_behavior_with_or_without_task(monkeypatch):
    from aiive.context.run_context import RunContext
    from aiive.selfdev.targeted_test_runner import TargetedTestRunner
    from aiive.tools.builtin_selfdev import RunSelfdevTestsTool
    from tests.tool_helpers import invoke_test_tool

    files = ["backend/aiive/foo.py"]
    monkeypatch.setattr(TargetedTestRunner, "run_for_changed_files",
                        lambda self, paths: {"ok": True, "files": paths})
    for ctx in (None, RunContext(thread_id="thread", trace_id="trace", task_id="task")):
        result = invoke_test_tool(RunSelfdevTestsTool, files=files, ctx=ctx)
        assert result["status"] == "tests_passed" and result["targeted_test_report"]["files"] == files



def test_targeted_test_mapping_includes_worker_discovery_selfdev_and_eval():
    from aiive.selfdev.targeted_test_runner import TargetedTestRunner

    selected = TargetedTestRunner()._select_tests([
        "backend\\aiive\\task_runtime\\runtime.py",
        "backend/aiive/tool_discovery/service.py",
        "backend/aiive/selfdev/trusted_core.py",
        "backend/aiive/eval/contracts.py",
    ])
    assert {
        "test_persistent_task_runtime.py", "test_worker_tool_injection.py", "test_tool_discovery.py",
        "test_selfdev_repair.py", "test_selfdev_repair_guard.py", "test_patch_executor.py",
        "test_eval_gate.py", "test_eval_contracts.py",
    } <= {Path(file).name for file in selected}


def _build_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "backend" / "aiive").mkdir(parents=True)
    (root / "tests" / "unit" / "backend").mkdir(parents=True)
    (root / "backend" / "aiive" / "foo.py").write_text(
        "def target_function():\n    return 'ok'\n", encoding="utf-8"
    )
    (root / "tests" / "unit" / "backend" / "test_foo.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    (root / ".env").write_text("SECRET=topsecret\n", encoding="utf-8")
    (root / "data").mkdir()
    (root / "data" / "app.db").write_text("binary", encoding="utf-8")
    return root


class TestProjectReader:
    def test_search_finds_code(self, tmp_path):
        reader = ProjectReader(_build_repo(tmp_path))
        results = reader.search(["target_function"])

        assert any(item["path"] == "backend/aiive/foo.py" for item in results)

    def test_denies_secrets_and_runtime_data(self, tmp_path):
        reader = ProjectReader(_build_repo(tmp_path))

        assert reader.read(".env") is None
        assert reader.read("data/app.db") is None

    def test_denies_path_traversal_and_absolute(self, tmp_path):
        root = _build_repo(tmp_path)
        (tmp_path / "outside.py").write_text("secret", encoding="utf-8")
        reader = ProjectReader(root)

        assert reader.read("../outside.py") is None
        assert reader.read(str(tmp_path / "outside.py")) is None

    def test_collect_context_includes_related_test(self, tmp_path):
        reader = ProjectReader(_build_repo(tmp_path))
        context = reader.collect_context("fix target_function in foo")

        paths = [item.path for item in context.files]
        assert "backend/aiive/foo.py" in paths
        assert "tests/unit/backend/test_foo.py" in paths

    def test_format_context_contains_code_and_matches(self):
        context = ProjectContext(
            files=[ContextFile(
                path="backend/aiive/foo.py",
                content="def foo(): pass",
                truncated=False,
                bytes=13,
                reason="search",
            )],
            matches=[{"path": "backend/aiive/foo.py", "line": 1, "text": "def foo():"}],
            keywords=["foo"],
        )
        text = format_context_for_prompt(context)

        assert "def foo(): pass" in text
        assert "backend/aiive/foo.py:1" in text

    def test_format_context_without_files_is_explicit(self):
        text = format_context_for_prompt(ProjectContext())
        assert "not_allowed_yet" in text


# ── Planner 上下文注入 ────────────────────────────────────────────


class TestPlannerContextInjection:
    def test_context_and_feedback_are_in_prompt(self):
        fake = FakeLLMClient(fixed_content=json.dumps({
            "goal_summary": "fix",
            "operations": [],
            "test_plan": "",
            "requires_schema_change": False,
        }))
        planner = SelfDevPlanner(fake)
        context = ProjectContext(
            files=[ContextFile(
                path="backend/aiive/foo.py",
                content="VALUE = '$5 {x}'\n",
                truncated=False,
                bytes=16,
                reason="search",
            )],
            keywords=["foo"],
        )

        planner.plan(
            "fix foo",
            context=context,
            previous_plan={"operations": [{
                "operation": "modify_file",
                "target_file": "backend/aiive/foo.py",
            }]},
            failure_feedback="AssertionError: boom",
        )

        prompt = fake._call_history[0]["messages"][0]["content"]
        assert "backend/aiive/foo.py" in prompt
        assert "VALUE = '$5 {x}'" in prompt
        assert "AssertionError: boom" in prompt
        assert "上一轮补丁" in prompt

    def test_plan_without_context_keeps_backward_compatibility(self):
        fake = FakeLLMClient(fixed_content=json.dumps({
            "goal_summary": "plain",
            "operations": [],
            "test_plan": "",
            "requires_schema_change": False,
        }))
        plan = SelfDevPlanner(fake).plan("plain goal")
        assert plan["goal_summary"] == "plain"


# ── 持久化与接线 ──────────────────────────────────────────────────


class TestPersistenceAndWiring:
    def test_persist_repair_run_writes_request_and_operations(self, db_session):
        from aiive.db.models import PatchOperation, SelfDevRequest

        record = {
            "goal": "fix foo",
            "trace_id": "trace-1",
            "status": "tests_passed",
            "started_at": "2026-01-01T00:00:00+00:00",
            "finished_at": "2026-01-01T00:01:00+00:00",
            "rounds": [{"round": 0, "test_ok": True}],
            "final_operations": [{
                "operation": "modify_file",
                "target_file": "backend/aiive/foo.py",
                "reason": "fix",
                "risk_notes": "",
                "requires_schema_change": False,
                "safe_delete_scope": None,
                "not_allowed_yet": False,
            }],
        }

        request = persist_repair_run(db_session, record)

        assert record["request_id"] == request.id
        stored = db_session.get(SelfDevRequest, request.id)
        assert stored is not None
        assert stored.status == "tests_passed"
        assert stored.plan["repair"]["goal"] == "fix foo"
        operations = db_session.query(PatchOperation).filter(
            PatchOperation.request_id == request.id
        ).all()
        assert len(operations) == 1
        assert operations[0].target_file == "backend/aiive/foo.py"

    def test_repair_route_is_registered(self):
        from aiive.api import routes_selfdev
        from fastapi import FastAPI

        app = FastAPI()
        app.include_router(routes_selfdev.router)
        paths = app.openapi()["paths"]

        assert "post" in paths["/api/selfdev/repair"]

    def test_repair_tool_is_registered(self):
        from aiive.tools.builtin_tools import register_builtin_tools
        from aiive.tools.registry import ToolRegistry

        registry = ToolRegistry()
        register_builtin_tools(registry)

        assert registry.get("run_selfdev_tests") is not None
