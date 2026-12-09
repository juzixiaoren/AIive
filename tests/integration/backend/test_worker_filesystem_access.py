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
