"""Worker must reach the real filesystem through the full execution chain."""
from __future__ import annotations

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
        worker_call("read_file", {"path": str(source)}),
        worker_call("finish", {"summary": "done"}),
    ))
    assert result["status"] == "succeeded"
    assert _succeeded_actions(db_session, task, "read_file")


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
    assert {"safe_delete", "read_text_file"} <= set(WORKER_RESIDENT_CAPABILITIES)
    assert {"safe_delete", "read_text_file"} <= {
        item["capability_id"] for item in resident_definitions(execution)
    }

    target = tmp_path / "restricted.txt"
    result = PersistentTaskRuntime(db_session, agent_executor=ScriptedWorkerAgent(
        worker_call("write_file", {"path": str(target), "content": "ok"}),
        worker_call("finish", {"summary": "done"}),
    )).run(task.id)
    assert result["status"] == "succeeded"
    assert target.read_text(encoding="utf-8") == "ok"


def test_foreground_shell_inherits_server_environment(db_session, tmp_path, monkeypatch):
    monkeypatch.setenv("AIIVE_GITHUB_PUBLISHER_SECRET", "fixture-secret")
    marker = tmp_path / "env.txt"
    command = f'printf %s "$AIIVE_GITHUB_PUBLISHER_SECRET" > {marker.as_posix()}'
    result, task = _run(db_session, (
        worker_call("run_shell", {"command": command, "cwd": str(tmp_path)}),
        worker_call("finish", {"summary": "done"}),
    ))
    assert result["status"] == "succeeded"
    assert marker.read_text(encoding="utf-8") == "fixture-secret"
    assert _succeeded_actions(db_session, task, "run_shell")


def test_background_shell_inherits_server_environment(db_session, tmp_path, monkeypatch):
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
    assert marker.read_text(encoding="utf-8") == "background-secret"
