"""Worker must reach the real filesystem through the full execution chain."""
from __future__ import annotations

import json
import subprocess

from aiive.db.models import AgentAction
from aiive.project_paths import source_root
from aiive.task_runtime.runtime import PersistentTaskRuntime
from tests.support import ScriptedWorkerAgent, worker_call
from tests.unit.backend.test_persistent_task_runtime import _task, _thread


def _run(db_session, calls):
    thread = _thread(db_session)
    task = _task(db_session, thread, task_brief={"scope": {"capability_policy": "unified"}})
    result = PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(*calls)).run(task.id)
    return result, task


def _succeeded_actions(db_session, task, capability_id):
    return db_session.query(AgentAction).filter_by(
        task_id=task.id, capability_id=capability_id, status="succeeded",
    ).all()


def test_read_absolute_path_without_workspace(db_session, tmp_path):
    target = tmp_path / "outside.txt"
    target.write_text("outside-content", encoding="utf-8")
    result, task = _run(db_session, (
        worker_call("read_file", {"path": str(target)}),
        worker_call("finish", {"summary": "done"}),
    ))
    assert result["status"] == "succeeded"
    assert _succeeded_actions(db_session, task, "read_file")


def test_source_search_includes_root_matches_and_shows_long_line_hits(tmp_path):
    from aiive.tools.registry import get_tool_registry

    tool = get_tool_registry().get("search_files")
    (tmp_path / "main.py").write_text("x" * 800 + "match_here", encoding="utf-8")
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "lib.py").write_text("match_here", encoding="utf-8")
    args = {"patterns": ["match_here"], "mode": "matches", "path": str(tmp_path), "glob": "**/*.py"}
    hit, = tool._run(**args)["files"][0]["matches"]
    assert "match_here" in hit["preview"] and hit["char_offset"] > 0
    page = tool._run(**args, include_dependencies=True, max_results=1)
    assert page["next_offset"] == 1
    last = tool._run(**args, include_dependencies=True, offset=page["next_offset"])
    assert last["files"][0]["path"].endswith("lib.py") and last["next_offset"] is None


def test_worker_environment_follows_current_trust_unless_explicitly_restricted(db_session):
    from aiive.control.scope import TaskScope
    from aiive.control.tool_trust import ToolTrustPolicy
    from aiive.task_runtime.context_engine import ContextEngine

    task = _task(db_session, _thread(db_session), task_brief={"scope": {}})
    for mode in ("full_trust", "standard"):
        ToolTrustPolicy.save(db_session, mode, None)
        context = ContextEngine(db_session).task_context(task)
        scope = TaskScope.from_brief(task.task_brief, full_trust=mode == "full_trust")
        assert context["task"]["scope"]["allow_secrets"] == (mode == "full_trust")
        assert bool(scope.validate_arguments("desktop_exec", {"env": {"CI": "true"}})) == (mode == "standard")
    for explicit in ({"allow_secrets": False}, {"read_only": True}, {"capability_policy": "restricted"}):
        assert not TaskScope.from_brief({"scope": explicit}, full_trust=True).allow_secrets


def test_write_outside_any_allowed_root_without_approval(db_session, tmp_path):
    target = tmp_path / "nested" / "created.txt"
    result, task = _run(db_session, (
        worker_call("write_file", {"path": str(target), "content": "created"}),
        worker_call("finish", {"summary": "done"}),
    ))
    assert result["status"] == "succeeded"
    assert target.is_file() and target.read_text(encoding="utf-8") == "created"
    assert _succeeded_actions(db_session, task, "write_file")


def test_shell_runs_in_arbitrary_cwd(db_session, tmp_path):
    marker = tmp_path / "marker.txt"
    command = f"echo shell-ok > {marker.as_posix()}"
    result, task = _run(db_session, (
        worker_call("run_shell", {"command": command, "cwd": str(tmp_path)}),
        worker_call("finish", {"summary": "done"}),
    ))
    assert result["status"] == "succeeded"
    assert marker.is_file()
    assert _succeeded_actions(db_session, task, "run_shell")


