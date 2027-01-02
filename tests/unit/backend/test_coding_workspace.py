"""Scripted model decisions through real Worker functions and local processes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import time

import pytest
from langchain_core.messages import AIMessage

from aiive.config import settings
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.db.models import AgentAction, ApprovalRequest, Thread
from aiive.task_runtime.agent_executor import TaskAgentExecutor
from aiive.task_runtime.evidence import EvidenceStore
from aiive.task_runtime.repository import TaskRepository
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.tools.local_shell import resolve_bash


class ScriptedCodingModel:
    def __init__(self, steps):
        self.steps = iter(steps)
        self.pending = None

    def bind_tools(self, tools, **kwargs):
        self.functions = {item["function"]["name"]: item["function"] for item in tools}
        return self

    def invoke(self, messages, **kwargs):
        tool, args = self.pending or next(self.steps)
        name = tool
        if name not in self.functions:
            self.pending = (tool, args)
            return AIMessage(content="", tool_calls=[{
                "name": "task_search_capabilities", "args": {"query": tool}, "id": f"describe_{name}",
            }])
        self.pending = None
        definition = self.functions[name]
        if tool == "read_file":
            assert "preconditions" not in definition["parameters"]["properties"]
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}],
                         usage_metadata={"input_tokens": 30, "output_tokens": 10, "total_tokens": 40})


def _call(tool, **arguments):
    return tool, arguments


def _git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def _result(db, action):
    from aiive.db.models import TaskEvidence

    item = db.query(TaskEvidence).filter_by(action_id=action.id).one()
    data, more = EvidenceStore.read(db, item, 0, item.content_size)
    assert not more
    result = json.loads(data)
    return result.get("result", result.get("details", result))


@pytest.mark.parametrize("git", [True, False])
def test_workspace_edit_patch_and_failed_test_recovery(db_session, tmp_path, monkeypatch, git):
    if not resolve_bash() or not shutil.which("git"):
        pytest.skip("Bash and Git required")
    ToolTrustPolicy.save(db_session, "full_trust", None)
    monkeypatch.setattr(settings, "aiive_data_dir", str(tmp_path / "data"))
    source = tmp_path / "source"
    source.mkdir()
    (source / "test_probe.py").write_text("import os\n\ndef test_probe():\n    assert os.environ.get(\"AIIVE_TEST_WORKSPACE\") == \"active\"\n    assert 1 == 2\n", encoding="utf-8")
    (source / "second.txt").write_bytes(b"before\r\n")
    (source / ".env").write_text("TEST_SECRET=fixture\n", encoding="utf-8")
    (source / ".env.example").write_text("TEST_SECRET=\n", encoding="utf-8")
    for folder in (".data", "slots", "runtime", "pgdata", "postgres", "qdrant", "object_store", "logs",
                   "backend/aiive/runtime"):
        path = source / folder
        path.mkdir(parents=True, exist_ok=True)
        (path / "fixture.py").write_text("VALUE = 1\n", encoding="utf-8")
    if git:
        _git(source, "init", "-q")
        _git(source, "add", ".")
        _git(source, "-c", "user.name=AIive Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture")
    thread = Thread(title="Coding Worker")
    db_session.add(thread)
    db_session.flush()
    task = TaskRepository(db_session).create_task(
        thread_id=thread.id, goal="Fix probe and edit second file.",
        task_brief={"scope": {"capability_policy": "unified", "env": {"AIIVE_TEST_WORKSPACE": "active"}}},
        enqueue=False,
    )
    steps = [
        _call("run_shell", command="python -m pytest -q test_probe.py", cwd=str(source)),
        _call("read_file", path=str(source / "test_probe.py")),
        _call("edit_file", path=str(source / "test_probe.py"), old_text="assert 1 == 2", new_text="assert 2 == 2"),
        _call("edit_file", path=str(source / "second.txt"), old_text="before", new_text="after",
              expected_sha256=hashlib.sha256(b"before\r\n").hexdigest()),
        _call("apply_patch", path=str(source), patch=(
            "*** Begin Patch\n*** Add File: third.txt\n+created\n*** End Patch" if git
            else "--- /dev/null\n+++ third.txt\n@@ -0,0 +1 @@\n+created\n"
        )),
        _call("run_shell", command="python -m pytest -q test_probe.py" + (" && git diff" if git else ""), cwd=str(source)),
        ("task_finish", {"summary": "Tests passed."}),
    ]
    worker = TaskAgentExecutor(db_session, chat_model=ScriptedCodingModel(steps))
    runtime = PersistentTaskRuntime(db_session, agent_executor=worker)
    result = runtime.run(task.id)
    for _ in range(20):
        if not result.get("continued"):
            break
        result = runtime.run(task.id)
    assert result["status"] == "succeeded", result
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence).all()
    assert [row.status for row in actions] == ["failed", *["succeeded"] * 5], [
        (row.capability_id, row.status, row.error_message) for row in actions
    ]
    assert (source / "second.txt").read_bytes() == b"after\r\n"
    assert (source / ".env.example").is_file()
    assert (source / "backend/aiive/runtime/fixture.py").is_file()
    assert _result(db_session, actions[3])["changed"]
    assert (source / "third.txt").read_text(encoding="utf-8") == "created\n"
    assert "assert 2 == 2" in (source / "test_probe.py").read_text(encoding="utf-8")
    assert db_session.query(ApprovalRequest).filter_by(task_id=task.id).count() == 0



@pytest.mark.parametrize("invalid", ["zero", "malformed", "truncated", "truncated_text"])
@pytest.mark.parametrize("recovers", [True, False])
def test_worker_corrects_invalid_tool_calls_without_dispatch(db_session, tmp_path, monkeypatch, invalid, recovers):
    from langchain_core.messages import ToolMessage

    monkeypatch.setattr(settings, "aiive_data_dir", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "tool_argument_max_retries", 2)
    source = tmp_path / "source"
    source.mkdir()
    (source / "probe.txt").write_text("hello", encoding="utf-8")
    thread = Thread(title="Coding correction")
    db_session.add(thread)
    db_session.flush()
    task = TaskRepository(db_session).create_task(
        thread_id=thread.id, goal="Read the probe",
        task_brief={"scope": {"capability_policy": "unified"}},
        enqueue=False,
    )
    bad = {
        "zero": AIMessage(content="I will read the file."),
        "truncated_text": AIMessage(content="Starting", response_metadata={"finish_reason": "length"}),
        "truncated": AIMessage(content="", response_metadata={"finish_reason": "length"}, invalid_tool_calls=[
            {"name": "apply_patch", "args": '{"patch":"partial', "id": "cut", "error": "invalid JSON"},
        ]),
        "malformed": AIMessage(content="", invalid_tool_calls=[
            {"name": None, "args": "{broken", "id": "bad_call", "error": "invalid JSON"},
        ]),
    }[invalid]

    class CorrectingModel(ScriptedCodingModel):
        decisions = 0

        def invoke(self, messages, **kwargs):
            self.decisions += 1
            if self.decisions == 1:
                return bad
            if self.decisions == 2 or not recovers:
                assert db_session.query(AgentAction).filter_by(task_id=task.id).count() == 0
                # 畸形调用有成对错误回执；没有调用时以对话内提示要求模型改用工具。
                assert "current_state" in json.loads(messages[-1].content)
                feedback = messages[-2]
                if invalid in {"malformed", "truncated"}:
                    assert isinstance(feedback, ToolMessage) and feedback.status == "error"
                    receipt = json.loads(feedback.content)
                    assert any(issue["path"] == "arguments" for issue in receipt["issues"])
                    if invalid == "truncated":
                        assert receipt["error_type"] == "output_truncated" and "拆成" in receipt["instruction"]
                else:
                    assert "工具" in str(feedback.content) and not isinstance(feedback, ToolMessage)
                    if invalid == "truncated_text":
                        assert "上限" in str(feedback.content)
            return super().invoke(messages, **kwargs) if recovers else bad

    model = CorrectingModel([_call("read_file", path=str(source / "probe.txt")),
                             ("task_finish", {"summary": "Read probe."})])
    worker = TaskAgentExecutor(db_session, chat_model=model)
    result = PersistentTaskRuntime(db_session, agent_executor=worker).run(task.id)
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).all()
    assert model.decisions == 3
    assert result["status"] == ("succeeded" if recovers else "partial"), result
    if recovers:
        assert [action.capability_id for action in actions] == ["read_file"]
        assert _result(db_session, actions[0])["content"] == "hello"
    else:
        assert not actions


@pytest.mark.parametrize("cancel", [False, True])
def test_worker_waits_for_background_streams_and_exit(db_session, tmp_path, monkeypatch, cancel):
    if not resolve_bash():
        pytest.skip("Bash required")
    ToolTrustPolicy.save(db_session, "full_trust", None)
    monkeypatch.setattr(settings, "aiive_data_dir", str(tmp_path / "data"))
    source = tmp_path / "source"
    source.mkdir()
    thread = Thread(title="Background shell")
    db_session.add(thread)
    db_session.flush()
    task = TaskRepository(db_session).create_task(
        thread_id=thread.id, goal="Wait for shell output",
        task_brief={"scope": {"capability_policy": "unified"}},
        enqueue=False,
    )
    command = "printf begin; sleep 2; printf end; printf err >&2; sleep 1; exit 7"
    if cancel:
        command = "printf begin; sleep 60"
    stdout, stderr = [], []

    class WaitingModel(ScriptedCodingModel):
        decisions = 0

        def invoke(self, messages, **kwargs):
            self.decisions += 1
            actions = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence).all()
            if not actions:
                return super().invoke(messages, **kwargs)
            name = "shell_session"
            if name not in self.functions:
                return AIMessage(content="", tool_calls=[{
                    "name": "task_search_capabilities", "args": {"query": "shell_session"}, "id": "describe_shell_session",
                }])
            current = _result(db_session, actions[-1])
            if actions[-1].capability_id == "shell_session":
                stdout.append(current["stdout"])
                stderr.append(current["stderr"])
                if current["status"] == "finished":
                    if cancel:
                        assert current["cancelled"]
                    else:
                        assert current["exit_code"] == 7 and not current["command_ok"]
                    return super().invoke(messages, **kwargs)
            name = "shell_session"
            args = {"session_id": current["session_id"], "wait_seconds": 20,
                    "stdout_offset": sum(map(len, stdout)), "stderr_offset": sum(map(len, stderr))}
            if cancel and stdout and not current["cancel_requested"]:
                args["cancel"] = True
            return AIMessage(content="", tool_calls=[{"name": name, "id": f"wait_{self.decisions}", "args": args}])

    model = WaitingModel([_call("run_shell", command=command, cwd=str(source), background=True),
                          ("task_finish", {"summary": "Observed exit."})])
    before = time.monotonic()
    worker = TaskAgentExecutor(db_session, chat_model=model)
    runtime = PersistentTaskRuntime(db_session, agent_executor=worker)
    result = runtime.run(task.id)
    for _ in range(20):
        if not result.get("continued"):
            break
        result = runtime.run(task.id)
    assert result["status"] == "succeeded", result
    assert "".join(stdout) == ("begin" if cancel else "beginend")
    assert "".join(stderr) == ("" if cancel else "err")
    assert stdout[0] == "begin"
    assert task.usage.get("discovery_steps", 0) == 0
    assert model.decisions <= 6 and time.monotonic() - before < 30


def test_workspace_reaper_keeps_blocked_task_without_deadline_and_reaps_terminal(db_session, tmp_path, monkeypatch):
    from datetime import timedelta

    from aiive.config import settings
    from aiive.db.models import Thread
    from aiive.task_runtime import workspace
    from aiive.task_runtime.repository import TaskRepository, utcnow

    db_session.add(thread := Thread(title="Workspace retention"))
    db_session.flush()
    repo = TaskRepository(db_session)
    blocked = repo.create_task(thread_id=thread.id, goal="Await user response", enqueue=False)
    repo.transition_task(blocked, "blocked_user")
    blocked.created_at = utcnow() - timedelta(days=10)
    terminal = repo.create_task(thread_id=thread.id, goal="Already completed", enqueue=False)
    repo.cancel_task(terminal.id)
    terminal.completed_at = utcnow() - timedelta(days=settings.aiive_coding_workspace_retention_days + 1)
    for task in (blocked, terminal):
        (tmp_path / task.id).mkdir()
    monkeypatch.setattr(workspace, "data_path", lambda *_: tmp_path)
    monkeypatch.setattr(workspace, "_last_scan", 0)
    workspace.reap_workspaces(db_session)
    assert blocked.status == "blocked_user" and (tmp_path / blocked.id).is_dir()
    assert not (tmp_path / terminal.id).exists()


@pytest.mark.parametrize("tool", ["read_file", "read_text_file"])
def test_worker_whole_file_rejection_and_explicit_pages(db_session, tmp_path, monkeypatch, tool):
    monkeypatch.setattr(settings, "aiive_data_dir", str(tmp_path / "data"))
    target = tmp_path / "unicode.txt"
    target.write_bytes(("汉" * 8000 + "尾").encode())
    thread = Thread(title="Worker pagination")
    db_session.add(thread)
    db_session.flush()
    task = TaskRepository(db_session).create_task(
        thread_id=thread.id, goal="Read the file",
        task_brief={"scope": {"capability_policy": "unified"}}, enqueue=False,
    )
    page = {"max_chars": 8000} if tool == "read_file" else {"offset": 0, "max_chars": 8000}
    steps = [
        _call(tool, path=str(target)),
        _call(tool, path=str(target), **page),
        _call(tool, path=str(target), char_offset=8000),
        ("task_finish", {"summary": "Read two pages."}),
    ]
    worker = TaskAgentExecutor(db_session, chat_model=ScriptedCodingModel(steps))
    runtime = PersistentTaskRuntime(db_session, agent_executor=worker)
    for _ in range(8):
        if not runtime.run(task.id).get("continued"):
            break
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence).all()
    assert [row.status for row in actions] == ["failed", "succeeded", "succeeded"]
    error = actions[0].result_summary
    assert error["error_type"] == "file_pagination_required" and error["retryable"]
    assert tool in error["instruction"]
    details = json.loads(error["summary"])["details"]
    assert details["total_chars"] == 8001 and details["path"] == str(target)
    assert "content" not in details
    pages = [json.loads(action.result_summary["summary"])["result"] for action in actions[1:]]
    assert pages[0]["next_char_offset"] == 8000
    assert pages[0]["content"] + pages[1]["content"] == "汉" * 8000 + "尾"


def test_exact_boundary_and_escaped_page_are_not_shortened(tmp_path):
    from aiive.runtime.tool_output_guard import guard_tool_output
    from aiive.tools.workspace_files import read_page

    target = tmp_path / "boundary.txt"
    target.write_bytes(b"x" * 7998 + b"\r\n")
    page = read_page(target)
    assert page["total_chars"] == 8000 and page["content"].endswith("\r\n")
    target.write_bytes(b"\x01" * 16000)
    page = read_page(target, start_line=1, max_chars=16000)
    assert json.loads(guard_tool_output("read_file", {"result": page}).content)["result"] == page


def test_structured_patch_multi_file_and_exact_updates(tmp_path):
    from aiive.tools.workspace_files import ApplyPatchTool
    from tests.tool_helpers import invoke_test_tool

    (tmp_path / "edit.txt").write_bytes(b"one\r\ntwo\r\nthree")
    (tmp_path / "old.txt").write_bytes(b"old\n")
    patch = """*** Begin Patch
