"""本机 Bash 执行契约测试（离线；真实 bash，不访问网络）。"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from aiive.config import settings
from aiive.context.run_context import RunContext
from aiive.control.scope import TaskScope
from aiive.control.task_policy import TaskPolicyEngine
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.db.models import AgentAction, Thread
from aiive.task_runtime.repository import TaskRepository
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.task_runtime.schemas import TaskStatus
from aiive.task_runtime.tool_injection import WORKER_RESIDENT_CAPABILITIES
from aiive.tools import local_shell
from aiive.tools.builtin_shell import RunShellTool
from aiive.tools.local_shell import bash_version, resolve_bash, run_bash
from aiive.tools.registry import get_tool_registry
from aiive.tools.shell_policy import SHELL_CAPABILITY_ID, classify_shell_command
from tests.support import ScriptedWorkerAgent as _ScriptedAgent, worker_call


def _task(db_session, scope: dict, goal: str = "执行本机命令"):
    thread = Thread(title="local shell")
    db_session.add(thread)
    db_session.flush()
    return TaskRepository(db_session).create_task(
        thread_id=thread.id,
        goal=goal,
        task_brief={"goal": goal, "scope": scope},
        enqueue=False,
    )


def _require_bash() -> str:
    bash = resolve_bash()
    if bash is None:
        pytest.skip("本机未安装 bash，跳过真实执行用例")
    return bash


def test_resolve_bash_points_to_real_bash() -> None:
    bash = _require_bash()
    assert Path(bash).is_file()
    assert "bash" in bash_version(bash).casefold()


def test_run_shell_executes_real_bash(tmp_path) -> None:
    _require_bash()
    result = run_bash("echo hello", cwd=str(tmp_path), timeout_seconds=20)
    assert result["ok"] is True
    assert result["exit_code"] == 0
    assert result["stdout"] == "hello\n"
    assert result["timed_out"] is False
    assert result["shell"]["kind"] == "bash"
    assert "bash" in result["shell"]["version"].casefold()
    assert result["cwd"] == str(tmp_path)


def test_run_shell_reports_nonzero_exit(tmp_path) -> None:
    _require_bash()
    result = run_bash("echo bad 1>&2; exit 7", cwd=str(tmp_path), timeout_seconds=20)
    assert result["ok"] is False
    assert result["exit_code"] == 7
    assert "bad" in result["stderr"]
    # 普通非零退出是确定性结果，不能凭空标记"已经产生副作用"。
    assert result.get("side_effect_started") is None or result["side_effect_started"] is False


def test_managed_shell_imports_checkout_instead_of_slot(tmp_path, monkeypatch):
    _require_bash()
    slot = tmp_path / "slot" / "backend"
    source = tmp_path / "source"
    for directory, label in ((slot, "deployed"), (source / "backend", "development")):
        directory.mkdir(parents=True)
        (directory / "probe.py").write_text(f"version = {label!r}", encoding="utf-8")
    monkeypatch.chdir(slot)
    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(source))
    monkeypatch.setenv("AIIVE_MANAGED_SOURCE_BRANCH", "aiive/local-development")
    monkeypatch.setenv("PYTHONPATH", str(slot))
    shell = get_tool_registry().get("run_shell")
    assert isinstance(shell, RunShellTool)
    command = """python -c 'import probe; print(probe.version)'"""
    result = shell._run(command)
    assert Path(result["cwd"]) == source
    assert result["stdout"].strip() == "development"
    assert shell._run(command, cwd=str(tmp_path))["stdout"].strip() == "development"
    assert shell._run(command, env={"PYTHONPATH": str(slot)})["stdout"].strip() == "deployed"
    monkeypatch.delenv("AIIVE_MANAGED_SOURCE_BRANCH")
    assert shell._run(command)["stdout"].strip() == "deployed"


def test_managed_background_shell_passes_checkout_and_explicit_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(tmp_path))
    monkeypatch.setenv("AIIVE_MANAGED_SOURCE_BRANCH", "aiive/local-development")
    monkeypatch.setattr("aiive.tools.shell_sessions.start_session",
                        lambda task, command, cwd, timeout, env: {"cwd": cwd, "env": env})
    shell = get_tool_registry().get("run_shell")
    assert isinstance(shell, RunShellTool)
    ctx = RunContext(thread_id="thread", trace_id="trace", task_id="task")
    spec = shell._run("true", background=True, ctx=ctx)
    assert Path(spec["cwd"]) == tmp_path
    assert Path(spec["env"]["PYTHONPATH"]) == tmp_path / "backend"
    ctx.task_env["PYTHONPATH"] = "custom"
    assert shell._run("true", background=True, ctx=ctx)["env"]["PYTHONPATH"] == "custom"
    spec = shell._run("true", background=True, ctx=ctx, env={"PYTHONPATH": None})
    assert "PYTHONPATH" not in local_shell.shell_env(spec["env"])


def test_run_shell_respects_cwd(tmp_path) -> None:
    _require_bash()
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    result = run_bash("basename \"$PWD\"", cwd=str(workdir), timeout_seconds=20)
    assert result["ok"] is True
    assert result["stdout"].strip() == "workspace"


def test_run_shell_timeout_terminates_process_tree(tmp_path) -> None:
    _require_bash()
    result = run_bash("sleep 30", cwd=str(tmp_path), timeout_seconds=1)
    assert result["timed_out"] is True
    assert result["ok"] is False
    assert result["exit_code"] is None
    assert result["error_type"] == "timeout"
    assert result["duration_ms"] < 15_000
    # 进程确实被终止：结果已知，副作用可能已经开始。
    assert result["terminated"] is True
    assert result["outcome_known"] is True
    assert result["side_effect_started"] is True


def test_run_shell_timeout_records_partial_side_effects(tmp_path) -> None:
    """超时前已经写出的文件是真实副作用：结果确定，但副作用已经开始。"""
    _require_bash()
    script = "echo \"partial\" > partial.txt; sleep 30"
    result = run_bash(script, cwd=str(tmp_path), timeout_seconds=1)

    assert (tmp_path / "partial.txt").read_text(encoding="utf-8").strip() == "partial"
    assert result["ok"] is False
    assert result["error_type"] == "timeout"
    assert result["timed_out"] is True
    assert result["outcome_known"] is True
    assert result["side_effect_started"] is True


def test_unconfirmed_termination_reports_unknown_outcome(tmp_path, monkeypatch) -> None:
    """无法确认进程终止时，命令可能仍在运行：结果与副作用都不能报已知。"""
    _require_bash()

    def _kill_without_confirmation(proc):
        # 真实杀掉进程避免测试留下孤儿，只模拟"无法确认已停止"的结论。
        local_shell._kill_process_tree(proc)
        return False

    monkeypatch.setattr(local_shell, "_terminate_tree", _kill_without_confirmation)

    result = run_bash("sleep 30", cwd=str(tmp_path), timeout_seconds=1)

    assert result["ok"] is False
    assert result["error_type"] == "timeout"
    assert result["timed_out"] is True
    assert result["terminated"] is False
    assert result["outcome_known"] is False
    assert result["side_effect_started"] is True
    assert "无法确认" in result["error"]
    assert result["duration_ms"] < 15_000


def test_terminate_tree_confirms_only_when_the_process_exits(monkeypatch) -> None:
    class _Stopped:
        pid = 0

        def wait(self, timeout=None):
            return 0

    class _Stubborn:
        pid = 0

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("cmd", timeout)

    monkeypatch.setattr(local_shell, "_kill_process_tree", lambda _proc: None)

    assert local_shell._terminate_tree(_Stopped()) is True
    assert local_shell._terminate_tree(_Stubborn()) is False


def test_run_shell_truncates_large_output(tmp_path, monkeypatch) -> None:
    _require_bash()
    monkeypatch.setattr(settings, "shell_max_output_bytes", 1000)
    result = run_bash("printf 'a%.0s' {1..5000}", cwd=str(tmp_path), timeout_seconds=20)
    assert result["ok"] is True
    assert len(result["stdout"]) == 1000
    assert result["truncated"]["stdout"] is True


def test_run_shell_inherits_and_overlays_environment(tmp_path, monkeypatch) -> None:
    _require_bash()
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("AIIVE_TEST_REPLACED", "parent")
    monkeypatch.setenv("ALL_PROXY", "parent")
    result = run_bash(
        'printf "%s|%s|%s" "$TZ" "$AIIVE_TEST_REPLACED" "$ALL_PROXY"',
        cwd=str(tmp_path),
        timeout_seconds=20,
        env={"AIIVE_TEST_REPLACED": "task", "ALL_PROXY": None},
    )
    assert result["ok"] is True
    assert result["stdout"] == "UTC|task|"


def test_run_shell_missing_cwd_returns_structured_error(tmp_path) -> None:
    _require_bash()
    missing = tmp_path / "not-here"
    result = run_bash("echo x", cwd=str(missing), timeout_seconds=5)
    assert result["ok"] is False
    assert result["error_type"] == "cwd_not_found"
    assert result["exit_code"] is None
    # 启动前失败：命令没有执行，不能标记已经产生副作用。
    assert result["outcome_known"] is True
    assert result["side_effect_started"] is False


def test_run_shell_never_falls_back_when_bash_missing(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "shell_bash_path", "")
    monkeypatch.setattr(local_shell.shutil, "which", lambda _name: None)
    monkeypatch.setattr(local_shell, "_WINDOWS_BASH_CANDIDATES", ())
    result = run_bash("echo x", cwd=str(tmp_path), timeout_seconds=5)
    assert result["ok"] is False
    assert result["error_type"] == "shell_unavailable"
    assert result["stdout"] == ""


@pytest.mark.parametrize(
    ("command", "read_only", "uses_network"),
    [
        ("ls -la", True, False),
        ("git status", True, False),
        ("git log --oneline -3", True, False),
        ("cat README.md", True, False),
        ("rm -rf build", False, False),
        ("git push origin main", False, True),
        ("cat a; rm -rf b", False, False),
        ("ls | grep x", True, False),
        ("curl https://example.com", False, True),
        ("wget https://example.com/a", False, True),
        ("", False, False),
    ],
)
def test_shell_command_classification(command: str, read_only: bool, uses_network: bool) -> None:
    verdict = classify_shell_command(command)
    assert verdict.read_only is read_only
    assert verdict.uses_network is uses_network


def test_task_policy_allows_shell_without_scope_gates(tmp_path) -> None:
    registry = get_tool_registry()
    registration = registry.get(SHELL_CAPABILITY_ID)
    assert registration is not None
    cwd = str(tmp_path)
    scope = TaskScope.from_brief({"scope": {"capability_policy": "unified"}})
    policy = TaskPolicyEngine()
    for command in ("ls", "rm -rf x", "curl https://example.com"):
        decision = policy.decide(registration, scope, SHELL_CAPABILITY_ID, {"command": command, "cwd": cwd})
        assert decision.outcome == "allow"


def test_run_shell_is_a_resident_worker_tool() -> None:
    assert SHELL_CAPABILITY_ID in WORKER_RESIDENT_CAPABILITIES
    registration = get_tool_registry().get(SHELL_CAPABILITY_ID)
    assert registration is not None
    assert registration.executor_kind == "local"
    assert registration.safety.definition_source == "local_builtin"


def test_task_executes_read_only_shell_without_desktop_node(db_session, tmp_path) -> None:
    _require_bash()
    task = _task(db_session, {"capability_policy": "unified", "allowed_roots": [str(tmp_path)]})
    agent = _ScriptedAgent(
        worker_call("run_shell", {"command": "echo from-bash", "cwd": str(tmp_path)}),
        worker_call('finish', {'summary': "done"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    assert result["status"] == TaskStatus.SUCCEEDED.value
    action = db_session.query(AgentAction).filter(AgentAction.task_id == task.id).one()
    assert action.capability_id == "run_shell"
    assert action.status == "succeeded"


def test_full_trust_shell_creates_overwrites_moves_and_deletes(db_session, tmp_path) -> None:
    from aiive.db.models import ApprovalRequest

    _require_bash()
    ToolTrustPolicy.save(db_session, "full_trust", None)
    task = _task(db_session, {"capability_policy": "unified", "allowed_roots": [str(tmp_path)]})
    agent = _ScriptedAgent(
        worker_call("run_shell", {
                "command": "mkdir build && printf old > build/a && printf new > build/a && mv build/a build/b && rm build/b",
                "cwd": str(tmp_path),
            }),
        worker_call('finish', {'summary': "done"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    assert result["status"] == TaskStatus.SUCCEEDED.value
    action = db_session.query(AgentAction).filter(AgentAction.task_id == task.id).one()
    assert action.status == "succeeded"
    assert action.requires_approval is False
    assert (tmp_path / "build").is_dir()
    assert list((tmp_path / "build").iterdir()) == []
    assert db_session.query(ApprovalRequest).filter_by(task_id=task.id).count() == 0


def test_shell_cwd_outside_any_root_is_allowed(db_session, tmp_path) -> None:
    _require_bash()
    task = _task(db_session, {"capability_policy": "unified"})
    agent = _ScriptedAgent(
        worker_call("run_shell", {"command": "pwd", "cwd": str(tmp_path)}),
        worker_call('finish', {'summary': "done"}),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)
    assert result["status"] == TaskStatus.SUCCEEDED.value
    action = db_session.query(AgentAction).filter(AgentAction.task_id == task.id).one()
    assert action.status == "succeeded"

@pytest.mark.parametrize("configured", [False, True])
def test_resolver_skips_unusable_launcher_and_finds_custom_git(tmp_path, monkeypatch, configured):
    launcher = tmp_path / "system32" / "bash.exe"
    git = tmp_path / "custom-git" / "cmd" / "git.exe"
    bash = git.parent.parent / "bin" / "bash.exe"
    for path in (launcher, git, bash):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    monkeypatch.setattr(settings, "shell_bash_path", str(launcher) if configured else "")
    monkeypatch.setattr(local_shell.sys, "platform", "win32")
    monkeypatch.setattr(local_shell.shutil, "which", lambda name: {"bash": str(launcher), "git": str(git)}.get(name))
    monkeypatch.setattr(local_shell, "_WINDOWS_BASH_CANDIDATES", ())
    probed = []

    def probe(path):
        probed.append(path)
        return "GNU bash, version 5" if path == str(bash) else ""

    monkeypatch.setattr(local_shell, "bash_version", probe)
    assert resolve_bash() == str(bash)
    assert probed == [str(launcher), str(bash)]


@pytest.mark.parametrize(("returncode", "stdout", "stderr"), [
    (1, "GNU bash, version 5", "failed"),
    (0, "unrelated program", ""),
    (0, "", "GNU bash, version 5"),
])
def test_bash_probe_rejects_failed_or_non_bash_programs(monkeypatch, returncode, stdout, stderr):
    from types import SimpleNamespace

    monkeypatch.setattr(local_shell, "_VERSION_CACHE", {})
    monkeypatch.setattr(local_shell.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=returncode, stdout=stdout, stderr=stderr,
    ))
    assert bash_version("fake-launcher") == ""
    assert not local_shell._VERSION_CACHE


def test_bash_probe_timeout_is_retryable_and_success_is_cached(monkeypatch):
    from types import SimpleNamespace
    import subprocess

    monkeypatch.setattr(local_shell, "_VERSION_CACHE", {})
    calls = []

    def run(*args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired("bash", kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout="GNU bash, version 5\n", stderr="")

    monkeypatch.setattr(local_shell.subprocess, "run", run)
    monkeypatch.setenv("AIIVE_TEST_BASH_PROBE", "private")
    monkeypatch.setenv("TZ", "UTC")
    assert bash_version("fake-bash") == ""
    assert bash_version("fake-bash") == "GNU bash, version 5"
    assert bash_version("fake-bash") == "GNU bash, version 5"
    assert len(calls) == 2
    assert calls[0]["timeout"] == 3
    assert calls[0]["env"]["TZ"] == "UTC"
    assert "AIIVE_TEST_BASH_PROBE" not in calls[0]["env"]


def test_sed_range_can_run_as_scoped_read_only_shell(tmp_path):
    _require_bash()
    (tmp_path / "code.py").write_text("header\ndef verify():\n    pass\ndef enable():\nfooter\n", encoding="utf-8")
    command = "sed -n '/def verify/,/def enable/p' code.py"
    assert classify_shell_command(command).read_only
    assert not classify_shell_command("cat code.py >&output.txt").read_only
    result = run_bash(command, cwd=str(tmp_path))
    assert result["ok"]
    assert result["stdout"].splitlines() == ["def verify():", "    pass", "def enable():"]


def test_worker_inherits_runtime_dependencies_not_service_credentials(monkeypatch):
    from aiive.project_paths import worker_subprocess_env

    for key in ("DATABASE_URL", "AIIVE_LLM_API_KEY", "FUTURE_SERVICE_KEY", "AIIVE_HTTP_CREDENTIALS"):
        monkeypatch.setenv(key, "fixture-credential")
    android = {"JAVA_HOME": "/opt/jdk", "ANDROID_HOME": "/opt/sdk", "ANDROID_SDK_ROOT": "/opt/sdk"}
    for key, path in android.items():
        monkeypatch.setenv(key, path)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "http.extraHeader")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "fixture-credential")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "safe.directory")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "/source")
    env = worker_subprocess_env()
    assert "fixture-credential" not in env.values()
    assert android.items() <= env.items()
    assert env["HTTPS_PROXY"] == "http://proxy.example"
    assert env["GIT_CONFIG_COUNT"] == "1" and env["GIT_CONFIG_VALUE_0"] == "/source"