def test_read_aiive_source_root(db_session):
    source = source_root() / "backend" / "aiive" / "tools" / "builtin_files.py"
    assert source.is_file()
    result, task = _run(db_session, (
        worker_call("read_file", {"path": str(source), "start_line": 1, "max_chars": 8000}),
        worker_call("finish", {"summary": "done"}),
    ))
    assert result["status"] == "succeeded"
    action, = _succeeded_actions(db_session, task, "read_file")
    page = json.loads(action.result_summary["summary"])["result"]
    assert page["content"] == source.read_bytes().decode("utf-8")[:8000]


def test_full_trust_goal_only_delegation_edits_checks_and_pushes(db_session, tmp_path, monkeypatch):
    from langchain_core.messages import AIMessage

    from aiive.context.run_context import RunContext
    from aiive.control.tool_trust import ToolTrustPolicy
    from aiive.task_runtime.agent_executor import TaskAgentExecutor
    from aiive.task_runtime.tools import build_main_agent_registry
    from aiive.tools.langchain_adapter import build_langchain_tools

    root = tmp_path / "project"
    remote = tmp_path / "remote.git"
    root.mkdir()

    def git(*args):
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout.strip()

    git("init", "--bare", "-b", "main", str(remote))
    git("init", "-b", "main")
    git("config", "user.name", "Worker Test")
    git("config", "user.email", "test@localhost")
    git("config", "commit.gpgsign", "false")
    git("remote", "add", "origin", "../remote.git")
    (root / "check.sh").write_text("exit 1\n", encoding="utf-8")
    git("add", "check.sh")
    git("commit", "-m", "initial")
    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(root))
    ToolTrustPolicy.save(db_session, "full_trust", None)
    ctx = RunContext(thread_id=_thread(db_session).id, trace_id="coding")
    delegate = build_langchain_tools(build_main_agent_registry(), ctx, ["delegate_task"])[0]
    goal = "修复本项目 check.sh，检查通过后提交并推送到 origin 的 main"
    task_id = json.loads(delegate.invoke({"goal": goal}))["task_id"]

    class CodingModel:
        def bind_tools(self, tools, **kwargs):
            self.names = {tool["function"]["name"] for tool in tools}
            return self

        def invoke(self, messages, **kwargs):
            context = json.loads(messages[1].content)
            assert "goal" not in context["task"]
            assert messages[2].type == "human" and messages[2].content.startswith(f"【任务】{goal}")
            assert context["tool_trust_mode"] == "full_trust" and context["task"]["scope"]["allow_secrets"]
            cwd = json.loads(messages[-1].content)["current_state"]["runtime"]["canonical_source_root"]
            receipts = [json.loads(m.content) for m in messages if m.type == "tool"]
            if not receipts:
                call = worker_call("read_file", {"filename": "check.sh"})
            elif len(receipts) == 1:
                errors = {item["path"]: item for item in receipts[-1]["issues"]}
                assert errors["path"]["code"] == "missing" and "path" in errors["filename"]["expected"]
                call = worker_call("read_file", {"path": cwd + "/check.sh"})
            elif len(receipts) == 2:
                source = receipts[-1]["result"]
                call = worker_call("edit_file", {"path": source["path"], "old_text": source["content"],
                                                  "new_text": "exit 0\n", "expected_sha256": source["sha256"]})
            elif len(receipts) == 3:
                assert receipts[-1]["ok"]
                call = worker_call("run_shell", {"cwd": cwd, "command": "bash check.sh"})
            elif len(receipts) == 4:
                assert receipts[-1]["ok"]
                call = worker_call("run_shell", {"cwd": cwd, "command":
                                   'git add check.sh && git commit -m fix && git push origin HEAD:main'})
            else:
                assert len(receipts) == 5 and receipts[-1]["ok"]
                call = worker_call("finish", {"summary": "Checked and pushed."})
            assert call["name"] in self.names
            return AIMessage(content="", tool_calls=[call])

    executor = TaskAgentExecutor(db_session, chat_model=CodingModel())
    result = PersistentTaskRuntime(db_session, agent_executor=executor).run(task_id)
    assert result["status"] == "succeeded"
    assert git("status", "--porcelain") == ""
    assert git("--git-dir", str(remote), "show", "main:check.sh") == "exit 0"
    assert git("--git-dir", str(remote), "rev-parse", "main") == git("rev-parse", "HEAD")


