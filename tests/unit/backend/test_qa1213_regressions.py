"""Regression cases from the four production QA1213 tasks."""
import json
import subprocess

import pytest
from langchain_core.messages import ToolMessage

from aiive.core.message_time import AssistantPrefix
from aiive.project_paths import checkout_identity, slot_environment
from aiive.supervisor.slot_manager import SlotManager, tree_fingerprint
from aiive.task_runtime.compaction import clear_tool_results
from aiive.tools.builtin_shell import RunShellTool
from aiive.tools.local_shell import resolve_bash
from aiive.tools.registry import get_tool_registry


def test_stream_and_final_stamp_filter_preserve_quoted_examples():
    stamp = "[time=2026-12-13T20:00:24.918374+08:00 zone=Asia/Shanghai source=assistant]"
    for text, expected in [(stamp + "\r\n正文", "正文"), ("引用 " + stamp, "引用 " + stamp),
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


def test_early_shell_projection_is_reversible_and_bounded():
    messages = [
        ToolMessage(name="run_shell", tool_call_id=str(i), content=json.dumps({
            "evidence_id": str(i), "exit_code": 0, "output_artifacts": {"stdout": {"artifact_id": str(i)}},
            "summary": json.dumps({"result": {"stdout": "x" * 2000}}),
        })) for i in range(64)
    ]
    messages[0].status = "error"
    projected = clear_tool_results(messages, shell_only=True)
    assert projected[0] is messages[0] and projected[-8:] == messages[-8:]
    assert len(str(projected)) < len(str(messages)) / 2
    assert json.loads(projected[1].content)["output_artifacts"]["stdout"]["artifact_id"] == "1"
    assert "cleared" not in messages[1].content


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