*** Add File: nested/new file.py
+value = 1
+
*** Update File: edit.txt
@@
-one
+first
@@
-three
+last
*** Delete File: old.txt
*** End Patch"""
    result = invoke_test_tool(ApplyPatchTool, patch, path=str(tmp_path))
    assert result["ok"] and len(result["paths"]) == 3, result
    assert (tmp_path / "nested/new file.py").read_text(encoding="utf-8") == "value = 1\n\n"
    assert (tmp_path / "edit.txt").read_bytes() == b"first\r\ntwo\r\nlast"
    assert not (tmp_path / "old.txt").exists()


@pytest.mark.parametrize("operation", [
    "*** Add File: ../escape.txt\n+bad", "*** Add File: old.txt\n+overwrite",
    "*** Update File: old.txt\n@@\n-duplicate\n+bad", "*** Update File: old.txt\n@@\n-missing\n+bad",
])
def test_structured_patch_rejects_unsafe_or_stale_input_before_writes(tmp_path, operation):
    from aiive.tools.workspace_files import ApplyPatchTool
    from tests.tool_helpers import invoke_test_tool

    path = tmp_path / "old.txt"
    path.write_bytes(b"duplicate\nduplicate\n")
    patch = f"*** Begin Patch\n*** Add File: new.txt\n+sample\n{operation}\n*** End Patch"
    with pytest.raises(ValueError):
        invoke_test_tool(ApplyPatchTool, patch, path=str(tmp_path))
    assert path.read_bytes() == b"duplicate\nduplicate\n"
    assert not (tmp_path / "new.txt").exists()


def _managed_repo(source, tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("Git required")
    _git(source, "init", "-b", "aiive/local-development")
    _git(source, "config", "user.email", "test@example.org")
    _git(source, "config", "user.name", "Test")
    _git(source, "config", "core.autocrlf", "false")
    _git(source, "add", ".")
    _git(source, "commit", "-m", "base")
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "development.json").write_text(json.dumps({"status": "aligned", "deployed": base}))
    monkeypatch.setenv("AIIVE_LOADED_SOURCE_COMMIT", base)
    monkeypatch.setenv("AIIVE_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(source))
    monkeypatch.setenv("AIIVE_MANAGED_SOURCE_BRANCH", "aiive/local-development")
    monkeypatch.setattr(settings, "aiive_data_dir", str(tmp_path / "data"))
    monkeypatch.setattr(settings, "aiive_development_reserve_gib", 0)
    return base


def test_managed_worker_uses_one_checkout_for_read_patch_and_shell(db_session, tmp_path, monkeypatch):
    from aiive.control.capability_broker import CapabilityBroker
    from aiive.task_runtime.context_engine import worker_environment
    from aiive.tools.registry import get_tool_registry

    if not resolve_bash() or not shutil.which("git"):
        pytest.skip("Bash and Git required")
    source, app = tmp_path / "source", tmp_path / "app"
    for folder, text in [(source, "development"), (app, "deployed")]:
        folder.mkdir()
        (folder / "probe.txt").write_bytes(f"{text}\n".encode())
    monkeypatch.chdir(app)
    base = _managed_repo(source, tmp_path, monkeypatch)
    ToolTrustPolicy.save(db_session, "full_trust", None)
    registry = get_tool_registry()
    runtime_info = worker_environment()
    assert runtime_info["cwd"] == runtime_info["shell_cwd"] == str(source)
    for name, key in [("list_files", "path"), ("search_files", "path"), ("apply_patch", "path"), ("run_shell", "cwd")]:
        tool = registry.get(name)
        assert CapabilityBroker.resolve_arguments(tool, {})[key] == str(source)
        assert CapabilityBroker.resolve_arguments(tool, {key: "."})[key] == str(source)
        assert CapabilityBroker.resolve_arguments(tool, {key: str(app)})[key] == str(app)

    thread = Thread(title="Managed checkout")
    db_session.add(thread)
    db_session.flush()
    task = TaskRepository(db_session).create_task(
        thread_id=thread.id, goal="Update development probe", enqueue=False,
        task_brief={"scope": {"capability_policy": "unified"}},
    )
    steps = [
        _call("read_file", path=str(source / "probe.txt")),
        _call("apply_patch", patch=f"*** Begin Patch\n*** Update File: {source / 'probe.txt'}\n"
              "@@\n-development\n+updated\n*** End Patch"),
        _call("run_shell", command='test "$PWD" = "$AIIVE_SOURCE_ROOT" && test "$PYTHONPATH" = "$PWD/backend" && grep -Fx updated probe.txt', cwd="."),
        _call("run_shell", command="grep -Fx updated probe.txt"),
        ("task_finish", {"summary": "Checked checkout."}),
    ]
    worker = TaskAgentExecutor(db_session, chat_model=ScriptedCodingModel(steps))
    result = PersistentTaskRuntime(db_session, agent_executor=worker).run(task.id)
    assert result["status"] == "succeeded", result
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence).all()
    assert [row.status for row in actions] == ["succeeded"] * 4
    assert _result(db_session, actions[0])["path"] == str(source / "probe.txt")
    from aiive.task_runtime.conversation import ConversationStore

    history = ConversationStore(TaskRepository(db_session), task).load()
    notes = [msg.content for msg in history if msg.type == "human" and "【工作区切换】" in msg.content]
    assert len(notes) == 1 and "probe.txt" in notes[0]
    assert any(msg.type == "tool" and "development" in msg.content for msg in history)
    workspace = task.task_state["development_workspace"]
    assert workspace["base"] == base and workspace["integrated"] != base
    assert not Path(workspace["path"]).exists()
    assert Path(_result(db_session, actions[1])["paths"][0]).is_relative_to(Path(workspace["path"]))
    assert (source / "probe.txt").read_bytes() == b"updated\n"
    assert (app / "probe.txt").read_bytes() == b"deployed\n"
    monkeypatch.delenv("AIIVE_MANAGED_SOURCE_BRANCH")
    assert CapabilityBroker.resolve_arguments(registry.get("list_files"), {})["path"] == str(app)


def test_patch_subprocesses_use_worker_environment(tmp_path, monkeypatch):
    from aiive.tools.workspace_files import ApplyPatchTool
    from tests.tool_helpers import invoke_test_tool

    monkeypatch.setenv("AIIVE_GITHUB_TOKEN", "fixture")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "http.extraHeader")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "fixture")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "safe.directory")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", str(tmp_path))
    calls = []
    run = subprocess.run

    def capture(argv, **kwargs):
        if argv[:2] == ["git", "apply"]:
            calls.append(kwargs["env"])
        return run(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", capture)
    result = invoke_test_tool(ApplyPatchTool, "*** Begin Patch\n*** Add File: new.txt\n+ok\n*** End Patch",
                              path=str(tmp_path))
    assert result["ok"] and len(calls) == 2
    for env in calls:
        assert "AIIVE_GITHUB_TOKEN" not in env
        assert env["GIT_CONFIG_COUNT"] == "1" and env["GIT_CONFIG_KEY_0"] == "safe.directory"
        assert env["GIT_CONFIG_VALUE_0"] == str(tmp_path)


def test_structured_patch_checks_root_and_reports_ambiguous_file(tmp_path):
    from aiive.tools.structured_patch import to_unified_diff

    file = tmp_path / "probe"
    file.write_bytes(b"a\nb\na\n")
    with pytest.raises(ValueError, match="outside patch directory"):
        to_unified_diff(tmp_path, f"*** Begin Patch\n*** Add File: {tmp_path.parent / 'probe'}\n+x\n*** End Patch")
    with pytest.raises(ValueError, match="unique file"):
        to_unified_diff(tmp_path, f"*** Begin Patch\n*** Delete File: {file}\n*** Delete File: probe\n*** End Patch")
    with pytest.raises(ValueError, match="probe: 2 matches at lines 1, 3"):
        to_unified_diff(tmp_path, "*** Begin Patch\n*** Update File: probe\n@@\n-a\n+x\n*** End Patch")
    assert file.read_bytes() == b"a\nb\na\n"


def test_write_file_create_only_never_replaces_existing_entry(tmp_path):
    from aiive.tools.workspace_files import WriteFileTool
    from tests.tool_helpers import invoke_test_tool

    target = tmp_path / "new" / "example.txt"
    args = {"path": str(target), "create_only": True}
    created = invoke_test_tool(WriteFileTool, content="first", **args)
    assert created["changed"] and target.read_text() == "first"
    conflict = invoke_test_tool(WriteFileTool, content="second", **args)
    assert conflict["error_type"] == "file_exists" and not conflict["changed"]
    assert target.read_text() == "first" and list(target.parent.iterdir()) == [target]


def test_exclusive_creation_preserves_dangling_link(tmp_path):
    from aiive.control.capability_broker import CapabilityBroker
    from aiive.tools.registry import get_tool_registry
    from aiive.tools.workspace_files import write_file

    link = tmp_path / "entry"
    destination = tmp_path / "absent"
    try:
        link.symlink_to(destination)
    except OSError:
        pytest.skip("Symlink creation unavailable")
    tool = get_tool_registry().get("write_file")
    assert tool is not None
    args = CapabilityBroker.resolve_arguments(tool, {"path": str(link), "content": "text", "create_only": True})
    assert write_file(**args)["error_type"] == "file_exists"
    assert link.is_symlink() and not destination.exists()


def test_edit_by_versioned_symbol_range_keeps_adjacent_bytes(tmp_path):
    from aiive.tools.workspace_files import EditFileTool, read_page
    from tests.tool_helpers import invoke_test_tool

    target = tmp_path / "example.py"
    header = b"\xef\xbb\xbfclass Handler:\r\n"
    suffix = b"    untouched = 1"
    target.write_bytes(header + b"    @staticmethod\r\n    def run():\r\n        pass\r\n" + suffix)
    page = read_page(target, symbol="Handler.run")
    selection = dict(path=str(target), start_line=page["start_line"], end_line=page["end_line"],
                     expected_sha256=page["sha256"])
    replacement = "    @staticmethod\n    def run():\n        return 1"
    edited = invoke_test_tool(EditFileTool, new_text=replacement, **selection)
    assert edited["changed"]
    assert target.read_bytes() == header + replacement.replace("\n", "\r\n").encode() + b"\r\n" + suffix
    stale = invoke_test_tool(EditFileTool, new_text="", **selection)
    assert stale["error_type"] == "edit_conflict"
    assert read_page(target)["sha256"] == edited["sha256"]
    selection["expected_sha256"] = edited["sha256"]
    invoke_test_tool(EditFileTool, new_text="", **selection)
    assert target.read_bytes() == header + suffix


def test_edit_requires_current_range_or_unique_text(tmp_path):
    from aiive.tools.workspace_files import EditFileTool, read_page
    from tests.tool_helpers import invoke_test_tool

    target = tmp_path / "file"
    target.write_bytes(b"x\r\ny\nx")
    args = dict(path=str(target), new_text="replacement")
    result = invoke_test_tool(EditFileTool, old_text="x", **args)
    assert result["match_lines"] == [1, 3]
    with pytest.raises(ValueError, match="expected_sha256"):
        invoke_test_tool(EditFileTool, start_line=1, end_line=1, **args)
    digest = read_page(target)["sha256"]
    with pytest.raises(ValueError, match="exceed"):
        invoke_test_tool(EditFileTool, start_line=2, end_line=5, expected_sha256=digest, **args)
    with pytest.raises(ValueError, match="never both"):
        invoke_test_tool(EditFileTool, start_line=2, end_line=2, old_text="y", expected_sha256=digest, **args)
    invoke_test_tool(EditFileTool, start_line=3, end_line=3, expected_sha256=digest, **args)
    assert target.read_bytes() == b"x\r\ny\nreplacement"


def test_overlapping_text_is_not_a_unique_edit(tmp_path):
    from aiive.tools.workspace_files import EditFileTool
    from tests.tool_helpers import invoke_test_tool

    target = tmp_path / "example"
    target.write_bytes(b"aaa\r\n")
    conflict = invoke_test_tool(EditFileTool, path=str(target), old_text="aa", new_text="b")
    assert conflict["matches"] == 2 and not conflict["ok"]
    assert target.read_bytes() == b"aaa\r\n"
    assert invoke_test_tool(EditFileTool, path=str(target), old_text="\n", new_text="!")["changed"]
    assert target.read_bytes() == b"aaa!"


def test_patch_accepts_ordered_class_and_method_anchors(tmp_path):
    from aiive.tools.workspace_files import ApplyPatchTool
    from tests.tool_helpers import invoke_test_tool

    target = tmp_path / "example.py"
    block = "    def run(self):\n        return 1\n"
    target.write_text("class A:\n" + block + "class B:\n" + block, encoding="utf-8")
    patch = """*** Begin Patch