def test_selfdev_worker_reads_supplied_files_and_retries_same_command(db_session, tmp_path, monkeypatch):
    from aiive.config import settings
    from aiive.task_runtime.router import enqueue_selfdev_task

    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(tmp_path))
    monkeypatch.setattr(settings, "shell_output_preview_chars", 2000)
    check = tmp_path / "check.sh"
    check.write_text("printf '%3000s' x\necho last-line\necho fix-this-check >&2\nexit 1\n", encoding="utf-8")
    task = enqueue_selfdev_task(db_session, "修复失败的检查", files=["check.sh"])
    run = worker_call("run_shell", {"command": "bash check.sh", "cwd": str(tmp_path)})
    agent = ScriptedWorkerAgent(run, worker_call("edit_file", {
        "path": str(check), "old_text": "exit 1", "new_text": "exit 0",
    }), run, worker_call("finish", {"summary": "检查已通过"}))
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    context = json.loads(agent.contexts[0][1].content)
    assert context["task"]["inputs"]["files"] == ["check.sh"]
    assert json.loads(agent.contexts[0][-1].content)["current_state"]["runtime"]["canonical_source_root"] == str(tmp_path)
    failure = next(json.loads(msg.content) for msg in agent.contexts[1] if msg.type == "tool")
    assert failure["error_type"] == "shell_exit_nonzero"
    assert failure["exit_code"] == 1 and failure["diagnostics"]["stdout"].endswith("last-line\n")
    assert "stderr" not in failure["diagnostics"]
    assert failure["output_artifacts"]["stdout"]["next_offset"] == 2000
    assert "stdout_next_offset" not in failure
    assert failure["output_artifacts"]["stdout"]["artifact_id"]
    assert "summary" not in failure and "fix-this-check" in failure["stderr"]
    assert len(failure["stdout"]) == 2000
    assert len(_succeeded_actions(db_session, task, "run_shell")) == 1


def test_restricted_scope_keeps_worker_local_capabilities(db_session, tmp_path):
    from aiive.control.capability_broker import CapabilityBroker
    from aiive.control.scope import TaskScope
    from aiive.task_runtime.tool_injection import WORKER_RESIDENT_CAPABILITIES, resident_definitions

    base = ("read_file", "list_files", "search_files", "edit_file", "write_file", "apply_patch",
            "safe_delete", "read_text_file", "run_shell", "shell_session")
    task = _task(db_session, _thread(db_session), task_brief={
        "scope": {"capability_policy": "restricted", "allowed_capabilities": ["search_knowledge"]},
    })
    scope = TaskScope.from_brief(task.task_brief)
    assert all(scope.allows_capability(name) for name in base)
    assert not scope.allows_capability("publish_task_pr")

    execution = CapabilityBroker(db_session).registry_for(task)
    assert all(execution.get(name) is not None for name in base)
    assert {"safe_delete", "read_file"} <= set(WORKER_RESIDENT_CAPABILITIES)
    assert {"safe_delete", "read_file"} <= {
        item["capability_id"] for item in resident_definitions(execution)
    }

    target = tmp_path / "restricted.txt"
    result = PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(
        worker_call("write_file", {"path": str(target), "content": "ok"}),
        worker_call("finish", {"summary": "done"}),
    )).run(task.id)
    assert result["status"] == "succeeded"
    assert target.read_text(encoding="utf-8") == "ok"


