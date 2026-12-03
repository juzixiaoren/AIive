"""本机 Bash 执行契约测试（离线；真实 bash，不访问网络）。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from aiive.config import settings
from aiive.control.scope import TaskScope
from aiive.control.task_policy import TaskPolicyEngine
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.db.models import AgentAction, Thread
from aiive.task_runtime.agent_executor import AgentDecision
from aiive.task_runtime.repository import TaskRepository
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.task_runtime.schemas import ActionProposal, TaskStatus
from aiive.task_runtime.tool_injection import WORKER_RESIDENT_CAPABILITIES
from aiive.tools import local_shell
from aiive.tools.local_shell import bash_version, resolve_bash, run_bash
from aiive.tools.registry import get_tool_registry
from aiive.tools.shell_policy import SHELL_CAPABILITY_ID, classify_shell_command


class _ScriptedAgent:
    def __init__(self, *proposals: ActionProposal) -> None:
        self.proposals = list(proposals)

    def decide(self, task, capabilities):
        return AgentDecision(
            proposal=self.proposals.pop(0),
            model="fake-task-model",
            token_usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            input_snapshot={"task_id": task.id},
            prompt_refs=["task_runtime.worker_system@test"],
        )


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
    monkeypatch.setenv("AIIVE_TEST_INHERITED", "parent")
    monkeypatch.setenv("AIIVE_TEST_REPLACED", "parent")
    monkeypatch.setenv("AIIVE_TEST_REMOVED", "parent")
    result = run_bash(
        'printf "%s|%s|%s" "$AIIVE_TEST_INHERITED" "$AIIVE_TEST_REPLACED" "$AIIVE_TEST_REMOVED"',
        cwd=str(tmp_path),
        timeout_seconds=20,
        env={"AIIVE_TEST_REPLACED": "task", "AIIVE_TEST_REMOVED": None},
    )
    assert result["ok"] is True
    assert result["stdout"] == "parent|task|"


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


def test_task_policy_requires_approval_for_scoped_file_mutations(tmp_path) -> None:
    registry = get_tool_registry()
    registration = registry.get(SHELL_CAPABILITY_ID)
    assert registration is not None
    cwd = str(tmp_path)
    scope = TaskScope.from_brief({"scope": {"capability_policy": "unified", "allowed_roots": [cwd]}})
    policy = TaskPolicyEngine()
    read_only = policy.decide(registration, scope, SHELL_CAPABILITY_ID, {"command": "ls", "cwd": cwd})
    assert read_only.outcome == "allow"
    write = policy.decide(registration, scope, SHELL_CAPABILITY_ID, {"command": "rm -rf x", "cwd": cwd})
    assert write.outcome == "approval"
    network = policy.decide(
        registration, scope, SHELL_CAPABILITY_ID, {"command": "curl https://example.com", "cwd": cwd},
    )
    assert network.outcome == "block"
    assert network.reason == "network_access_not_in_task_scope"


def test_desktop_windows_shell_flags_and_paths_use_the_desktop_scope() -> None:
    from aiive.tools.shell_policy import shell_path_violations

    root = "C:\\Project"
    assert shell_path_violations(
        "del /q .\\old.txt", cwd=root, allowed_roots=[root], remote=True,
    ) == ([], False)
    assert shell_path_violations(
        "move .\\old.txt ..\\other.txt", cwd=root, allowed_roots=[root], remote=True,
    ) == (["..\\other.txt"], False)


def test_run_shell_is_discovered_on_demand() -> None:
    assert SHELL_CAPABILITY_ID not in WORKER_RESIDENT_CAPABILITIES
    registration = get_tool_registry().get(SHELL_CAPABILITY_ID)
    assert registration is not None
    assert registration.executor_kind == "local"
    assert registration.safety.definition_source == "local_builtin"


def test_task_executes_read_only_shell_without_desktop_node(db_session, tmp_path) -> None:
    _require_bash()
    task = _task(db_session, {"capability_policy": "unified", "allowed_roots": [str(tmp_path)]})
    agent = _ScriptedAgent(
        ActionProposal(
            decision="action",
            capability_id="run_shell",
            arguments={"command": "echo from-bash", "cwd": str(tmp_path)},
        ),
        ActionProposal(decision="finish", summary="done"),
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
        ActionProposal(
            decision="action", capability_id="run_shell",
            arguments={
                "command": "mkdir build && printf old > build/a && printf new > build/a && mv build/a build/b && rm build/b",
                "cwd": str(tmp_path),
            },
        ),
        ActionProposal(decision="finish", summary="done"),
    )
    result = PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    assert result["status"] == TaskStatus.SUCCEEDED.value
    action = db_session.query(AgentAction).filter(AgentAction.task_id == task.id).one()
    assert action.status == "succeeded"
    assert action.requires_approval is False
    assert (tmp_path / "build").is_dir()
    assert list((tmp_path / "build").iterdir()) == []
    assert db_session.query(ApprovalRequest).filter_by(task_id=task.id).count() == 0


def test_shell_cwd_outside_allowed_roots_is_blocked(db_session, tmp_path) -> None:
    _require_bash()
    outside = "C:/" if sys.platform.startswith("win") else "/"
    task = _task(db_session, {"capability_policy": "unified", "allowed_roots": [str(tmp_path)]})
    agent = _ScriptedAgent(
        ActionProposal(
            decision="action",
            capability_id="run_shell",
            arguments={"command": "ls", "cwd": outside},
        ),
        ActionProposal(decision="finish", summary="blocked"),
    )
    PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)

    action = db_session.query(AgentAction).filter(AgentAction.task_id == task.id).one()
    assert action.status == "failed"
    assert "path_outside_task_scope:cwd" in (action.error_message or "")

def _outside_path() -> str:
    return "C:/Windows/win.ini" if sys.platform.startswith("win") else "/etc/passwd"


def test_shell_path_violations_detects_escape_and_dynamic(tmp_path) -> None:
    from aiive.tools.shell_policy import shell_path_violations

    roots = [str(tmp_path)]
    assert shell_path_violations("ls -la", cwd=str(tmp_path), allowed_roots=roots) == ([], False)
    assert shell_path_violations("cat sub/a.txt", cwd=str(tmp_path), allowed_roots=roots) == ([], False)
    violations, dynamic = shell_path_violations("cat ../secret", cwd=str(tmp_path), allowed_roots=roots)
    assert violations == ["../secret"] and dynamic is False
    violations, _ = shell_path_violations(
        f"cat {_outside_path()}", cwd=str(tmp_path), allowed_roots=roots,
    )
    assert violations == [_outside_path()]
    violations, dynamic = shell_path_violations(
        'cat "$HOME"/.ssh/id_rsa', cwd=str(tmp_path), allowed_roots=roots,
    )
    assert violations == [] and dynamic is True


def test_read_only_command_with_out_of_scope_path_is_blocked() -> None:
    registration = get_tool_registry().get(SHELL_CAPABILITY_ID)
    assert registration is not None
    scope = TaskScope.from_brief(
        {"scope": {"capability_policy": "unified", "allowed_roots": ["/tmp/work"]}},
    )
    policy = TaskPolicyEngine()
    decision = policy.decide(
        registration, scope, SHELL_CAPABILITY_ID,
        {"command": f"cat {_outside_path()}", "cwd": "/tmp/work"},
    )
    assert decision.outcome == "block"
    assert decision.reason.startswith("shell_path_outside_task_scope:")

    traversal = policy.decide(
        registration, scope, SHELL_CAPABILITY_ID, {"command": "cat ../secret", "cwd": "/tmp/work"},
    )
    assert traversal.outcome == "block"


def test_dynamic_path_in_read_only_command_requires_approval() -> None:
    registration = get_tool_registry().get(SHELL_CAPABILITY_ID)
    assert registration is not None
    scope = TaskScope.from_brief(
        {"scope": {"capability_policy": "unified", "allowed_roots": ["/tmp/work"]}},
    )
    decision = TaskPolicyEngine().decide(
        registration, scope, SHELL_CAPABILITY_ID,
        {"command": 'cat "$HOME"/.ssh/id_rsa', "cwd": "/tmp/work"},
    )
    assert decision.outcome == "approval"
    assert decision.reason == "shell_dynamic_path_requires_approval"


def test_shell_scope_missing_roots_is_blocked() -> None:
    registration = get_tool_registry().get(SHELL_CAPABILITY_ID)
    assert registration is not None
    scope = TaskScope.from_brief({"scope": {"capability_policy": "unified"}})
    decision = TaskPolicyEngine().decide(
        registration, scope, SHELL_CAPABILITY_ID, {"command": "ls", "cwd": "/tmp/work"},
    )
    assert decision.outcome == "block"
    assert "path_scope_missing:cwd" in decision.reason


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="MSYS 路径还原只在 Windows 生效")
def test_msys_style_path_inside_root_is_not_a_violation() -> None:
    from aiive.tools.shell_policy import shell_path_violations

    assert shell_path_violations(
        "ls /c/Windows", cwd="C:/Windows", allowed_roots=["C:/Windows"],
    ) == ([], False)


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
    monkeypatch.setenv("AIIVE_TEST_BASH_PROBE", "inherited")
    assert bash_version("fake-bash") == ""
    assert bash_version("fake-bash") == "GNU bash, version 5"
    assert bash_version("fake-bash") == "GNU bash, version 5"
    assert len(calls) == 2
    assert calls[0]["timeout"] == 3
    assert calls[0]["env"]["AIIVE_TEST_BASH_PROBE"] == "inherited"


def test_null_redirection_and_multiple_authorized_directories(tmp_path):
    from aiive.tools.shell_policy import scoped_shell_cwd, shell_path_violations

    workspace, shared = tmp_path / "workspace", tmp_path / "shared data"
    workspace.mkdir()
    shared.mkdir()
    roots = (str(workspace), str(shared))
    assert scoped_shell_cwd(str(workspace), str(shared), roots) == str(shared)
    assert classify_shell_command("npm ci --no-audit --no-fund && npm run build").uses_network
    assert not classify_shell_command("npm run build").uses_network
    assert shell_path_violations("npm install xxx > /dev/null 2>&1", cwd=str(workspace), allowed_roots=roots) == ([], False)
    assert not shell_path_violations(f'cat "{shared.as_posix()}/file"', cwd=str(workspace), allowed_roots=roots)[0]
    assert shell_path_violations("cat /etc/passwd | cat > /dev/null", cwd="/work", allowed_roots=["/work"], remote=True)[0]
    assert shell_path_violations("echo x > /dev/random", cwd="/work", allowed_roots=["/work"], remote=True)[0]
    assert not shell_path_violations("echo test > NUL", cwd="C:/Work", allowed_roots=["C:/Work"], remote=True)[0]
    with pytest.raises(ValueError):
        scoped_shell_cwd(str(workspace), str(tmp_path), roots)

@pytest.mark.parametrize(
    ("command", "violations", "opaque"),
    [
        ("sed -n '/def verify/,/def enable/p' code.py", [], False),
        ("grep -n '/etc/passwd' code.py", [], False),
        ("rg -e '/etc/passwd' --glob '*.py' .", [], False),
        ("awk '{print $1}' code.py", [], True),
        ("awk -F / -v sep=/ '{print $1}' code.py setting=/etc/passwd", [], True),
        ("curl 'https://example.com/a?q=/etc/passwd'", [], False),
        ("curl --output=../secret https://example.com", ["../secret"], False),
        ("curl -w @/etc/passwd https://example.com", ["/etc/passwd"], False),
        ("npm install @scope/weather@1.0.0", [], False),
        ("npm --prefix=../outside ci", ["../outside"], False),
        ("npm install file:../ outside", ["../"], False),
        ("python -c 'print(\x22/etc/passwd\x22)'", [], True),
        ("node --eval 'console.log(\x22../secret\x22)'", [], True),
        ("git -C ../private status", ["../private"], False),
        ("git grep -n '/etc/passwd' -- code.py", [], False),
        ("cat code.py > /dev/null 2>&1", [], False),
        ("cat /dev/null", [], False),
        ("cat /dev/random", ["/dev/random"], False),
        ("grep -f /etc/passwd code.py", ["/etc/passwd"], False),
        ("cat ../secret", ["../secret"], False),
        ("cat '/etc/passwd'", ["/etc/passwd"], False),
    ],
)
def test_shell_operands_follow_command_semantics(command, violations, opaque):
    from aiive.tools.shell_policy import shell_path_violations

    assert shell_path_violations(command, cwd="/work", allowed_roots=["/work"], remote=True) == (violations, opaque)


def test_sed_range_can_run_as_scoped_read_only_shell(tmp_path):
    _require_bash()
    (tmp_path / "code.py").write_text("header\ndef verify():\n    pass\ndef enable():\nfooter\n", encoding="utf-8")
    command = "sed -n '/def verify/,/def enable/p' code.py"
    assert classify_shell_command(command).read_only
    assert not classify_shell_command("cat code.py >&output.txt").read_only
    result = run_bash(command, cwd=str(tmp_path))
    assert result["ok"]
    assert result["stdout"].splitlines() == ["def verify():", "    pass", "def enable():"]
