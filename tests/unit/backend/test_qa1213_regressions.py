"""Regression cases from the four production QA1213 tasks."""
import subprocess

import pytest

from aiive.core.message_time import AssistantPrefix
from aiive.project_paths import checkout_identity, slot_environment
from aiive.supervisor.slot_manager import SlotManager, tree_fingerprint
from aiive.tools.builtin_shell import RunShellTool
from aiive.tools.local_shell import resolve_bash
from aiive.tools.registry import get_tool_registry


def test_stream_and_final_stamp_filter_preserve_quoted_examples():
    stamp = "[time=2026-12-13T20:00:24.918374+08:00 zone=Asia/Shanghai source=assistant]"
    call = "call_00_9E6qN4H9oZXrOh5h2BgT1907 " + stamp.replace("assistant", "tool_call")
    timing = stamp.replace("assistant", "tool_result") + " " + stamp.replace("assistant", "tool_call")
    for text, expected in [(call, ""), (call + "\n" + call + "\n正文", "正文"),
                           (timing + "\n正文", "正文"), ("call_me()", "call_me()"),
                           ("引用 " + call, "引用 " + call), (call + " 示例", call + " 示例"),
                           (stamp + "\r\n正文", "正文"), ("引用 " + stamp, "引用 " + stamp),
                           ("[time=any]", "[time=any]"), ("[time=", "[time="),
                           ("[链接](https://example.com)", "[链接](https://example.com)"),
                           (stamp.replace("assistant", "user"), stamp.replace("assistant", "user"))]:
        assert AssistantPrefix().feed(text, final=True) == expected
        for boundary in range(len(text) + 1):
            prefix = AssistantPrefix()
            assert prefix.feed(text[:boundary]) + prefix.feed(text[boundary:]) + prefix.feed("", final=True) == expected


def test_shell_does_not_mask_earlier_failure(tmp_path):
    if not resolve_bash():
        pytest.skip("Bash is unavailable")
    shell = get_tool_registry().get("run_shell")
    assert isinstance(shell, RunShellTool)
    for command in ("(exit 128); echo success", "(exit 128) | cat; echo success"):
        result = shell._run(command, cwd=str(tmp_path))
        assert not result["ok"] and result["exit_code"] == 128 and "success" not in result["stdout"]
        assert shell._run(command, cwd=str(tmp_path), strict=False)["ok"]
    assert shell._run("false || echo expected", cwd=str(tmp_path))["ok"]


def test_bootstrap_pins_actual_checkout_and_running_snapshot(tmp_path, monkeypatch):
    source = tmp_path / "source"
    main = source / "backend" / "aiive" / "main.py"
    main.parent.mkdir(parents=True)
    main.write_text("# initial")
    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(source))
    assert checkout_identity(source)["state"] == "not_repository"
    for args in (["init"], ["add", "."], ["-c", "user.name=QA", "-c", "user.email=qa@example.invalid",
                                      "commit", "-m", "initial"]):
        subprocess.run(["git", *args], cwd=source, check=True)
    initial = checkout_identity(source)
    assert initial["state"] == "clean"
    for state in ("clean", "dirty"):
        slots = tmp_path / state / "slots"
        monkeypatch.setenv("AIIVE_RUNTIME_DIR", str(slots.parent / "runtime"))
        manager = SlotManager(base_dir=slots)
        manager.ensure_initialized(source)
        app = manager.active_app_root()
        env = slot_environment(app, manager.get_active_slot(), slots=slots, runtime=manager.runtime_dir)
        assert env["AIIVE_LOADED_SLOT_REVISION"] == tree_fingerprint(app)
        assert env["AIIVE_LOADED_SOURCE_COMMIT"] == (initial["head"] if state == "clean" else "")
        main.write_text("# edited")
        assert checkout_identity(source)["state"] == "dirty"