def test_foreground_shell_excludes_publisher_credentials(db_session, tmp_path, monkeypatch):
    monkeypatch.setenv("AIIVE_GITHUB_PUBLISHER_SECRET", "fixture-secret")
    marker = tmp_path / "env.txt"
    command = f'printf %s "$AIIVE_GITHUB_PUBLISHER_SECRET" > {marker.as_posix()}'
    result, task = _run(db_session, (
        worker_call("run_shell", {"command": command, "cwd": str(tmp_path)}),
        worker_call("finish", {"summary": "done"}),
    ))
    assert result["status"] == "succeeded"
    assert marker.read_text(encoding="utf-8") == ""
    assert _succeeded_actions(db_session, task, "run_shell")


def test_background_shell_excludes_publisher_credentials(db_session, tmp_path, monkeypatch):
    from aiive.tools.shell_sessions import read_session, start_session

    monkeypatch.setenv("AIIVE_GITHUB_PUBLISHER_SECRET", "background-secret")
    marker = tmp_path / "bg-env.txt"
    command = f'printf %s "$AIIVE_GITHUB_PUBLISHER_SECRET" > {marker.as_posix()}'
    thread = _thread(db_session)
    task = _task(db_session, thread)
    session = start_session(task.id, command, str(tmp_path), 30, {})
    state = None
    for _ in range(40):
        state = read_session(task.id, session["session_id"], wait_seconds=1)
        if state.get("status") == "finished":
            break
    assert state is not None and state["status"] == "finished"
    assert marker.read_text(encoding="utf-8") == ""


def test_worker_reads_exact_symbol_and_continues_only_to_requested_end(db_session, tmp_path):
    target = tmp_path / "handlers.py"
    body = '    @staticmethod\n    async def serve():\n        return "done"\n'
    target.write_text("class Handler:\n" + body + "\ndef unrelated():\n    pass\n", encoding="utf-8")
    task = _task(db_session, _thread(db_session), task_brief={"scope": {"capability_policy": "unified"}})
    agent = ScriptedWorkerAgent(
        worker_call("search_files", {"path": str(target), "mode": "symbols", "patterns": ["serve"]}),
        worker_call("read_file", {"path": str(target), "symbol": "Handler.serve", "max_chars": 24}),
        worker_call("finish", {"summary": "Read the declaration"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    found, read = [json.loads(msg.content) for msg in agent.contexts[-1] if msg.type == "tool"]
    assert found["result"]["files"][0]["matches"][0]["symbol"] == "Handler.serve"
    assert read["result"]["content"] == body[:24] and read["truncated"]
    assert read["continuation"]["end_line"] == 4
    from aiive.tools.workspace_files import read_page
    rest = read_page(target, **read["continuation"])
    assert rest["complete"] and not rest["eof"]
    assert read["result"]["content"] + rest["content"] == body


def test_worker_searches_multiple_literals_then_reads_only_selected_ranges(db_session, tmp_path):
    from aiive.tools.workspace_files import read_page

    target = tmp_path / "index.txt"
    target.write_bytes(b"alpha\nskip\nbeta\n")
    task = _task(db_session, _thread(db_session), task_brief={"scope": {"capability_policy": "unified"}})
    agent = ScriptedWorkerAgent(
        worker_call("search_files", {"path": str(target), "patterns": ["alpha", "beta"], "literal": True, "mode": "matches"}),
        worker_call("read_file", {"path": str(target), "ranges": [[1, 1], [3, 3]], "max_chars": 8}),
        worker_call("finish", {"summary": "Located both entries"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    found, read = [json.loads(msg.content) for msg in agent.contexts[-1] if msg.type == "tool"]
    assert [row["line"] for row in found["result"]["files"][0]["matches"]] == [1, 3]
    assert [row["content"] for row in read["result"]["sections"]] == ["alpha\n", "be"]
    assert read["truncated"] and "continuation" not in read["result"]
    rest = read_page(target, **read["continuation"])
    assert rest["complete"] and rest["sections"][0]["content"] == "ta\n"
