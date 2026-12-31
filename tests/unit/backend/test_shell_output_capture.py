"""Bash 输出流式落盘：完整性、容量上限、续读位置与降级路径（离线，真实 bash）。"""
from __future__ import annotations

from tests.tool_helpers import invoke_test_tool, tool_method

import json
from pathlib import Path

import pytest

from aiive.config import settings
from aiive.runtime.tool_output_guard import guard_tool_output
from aiive.runtime.tool_output_store import is_managed_path
from aiive.tools import local_shell
from aiive.tools.builtin_files import ReadTextFileTool as handle_read_text_file
from aiive.tools.local_shell import resolve_bash, run_bash


@pytest.fixture()
def output_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "shell_output_preview_chars", 8000)
    target = tmp_path / "tool_outputs"
    target.mkdir()
    monkeypatch.setattr(settings, "tool_output_dir", str(target))
    return target


def _require_bash() -> None:
    if resolve_bash() is None:
        pytest.skip("本机未安装 bash，跳过真实执行用例")


def _log_text(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


# 1. 大输出完整落盘：内存只留预览，日志行数与总字节数精确
def test_large_output_streams_complete_content_to_log(output_dir, tmp_path) -> None:
    _require_bash()
    result = run_bash("seq 1 4000", cwd=str(tmp_path), timeout_seconds=60)
    assert result["ok"] is True
    log_path = result["stdout_log"]
    assert log_path and is_managed_path(log_path)
    text = _log_text(log_path)
    assert text.count("\n") == 4000
    assert result["stdout_bytes"] == len(text.encode("utf-8"))
    assert result["capture_truncated"]["stdout"] is False
    assert result["truncated"]["stdout"] is True
    # 内存里只有预览：等于日志前缀，且不超过配置的预览长度
    assert result["stdout"] == text[: len(result["stdout"])]
    assert len(result["stdout"]) == min(
        settings.shell_output_preview_chars, settings.shell_max_output_bytes,
    )


# 2. 预览位置可用现有分页工具续读，且不重复读取已看过的内容
@pytest.mark.parametrize("preview_chars", [2000, 8000])
def test_preview_position_continues_with_read_text_file(output_dir, tmp_path, monkeypatch, preview_chars) -> None:
    _require_bash()
    monkeypatch.setattr(settings, "shell_output_preview_chars", preview_chars)
    result = run_bash("seq 1 4000", cwd=str(tmp_path), timeout_seconds=60)
    log_path = result["stdout_log"]
    page = invoke_test_tool(handle_read_text_file,
        log_path,
        offset=result["stdout_next_offset"],
        limit=50,
        max_chars=1000,
        char_offset=result["stdout_next_char_offset"],
    )
    assert page["ok"] is True
    assert page["content"]
    # 续读页从预览结束的位置接着读：预览尾段 + 本页内容 = 日志中的连续片段
    preview = result["stdout"]
    assert _log_text(log_path).startswith(preview + page["content"])
    assert page["line_range"][0] == result["stdout_next_offset"]


# 3. 日志容量上限：停止写盘并标记 capture_truncated，但仍报告真实总字节数
def test_log_capacity_marks_capture_truncated(output_dir, tmp_path, monkeypatch) -> None:
    _require_bash()
    monkeypatch.setattr(settings, "shell_max_log_bytes", 4096)
    result = run_bash("seq 1 5000", cwd=str(tmp_path), timeout_seconds=60)
    log_path = result["stdout_log"]
    assert log_path
    assert Path(log_path).stat().st_size <= 4096
    assert result["capture_truncated"]["stdout"] is True
    assert result["stdout_bytes"] > 4096


# 4. 日志不可用：退化为有界内存预览，明确标记 log_error，不丢结构化字段
def test_log_unavailable_degrades_to_bounded_memory(output_dir, tmp_path, monkeypatch) -> None:
    _require_bash()
    def _boom(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(local_shell, "StreamingLog", _boom)
    monkeypatch.setattr(settings, "shell_max_output_bytes", 4096)
    result = run_bash("seq 1 3000", cwd=str(tmp_path), timeout_seconds=60)
    assert result["ok"] is True
    assert result["stdout_log"] == ""
    assert result["log_error"] == "log_write_failed"
    assert result["stdout"].startswith("1\n2\n3")
    assert result["stdout_bytes"] > len(result["stdout"].encode("utf-8"))
    assert result["capture_truncated"]["stdout"] is True


# 5. stdout / stderr 同时大输出：两路都完整落盘，不发生管道阻塞
def test_stdout_and_stderr_both_streamed(output_dir, tmp_path) -> None:
    _require_bash()
    command = "for i in $(seq 1 2000); do echo out-$i; echo err-$i 1>&2; done"
    result = run_bash(command, cwd=str(tmp_path), timeout_seconds=60)
    assert result["ok"] is True
    assert result["stdout_bytes"] == result["stderr_bytes"]
    assert _log_text(result["stdout_log"]).count("\n") == 2000
    assert _log_text(result["stderr_log"]).count("\n") == 2000


# 6. 超时：已产生的输出不丢（内容在预览范围内时不留日志文件）
def test_timeout_keeps_partial_output(output_dir, tmp_path) -> None:
    _require_bash()
    result = run_bash("echo before-timeout; sleep 30", cwd=str(tmp_path), timeout_seconds=1)
    assert result["timed_out"] is True
    assert result["error_type"] == "timeout"
    assert "before-timeout" in result["stdout"]
    assert result["stdout_log"] == ""
    assert result["truncated"]["stdout"] is False


def test_guard_preserves_native_streamed_page_without_second_write(output_dir, tmp_path) -> None:
    _require_bash()
    result = run_bash("seq 1 4000", cwd=str(tmp_path), timeout_seconds=60)
    before = {item.name for item in output_dir.iterdir()}
    guarded = guard_tool_output("run_shell", result)
    assert {item.name for item in output_dir.iterdir()} == before
    assert json.loads(guarded.content) == result and not guarded.truncated
    assert result["stdout_log"] and result["truncated"]["stdout"]
    assert result["stdout_next_byte_offset"] == len(result["stdout"].encode())


# 9. 小输出不留日志文件，也不改变回填行为
def test_small_output_stays_inline(output_dir, tmp_path) -> None:
    _require_bash()
    result = run_bash("echo hi", cwd=str(tmp_path), timeout_seconds=20)
    assert result["stdout"] == "hi\n"
    assert result["truncated"]["stdout"] is False
    assert result["stdout_log"] == ""
    assert list(output_dir.iterdir()) == []
    guarded = guard_tool_output("run_shell", result)
    assert guarded.truncated is False
    assert json.loads(guarded.content)["stdout"] == "hi\n"


def test_multibyte_output_fits_preview_without_log(output_dir):
    text = "读取" * 3500
    capture = local_shell._Capture("run_shell_stdout", max_bytes=65536, memory_limit=65536)
    capture.write(text.encode())
    assert capture.close(capture.prefix(8000)) == text
    assert not capture.path


def test_short_foreground_never_opens_a_log(output_dir, tmp_path, monkeypatch):
    _require_bash()
    monkeypatch.setattr(local_shell, "StreamingLog", lambda *a, **kw: pytest.fail("unexpected disk write"))
    monkeypatch.setattr(settings, "shell_output_preview_chars", local_shell.OBSERVATION_CHARS)
    result = run_bash("printf '%20000s' x; echo ok >&2", cwd=str(tmp_path))
    assert len(result["stdout"]) == 20000 and result["stderr"] == "ok\n"
    assert not any(result["truncated"].values())


def test_shared_budget_preserves_short_stream_and_true_failure_tail(output_dir, tmp_path, monkeypatch):
    _require_bash()
    monkeypatch.setattr(settings, "shell_output_preview_chars", local_shell.OBSERVATION_CHARS)
    monkeypatch.setattr(settings, "shell_max_log_bytes", 4096)
    result = run_bash("printf '%80000s' x; echo final-error; echo short >&2; exit 1", cwd=str(tmp_path))
    assert len(result["stdout"] + result["stderr"]) == local_shell.OBSERVATION_CHARS
    assert result["stderr"] == "short\n" and not result["stderr_log"]
    assert result["capture_truncated"]["stdout"]
    assert result["diagnostics"]["stdout"].endswith("final-error\n")
    assert "stderr" not in result["diagnostics"]


def test_shell_byte_cursor_preserves_utf8_and_crlf_across_spill(output_dir):
    first = "一\r\n".encode()
    raw = first + "二三".encode()
    capture = local_shell._Capture("run_shell_stdout", max_bytes=65536, memory_limit=len(first) + 1)
    capture.write(raw[:len(first) + 1])
    capture.write(raw[len(first) + 1:])
    prefix = capture.close(capture.prefix(8000))
    assert prefix.encode() == first and capture.consumed == len(first)
    assert prefix.encode() + Path(capture.path).read_bytes()[capture.consumed:] == raw
    assert capture.omitted_tail() == "二三"


def test_completed_session_has_continuation_until_both_streams_end(output_dir, monkeypatch):
    from aiive.tools import shell_sessions

    monkeypatch.setattr(shell_sessions, "_directory", lambda *_: output_dir)
    log = output_dir / "stdout.log"
    log.write_bytes("一二三四".encode())
    shell_sessions._save(output_dir / "state.json", {
        "status": "finished", "result": {"ok": True, "stdout_log": str(log)},
    })
    first = shell_sessions.read_session("task", "session", limit=2)
    assert first["stdout_truncated"] and not first["stderr_truncated"]
    second = shell_sessions.read_session("task", "session", stdout_offset=first["stdout_next_offset"], limit=2)
    assert first["stdout"] + second["stdout"] == "一二三四"
    assert not second["stdout_truncated"]
    assert first["stdout_log"] == second["stdout_log"] == str(log)
    whole = shell_sessions.read_session("task", "session", limit=4)
    assert whole["stdout"] == "一二三四" and "stdout_log" not in whole


def test_failed_session_returns_diagnostic_once_and_only_persists_long_stream(output_dir, monkeypatch):
    from aiive.tools import shell_sessions

    monkeypatch.setattr(shell_sessions, "_directory", lambda *_: output_dir)
    out, err = output_dir / "out.log", output_dir / "err.log"
    out.write_bytes(b"0123456789")
    err.write_bytes(b"bad")
    shell_sessions._save(output_dir / "state.json", {"status": "finished", "result": {
        "ok": False, "exit_code": 1, "stdout_log": str(out), "stderr_log": str(err),
        "diagnostics": {"stdout": "789"},
    }})
    first = shell_sessions.read_session("task", "session", limit=3)
    assert first["diagnostics"] == {"stdout": "789"} and first["exit_code"] == 1
    assert first["stderr"] == "bad" and "stderr_log" not in first
    assert first["stdout_log"] == str(out)
    second = shell_sessions.read_session("task", "session", stdout_byte_offset=3, stderr_byte_offset=3, limit=3)
    assert second["stdout"] == "345" and "diagnostics" not in second
    assert not second["stderr"] and "stderr_log" not in second


def test_session_byte_cursor_handles_live_utf8_crlf_and_legacy_offset(tmp_path):
    from aiive.tools.shell_sessions import _read_stream

    log = tmp_path / "live.log"
    head = "开始\r\n".encode()
    log.write_bytes(head + "新".encode()[:2])
    page, cursor, more = _read_stream(str(log), 0, 30, live=True, byte_offset=None)
    assert page == "开始\n" and not more and cursor == len(head)
    log.write_bytes(head + "新行\r\n后续".encode())
    second, end, more = _read_stream(str(log), 0, 3, live=False, byte_offset=cursor)
    assert (second, end, more) == ("新行\n", len(head + "新行\r\n".encode()), True)
    assert _read_stream(str(log), len(page), 3, live=False, byte_offset=None) == (second, end, more)
    last, final, more = _read_stream(str(log), 0, 10, live=False, byte_offset=end)
    assert last == "后续" and not more and final == log.stat().st_size
