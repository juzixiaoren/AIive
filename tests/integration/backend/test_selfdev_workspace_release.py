"""Real SelfDev candidate validation, release and rollback through Supervisor."""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import urllib.request
from pathlib import Path

from aiive.config import settings
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.db.models import AgentAction, ApprovalRequest, Thread
from aiive.task_runtime.agent_executor import TaskAgentExecutor
from aiive.task_runtime.repository import TaskRepository
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.tools.local_shell import resolve_bash
from tests.unit.backend.test_coding_workspace import ScriptedCodingModel, _call, _git, _result


def test_selfdev_candidate_with_real_gate_and_supervisor(db_session, tmp_path, monkeypatch):
    from aiive.prompts import get_prompt_registry
    from aiive.supervisor.client import SupervisorClient
    from aiive.supervisor.daemon import Supervisor, SupervisorConfig
    from aiive.supervisor.release_manager import ReleaseManager
    from aiive.supervisor.slot_manager import SlotManager

    import pytest

    if not shutil.which("bwrap"):
        pytest.skip("Real candidate verification requires Linux Bubblewrap")
    assert resolve_bash() and shutil.which("git") and shutil.which("npm"), "Bash, Git and npm required"
    ToolTrustPolicy.save(db_session, "full_trust", None)
    repo = Path.cwd()
    source = tmp_path / "source"
    source.mkdir()
    ignore = shutil.ignore_patterns("__pycache__", "node_modules", "dist", "*.pyc", "*.egg-info")
    for folder in ("backend", "frontend", "shared", "apps/desktop"):
        shutil.copytree(repo / folder, source / folder, ignore=ignore)
    for file in ("pyproject.toml", "alembic.ini"):
        shutil.copy2(repo / file, source / file)
    pytest_target = source / "tests/unit/backend/test_health.py"
    pytest_target.parent.mkdir(parents=True, exist_ok=True)
    pytest_target.write_text(
        "from aiive.coding_probe import VALUE\n\ndef test_repair():\n    assert VALUE == 2\n",
        encoding="utf-8",
    )
    for filename in ("test_context_assembler.py", "test_prompt_registry.py"):
        (pytest_target.parent / filename).write_text(
            "from aiive.runtime.system_contract import build_stable_contract\n"
            "\ndef test_prompt_assembly():\n    assert build_stable_contract()\n",
            encoding="utf-8",
        )
    (source / ".gitignore").write_text("node_modules/\ndist/\n__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    target = "backend/aiive/coding_probe.py"
    (source / target).write_text("VALUE = 0\n", encoding="utf-8")
    (source / ".env").write_text("FIXTURE_SECRET=source-only\n", encoding="utf-8")
    (source / ".env.example").write_text("FIXTURE_SECRET=\n", encoding="utf-8")
    (source / "logs").mkdir()
    (source / "logs/state.txt").write_text("runtime log", encoding="utf-8")
    _git(source, "init", "-q")
    _git(source, "add", ".")
    _git(source, "-c", "user.name=AIive Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(source))
    monkeypatch.setenv("AIIVE_SLOTS_ROOT", str(tmp_path / "slots"))
    monkeypatch.setenv("AIIVE_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("AIIVE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'runtime.db').as_posix()}")
    monkeypatch.setenv("AIIVE_MEMORY_VECTOR_ENABLED", "false")
    monkeypatch.setenv("AIIVE_TOOL_DISCOVERY_VECTOR_ENABLED", "false")
    monkeypatch.setattr(settings, "aiive_data_dir", str(tmp_path / "data"))
    deploy = SlotManager()
    assert not deploy.base_dir.exists()
    deploy.ensure_initialized(source)
    assert deploy.get_active_slot() == "A"
    assert (deploy.active_app_root() / target).read_text(encoding="utf-8") == "VALUE = 0\n"
    assert not (deploy.active_app_root() / ".env").exists()
    assert (deploy.active_app_root() / ".env.example").is_file()
    assert deploy.read_manifest(deploy.base_dir / "B")["slot"] == "B"
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "true")

    contract = "backend/aiive/prompts/agent/stable_contract.md"
    heading = (source / contract).read_text(encoding="utf-8").splitlines()[0]
    desktop = "apps/desktop/src/node-host/locks.mjs"
    desktop_text = (source / desktop).read_text(encoding="utf-8")
    first_line = next(line for line in desktop_text.splitlines() if line.strip() and desktop_text.count(line) == 1)
    thread = Thread(title="SelfDev Worker")
    db_session.add(thread)
    db_session.flush()
    deps = repo / "frontend" / "node_modules"
    task = TaskRepository(db_session).create_task(
        thread_id=thread.id, goal="Test cumulative workspace repair and candidate release.",
        task_brief={"acceptance_criteria": ["Preserve prompt and desktop edits after fixing test failures."],
                    "scope": {"allow_network": not deps.is_dir()}},
        enqueue=False,
    )
    steps = [
        _call("run_shell", cwd=str(source), command="git grep -l 'def build_stable_contract' -- backend/aiive/runtime"),
        _call("read_file", path=str(source / "backend/aiive/runtime/system_contract.py")),
        _call("edit_file", path=contract, old_text=heading, new_text=heading + "\n\nCoding acceptance probe."),
        _call("edit_file", path=desktop, old_text=first_line, new_text="// Coding acceptance probe\n" + first_line),
        _call("edit_file", path=target, old_text="VALUE = 0", new_text="VALUE = 1"),
        _call("run_shell", command="git diff --stat && git diff --check"),
        _call("run_selfdev_repair", goal="Validate candidate while probe still fails", files=[target], workspace="."),
        _call("read_file", path=target),
        _call("edit_file", path=target, old_text="VALUE = 1", new_text="VALUE = 2"),
        _call("run_shell", command="python -m pytest tests/unit/backend/test_health.py -q",
              timeout_seconds=60),
        _call("run_shell", command="git status --short",
              cwd=str(source / "frontend"), timeout_seconds=60),
        _call("run_selfdev_repair", goal="Validate all current workspace changes"),
        ("task_finish", {"summary": "Candidate tested.", "verification_claims": [{
            "criterion_id": "acceptance-1",
            "rationale": "The protected candidate contains both workspace edits and the repair passed targeted validation.",
        }]}),
    ]

    class UseInstalledDependencies(ScriptedCodingModel):
        def invoke(self, messages, **kwargs):
            workspace = (task.task_state.get("workspaces") or {}).get("backend")
            installed = Path(workspace["path"]) / "frontend" / "node_modules" if workspace else None
            if installed and deps.is_dir() and not installed.is_dir():
                subprocess.run(["node", "-e", "require('fs').symlinkSync(process.argv[1], process.argv[2], 'junction')",
                                str(deps), str(installed)], check=True, capture_output=True)
            return super().invoke(messages, **kwargs)

    worker = TaskAgentExecutor(db_session, chat_model=UseInstalledDependencies(steps))
    runtime = PersistentTaskRuntime(db_session, agent_executor=worker)
    result = runtime.run(task.id)
    for _ in range(20):
        if not result.get("continued"):
            break
        result = runtime.run(task.id)
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence).all()
    assert result["status"] == "succeeded", (result, [
        (row.capability_id, row.status, row.error_message) for row in actions
    ][-8:])
    from aiive.tools.shell_isolation import isolation_error

    shell_error = isolation_error(task.task_state["workspaces"]["backend"]["path"], network=not deps.is_dir())
    failures = {6} | ({0, 5, 9, 10} if shell_error else set())
    assert [row.status for row in actions] == ["failed" if i in failures else "succeeded" for i in range(12)], [
        (row.capability_id, row.status, row.error_message)
        for row in actions if row.status != "succeeded"
    ]
    first = _result(db_session, actions[0])
    if shell_error:
        assert "candidate_shell_isolation_unavailable" in (actions[0].error_message or "")
    else:
        assert "backend/aiive/runtime/system_contract.py" in first["stdout"].replace("\\", "/")
    assert _result(db_session, actions[1])["complete"]
    assert _result(db_session, actions[7])["content"].splitlines() == ["VALUE = 1"]
    assert _result(db_session, actions[6])["targeted_test_report"]["failed"] > 0
    staged = _result(db_session, actions[-1])
    workspace = Path(task.task_state["workspaces"]["backend"]["path"])
    candidate = Path(staged["candidate_root"])
    for root in (workspace, candidate):
        assert not (root / ".env").exists()
        assert not (root / "logs").exists()
        assert (root / ".env.example").is_file()

    from aiive.task_runtime.workspace import inventory, snapshot_hash

    digest = snapshot_hash(inventory(workspace, git=True))
    assert digest == staged["targeted_test_report"]["workspace_hash"] == staged["workspace_hash"]
    assert digest == task.task_state["workspace_delivery"]["hash"] == deploy.read_manifest(candidate.parent)["workspace_hash"]
    assert task.task_state["workspace_delivery"]["action_id"] == actions[-1].id
    assert staged["targeted_test_report"]["ok"] and staged["gate"]["ok"]
    assert any("test:node-host" in check["file"] for check in staged["targeted_test_report"]["results"])
    assert db_session.query(ApprovalRequest).filter_by(task_id=task.id).count() == 0
    assert deploy.get_active_slot() == "A"

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    supervisor = Supervisor(SupervisorConfig(port=port, start_timeout=40, monitor_seconds=0,
                                             state_dir=str(tmp_path / "control")))
    try:
        assert supervisor.recover()["ok"]
        old_pid = supervisor.state()["process"]["pid"]
        from aiive.context.run_context import RunContext
        from aiive.supervisor import client as supervisor_client
        from aiive.tools.builtin_selfdev import PromoteSlotTool, RunSelfdevRepairTool
        from tests.tool_helpers import invoke_test_tool
        from aiive.supervisor.slot_manager import read_candidate_state

        client = SupervisorClient(supervisor.paths)
        publisher = ReleaseManager(client=client)
        monkeypatch.setattr(supervisor_client, "supervisor_client_from_settings", lambda: client)
        context = RunContext(thread_id=thread.id, task_id=task.id, task_workspace=str(workspace),
                             action_id="redelivery", trace_id=task.id, source="task_runtime")
        artifact = workspace / target
        original = artifact.read_text(encoding="utf-8")
        assert read_candidate_state(candidate.parent)["workspace_hash"] == staged["workspace_hash"]
        assert "another_task" in publisher.promote(task_id="other")["error"]

        # Changes after delivery and after an accepted control request both block release.
        artifact.write_text(original + "# newer\n", encoding="utf-8")
        denied = invoke_test_tool(PromoteSlotTool, ctx=context)
        assert denied["error"].startswith("workspace_changed_since_validation"), denied
        artifact.write_text(original, encoding="utf-8")
        pending = publisher.promote(task_id=task.id)
        assert pending["status"] == "switch_requested", pending
        artifact.write_text(original + "# publish this revision\n", encoding="utf-8")
        supervisor.tick()
        rejected = client.result(pending["request_id"])
        assert rejected["error"].startswith("workspace_changed_since_validation"), rejected
        assert deploy.get_active_slot() == "A"

        updated = invoke_test_tool(RunSelfdevRepairTool, promote=True, ctx=context)
        assert updated["ok"] and updated["workspace_hash"] != staged["workspace_hash"], updated
        assert (candidate / target).read_text(encoding="utf-8") == original + "# publish this revision\n"
        release = updated["promotion"]
        assert release["status"] == "switch_requested", release
        supervisor.tick()
        outcome = SupervisorClient(supervisor.paths).result(release["request_id"])
        assert outcome["ok"], outcome
        assert deploy.get_active_slot() == "B"
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health?runtime=true", timeout=5) as response:
            runtime = json.load(response)["runtime"]
        assert runtime["loaded_slot"] == "B" and runtime["pid"] != old_pid
        assert Path(runtime["system_contract_module"]).is_relative_to(deploy.active_app_root())
        expected = deploy.read_manifest(deploy.base_dir / "B")["stable_contract_audit_ref"]
        assert runtime["stable_contract_audit_ref"] == expected
        assert expected != get_prompt_registry().render("agent.stable_contract").audit_ref
        deploy.ensure_initialized(source)
        assert deploy.get_active_slot() == "B"
        rollback = publisher.rollback()
        assert rollback["status"] == "switch_requested", rollback
        supervisor.tick()
        assert client.result(rollback["request_id"])["ok"]
        assert deploy.get_active_slot() == "A"
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health?runtime=true", timeout=5) as response:
            assert json.load(response)["runtime"]["loaded_slot"] == "A"
    finally:
        from aiive.supervisor.process_control import ProcessRecord

        raw = supervisor.state().get("process")
        supervisor.controller.stop(ProcessRecord.from_dict(raw) if isinstance(raw, dict) else None)