*** Update File: example.py
@@ class B:
@@ def run(self):
-        return 1
+        return 2
*** End Patch"""
    result = invoke_test_tool(ApplyPatchTool, patch=patch, path=str(tmp_path))
    assert result["ok"] and result["changed"]
    assert target.read_text(encoding="utf-8") == "class A:\n" + block + "class B:\n" + block.replace("1", "2")


def test_stale_patch_identifies_first_differing_line(tmp_path):
    from aiive.tools.structured_patch import to_unified_diff

    target = tmp_path / "file"
    target.write_bytes(b"header\nanchor\nchanged\n")
    with pytest.raises(ValueError, match="starting at line 2 differs at line 3"):
        to_unified_diff(tmp_path, "*** Begin Patch\n*** Update File: file\n@@\n anchor\n-old\n+new\n*** End Patch")
    assert target.read_bytes() == b"header\nanchor\nchanged\n"


def test_managed_workspace_resume_inherit_and_conflict(db_session, tmp_path, monkeypatch):
    from aiive.task_runtime.development_workspace import DevelopmentRun, CheckoutUnavailable
    from aiive.selfdev.development import integrate, workspace_tree
    from aiive.selfdev.git_candidate import MergeConflict

    source = tmp_path / "checkout"
    source.mkdir()
    (source / "file").write_bytes(b"base\n")
    base = _managed_repo(source, tmp_path, monkeypatch)
    thread = Thread(title="Cumulative branch")
    db_session.add(thread)
    db_session.flush()

    def task():
        return TaskRepository(db_session).create_task(thread_id=thread.id, goal="Edit", enqueue=False)

    first, paused, next_task = task(), task(), task()
    writer = DevelopmentRun()
    writer.open(paused)
    older = paused.task_state["development_workspace"]
    (Path(older["path"]) / "file").write_bytes(b"paused\n")
    with pytest.raises(CheckoutUnavailable, match="writer_busy"):
        DevelopmentRun().open(first)
    writer.close()
    writer.open(first)
    current = first.task_state["development_workspace"]
    checkout = Path(current["path"])
    assert (checkout / "file").read_bytes() == b"base\n"
    (checkout / "file").write_bytes(b"first\n")
    assert (source / "file").read_bytes() == b"base\n"
    tree = workspace_tree(current)
    (checkout / "file").write_bytes(b"late change\n")
    with pytest.raises(ValueError, match="changes_after_publication"):
        integrate(current, first.id, tree)
    (checkout / "file").write_bytes(b"first\n")
    accepted = integrate(current, first.id, tree)
    writer.close()
    db_session.commit()
    db_session.expire_all()

    writer.open(next_task)
    new = next_task.task_state["development_workspace"]
    assert new["base"] == accepted["integrated"] != base
    assert new["deployed"] == base
    assert (Path(new["path"]) / "file").read_bytes() == b"first\n"
    writer.close()
    writer.open(paused)
    with pytest.raises(MergeConflict):
        integrate(older, paused.id)
    assert (Path(older["path"]) / "file").read_bytes() == b"paused\n"
    assert (source / "file").read_bytes() == b"first\n"
    writer.close()


def test_low_disk_defers_only_development_without_shared_write(db_session, tmp_path, monkeypatch):
    from tests.support import ScriptedWorkerAgent, worker_call

    source = tmp_path / "checkout"
    source.mkdir()
    (source / "file").write_bytes(b"base\n")
    _managed_repo(source, tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "aiive_development_reserve_gib", 1 + shutil.disk_usage(tmp_path).total // 1024**3)
    thread = Thread(title="Capacity")
    db_session.add(thread)
    db_session.flush()
    repo = TaskRepository(db_session)
    task = repo.create_task(thread_id=thread.id, goal="Edit", enqueue=False,
                            task_brief={"initial_input": {"selfdev": True}})
    agent = ScriptedWorkerAgent(worker_call("finish", {"summary": "Done"}))
    runtime = PersistentTaskRuntime(db_session, agent_executor=agent)
    result = runtime.run(task.id)
    assert result["status"] == "queued" and "disk_space_low" in result["waiting"]
    assert not agent.contexts and not task.task_state.get("development_workspace")
    chat = repo.create_task(thread_id=thread.id, goal="Summarize", enqueue=False)
    assert runtime.run(chat.id)["status"] == "succeeded"
    assert not chat.task_state.get("development_workspace")
    assert (source / "file").read_bytes() == b"base\n"


@pytest.mark.skipif(not resolve_bash(), reason="Bash required")
def test_ordinary_shell_and_files_share_scratch_across_resume_without_git(db_session, tmp_path, monkeypatch):
    from aiive.project_paths import task_scratch
    from tests.support import ScriptedWorkerAgent, worker_call

    source = tmp_path / "source"
    source.mkdir()
    (source / "probe.txt").write_text("source")
    (source / "AGENTS.md").write_text("project only")
    _managed_repo(source, tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "aiive_data_dir", str(source / ".data"))
    monkeypatch.setattr(settings, "aiive_development_reserve_gib", 1 + shutil.disk_usage(tmp_path).total // 1024**3)
    ToolTrustPolicy.save(db_session, "full_trust", None)
    thread = Thread(title="Scratch")
    db_session.add(thread)
    db_session.flush()
    repo = TaskRepository(db_session)
    task = repo.create_task(thread_id=thread.id, goal="Create temporary file", enqueue=False)
    other = repo.create_task(thread_id=thread.id, goal="Other", enqueue=False)
    folder = task_scratch(task)
    assert folder and not folder.exists() and folder != task_scratch(other)

    agent = ScriptedWorkerAgent(
        worker_call("run_shell", {"command": 'test -z "$AIIVE_SOURCE_ROOT$PYTHONPATH" && echo alpha > probe.txt'}),
        worker_call("ask_user", {"question": "Which replacement?"}),
        worker_call("edit_file", {"path": "probe.txt", "old_text": "alpha", "new_text": "beta"}),
        worker_call("run_shell", {"command": "grep -Fx beta probe.txt", "cwd": "."}),
        worker_call("finish", {"summary": "Done"}),
    )
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "blocked_user"
    assert (folder / "probe.txt").read_text().strip() == "alpha"
    repo.send_input(task.id, "beta")
    db_session.commit()
    db_session.expire_all()
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence).all()
    assert [row.status for row in actions] == ["succeeded"] * 3
    assert (folder / "probe.txt").read_text().strip() == "beta"
    assert (source / "probe.txt").read_text() == "source"
    assert not task.task_state.get("development_workspace") and not task.task_state.get("development_started")
    for messages in agent.contexts:
        state = json.loads(messages[-1].content)["current_state"]
        assert state["runtime"]["cwd"] == str(folder)
        assert "development" not in state["runtime"] and not state.get("project_guidance")


@pytest.mark.skipif(not resolve_bash(), reason="Bash required")
def test_first_checkout_preserves_relative_scratch_writes_in_same_decision(db_session, tmp_path, monkeypatch):
    from aiive.project_paths import task_scratch
    from tests.support import ScriptedWorkerAgent, worker_call

    source = tmp_path / "source"
    source.mkdir()
    (source / "probe.txt").write_bytes(b"base\n")
    _managed_repo(source, tmp_path, monkeypatch)
    ToolTrustPolicy.save(db_session, "full_trust", None)
    thread = Thread(title="Mixed batch")
    db_session.add(thread)
    db_session.flush()
    task = TaskRepository(db_session).create_task(thread_id=thread.id, goal="Inspect project", enqueue=False)
    folder = task_scratch(task)
    agent = ScriptedWorkerAgent([
        worker_call("run_shell", {"cwd": str(source), "command": 'test "$PWD" = "$AIIVE_SOURCE_ROOT" && grep -Fx base probe.txt'}),
        worker_call("write_file", {"path": "temp.txt", "content": "temporary", "create_only": True}),
    ], worker_call("finish", {"summary": "Done"}))
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    actions = db_session.query(AgentAction).filter_by(task_id=task.id).order_by(AgentAction.sequence).all()
    assert [row.status for row in actions] == ["succeeded"] * 2
    assert folder and (folder / "temp.txt").read_text() == "temporary"
    assert not (source / "temp.txt").exists()
    checkout = task.task_state["development_workspace"]["path"]
    assert checkout != str(source)
    assert json.loads(agent.contexts[1][-1].content)["current_state"]["runtime"]["cwd"] == checkout


def test_checkout_reuse_only_matches_latest_verified_reads(tmp_path, monkeypatch):
    import hashlib

    from langchain_core.messages import ToolMessage

    from aiive.task_runtime.development_workspace import matching_checkout_reads

    source = tmp_path / "source"
    tree = tmp_path / "tree"
    tree.mkdir()
    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(source))

    def read(path, content):
        result = {"path": str(path), "sha256": hashlib.sha256(content).hexdigest()}
        return ToolMessage(name="read_file", tool_call_id="read", content=json.dumps({"ok": True, "result": result}))

    for name in ("unchanged", "changed", "older", "outside"):
        (tree / name).write_bytes(b"same")
    messages = [
        read(source / "unchanged", b"same"),
        read(source / "unchanged", b"same"),
        read(source / "changed", b"different"),
        read(source / "missing", b"same"),
        read(source / "older", b"same"),
        read(source / "older", b"newer"),
        read(tmp_path / "outside", b"same"),
        ToolMessage(name="read_file", tool_call_id="failed", content='{"ok":false}'),
    ]
    assert matching_checkout_reads(messages, tree) == ["unchanged"]