def test_candidate_shell_confines_foreground_and_background_children(db_session, tmp_path, monkeypatch):
    from aiive.db.models import ApprovalRequest
    from aiive.task_runtime.workspace import read_metadata

    source = tmp_path / "source"
    source.mkdir()
    protected = source / "protected.txt"
    protected.write_text("canonical", encoding="utf-8")
    for name in ("backend/aiive", "frontend", "apps/android", "tests", "docs", "deploy", "assets"):
        folder = source / name
        folder.mkdir(parents=True)
        (folder / "fixture.txt").write_text(name, encoding="utf-8")
    (source / ".env.example").write_text("EXAMPLE=", encoding="utf-8")
    (source / ".env").write_text("SECRET=fixture", encoding="utf-8")
    (source / "live.sqlite3").touch()
    _git(source, "init", "-q")
    _git(source, "add", ".")
    _git(source, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
    slots = tmp_path / "slots"
    active = slots / "A" / "app"
    active.mkdir(parents=True)
    active_file = active / "protected.txt"
    active_file.write_text("active", encoding="utf-8")
    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(source))
    monkeypatch.setenv("AIIVE_SLOTS_ROOT", str(slots))
    monkeypatch.setenv("AIIVE_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setattr(settings, "aiive_data_dir", str(tmp_path / "data"))
    ToolTrustPolicy.save(db_session, "full_trust", None)
    thread = Thread(title="Candidate shell")
    db_session.add(thread)
    db_session.flush()
    task = TaskRepository(db_session).create_task(thread_id=thread.id, goal="Check the isolated candidate.")
    config = source / ".git" / "config"
    git_before = config.read_bytes()
    probe = f"""from pathlib import Path
import subprocess
import sys

protected = {str(protected)!r}
Path("alias").symlink_to(protected)
for path in [protected, {str(active_file)!r}, {str(config)!r}, "alias", ".git"]:
    write = "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('changed')"
    assert subprocess.run([sys.executable, "-c", write, path], capture_output=True).returncode != 0, path
Path("alias").unlink()
with Path("logs/marker.txt").open("a") as stream:
    stream.write("allowed\\n")
"""

    def steps():
        yield _call("read_file", path=str(protected))
        yield _call("write_file", path="logs/probe.py", content=probe)
        yield _call("run_shell", command="python logs/probe.py")
        workspace = Path(task.task_state["workspaces"]["backend"]["path"])
        if not (workspace / "logs/marker.txt").exists():
            yield ("task_finish", {"summary": "Shell isolation unavailable", "report_status": "partial"})
            return
        yield _call("run_shell", command="python logs/probe.py", cwd=str(source), background=True)
        latest = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence.desc())
        session_id = _result(db_session, latest.first())["session_id"]
        for _ in range(4):
            yield _call("shell_session", session_id=session_id)
            receipt = _result(db_session, latest.first())
            if receipt["status"] == "finished":
                assert receipt["command_ok"], receipt
                break
        else:
            raise AssertionError("isolated background shell did not finish")
        yield ("task_finish", {"summary": "Candidate checked"})

    worker = TaskAgentExecutor(db_session, chat_model=ScriptedCodingModel(steps()))
    runtime = PersistentTaskRuntime(db_session, agent_executor=worker)
    result = runtime.run(task.id)
    for _ in range(20):
        if not result.get("continued"):
            break
        result = runtime.run(task.id)
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence).all()
    workspace = Path(task.task_state["workspaces"]["backend"]["path"])
    from aiive.tools.shell_isolation import isolation_error

    if isolation_error(str(workspace), network=False):
        assert result["status"] == "partial"
        assert "candidate_shell_isolation_unavailable" in actions[2].error_message
        assert not (workspace / "logs/marker.txt").exists()
    else:
        assert result["status"] == "succeeded"
        assert (workspace / "logs/marker.txt").read_text(encoding="utf-8").splitlines() == ["allowed", "allowed"]
    assert protected.read_text(encoding="utf-8") == "canonical"
    assert active_file.read_text(encoding="utf-8") == "active"
    assert config.read_bytes() == git_before
    assert (workspace / ".env.example").exists()
    assert not (workspace / ".env").exists()
    assert not (workspace / "live.sqlite3").exists()
    metadata = read_metadata(workspace)
    assert metadata["task_id"] == task.id and metadata["source_commit"]
    assert {"backend/aiive/fixture.txt", "frontend/fixture.txt", "apps/android/fixture.txt", "tests/fixture.txt",
            "docs/fixture.txt", "deploy/fixture.txt", "assets/fixture.txt"} <= metadata["files"].keys()
    assert db_session.query(ApprovalRequest).filter_by(task_id=task.id).count() == 0
