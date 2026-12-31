"""工具结果回填预算：落盘、分页、边界、清理。全部离线，不调用外部服务。"""
from __future__ import annotations

from tests.tool_helpers import invoke_test_tool, tool_method

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from aiive.config import settings
from aiive.runtime.agent_graph import parse_tool_execution_receipt
from aiive.runtime.tool_output_guard import guard_tool_output
from aiive.tools.page_limits import OBSERVATION_CHARS
from aiive.runtime.tool_output_store import (
    cleanup_expired_tool_outputs,
    is_managed_path,
    save_tool_output,
)
from aiive.tools.builtin_files import ReadTextFileTool as handle_read_text_file


@pytest.fixture()
def output_dir(tmp_path, monkeypatch):
    target = tmp_path / "tool_outputs"
    target.mkdir()
    monkeypatch.setattr(settings, "tool_output_dir", str(target))
    return target


@pytest.mark.parametrize("tool", ["mcp_fake", "run_shell", "read_document", "search_mcp"])
def test_content_inside_observation_budget_is_not_offloaded(tool, output_dir):
    payload = {"ok": True, "stdout": "a" * 5000, "text": "段落内容\n" * 800, "result": {"rows": [1, 2]}}
    view = guard_tool_output(tool, payload)
    assert not view.truncated and json.loads(view.content) == payload
    assert list(output_dir.iterdir()) == []


@pytest.mark.parametrize("tool", ["run_shell", "mcp_fake"])
@pytest.mark.parametrize("content", ["x" * (OBSERVATION_CHARS + 1), "traceback line\n" * 5000])
def test_large_results_reference_evidence_without_writing_another_log(tool, content, output_dir):
    data = {"ok": True, "stdout": content, "exit_code": 0} if tool == "run_shell" else {"ok": True, "result": content}
    view = guard_tool_output(tool, data)
    payload = json.loads(view.content)
    assert view.truncated and payload["truncated"]
    assert payload["total_chars"] == len(json.dumps(data)) and len(view.content) < OBSERVATION_CHARS
    assert "read_task_evidence" in payload["instruction"] and content not in view.content
    assert list(output_dir.iterdir()) == []


@pytest.mark.parametrize("tool", ["read_document", "read_file", "read_text_file", "shell_session", "search_files"])
def test_native_pages_remain_intact_even_with_expensive_json_escaping(tool):
    page = {"content": "\x01" * 8000, "next_offset": 8000}
    assert len(json.dumps(page)) > OBSERVATION_CHARS
    result = guard_tool_output(tool, {"ok": True, "result": page})
    assert not result.truncated and json.loads(result.content)["result"] == page


# 7. 短文件读取保持原行为
def test_read_text_file_short_unchanged(output_dir) -> None:
    path = output_dir / "short.txt"
    path.write_text("hello\nworld\n", encoding="utf-8")
    result = invoke_test_tool(handle_read_text_file, str(path))
    assert result["ok"] is True
    assert result["content"] == "hello\nworld"
    assert result["total_lines"] == 2
    assert result["has_more"] is False
    guarded = guard_tool_output("read_text_file", result)
    assert json.loads(guarded.content)["content"] == "hello\nworld"


# 8. 分页边界：offset/limit 与 next_offset
def test_read_text_file_pagination(output_dir) -> None:
    path = output_dir / "many.txt"
    path.write_text("\n".join(f"row-{i}" for i in range(200)), encoding="utf-8")
    first = invoke_test_tool(handle_read_text_file, str(path), offset=0, limit=10)
    assert first["lines_read"] == 10
    assert first["next_offset"] == 10
    assert first["has_more"] is True
    assert len(first["content"]) <= 1000
    assert "offset=10" in first["hint"]
    second = invoke_test_tool(handle_read_text_file, str(path), offset=first["next_offset"], limit=10)
    assert second["content"].splitlines()[0] == "row-10"
    last = invoke_test_tool(handle_read_text_file, str(path), offset=195, limit=10)
    assert last["lines_read"] == 5
    assert last["next_offset"] is None
    assert last["has_more"] is False


# 9. 超长行：按字符续读，不撑爆上下文
def test_read_text_file_long_line_char_offset(output_dir) -> None:
    path = output_dir / "long.log"
    path.write_text("A" * 5000, encoding="utf-8")
    page = invoke_test_tool(handle_read_text_file, str(path), max_chars=1000)
    assert page["line_truncated"] is True
    assert len(page["content"]) == 1000
    assert page["next_offset"] == 0
    assert page["next_char_offset"] == 1000
    assert "char_offset=1000" in page["hint"]
    tail = invoke_test_tool(handle_read_text_file, str(path), char_offset=4000, max_chars=1000)
    assert tail["content"] == "A" * 1000


# 10. Worker 直接读取真实文件系统；工具输出目录仅用于落盘摘要
def test_read_text_file_reads_outside_path(output_dir, tmp_path) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("nope", encoding="utf-8")
    result = invoke_test_tool(handle_read_text_file, str(outside))
    assert result["ok"] is True
    assert result["content"] == "nope"
    assert is_managed_path(str(output_dir / "x.log")) is True
    assert is_managed_path(str(outside)) is False


def test_repeated_calls_are_stable(output_dir) -> None:
    raw = {"ok": True, "blob": "q" * OBSERVATION_CHARS}
    first = guard_tool_output("mcp_fake", raw)
    assert first == guard_tool_output("mcp_fake", raw)
    assert first.truncated and parse_tool_execution_receipt(first.content).ok is True
    assert not list(output_dir.iterdir())


def test_error_fields_preserved(output_dir) -> None:
    raw = {"ok": False, "error": "boom", "error_type": "execution_failed",
           "exit_code": 2, "stdout": "e" * OBSERVATION_CHARS}
    guarded = guard_tool_output("run_shell", raw)
    parsed = json.loads(guarded.content)
    assert parsed["error"] == "boom" and parsed["exit_code"] == 2
    receipt = parse_tool_execution_receipt(guarded.content)
    assert receipt.ok is False and receipt.error_type == "execution_failed"


# 14. 过期清理：只删本目录内超期日志，保留新日志与其他文件
def test_cleanup_removes_only_expired(output_dir) -> None:
    old = output_dir / "old.log"
    fresh = output_dir / "fresh.log"
    other = output_dir / "notes.txt"
    for item in (old, fresh, other):
        item.write_text("x", encoding="utf-8")
    stale = (datetime.now(timezone.utc) - timedelta(hours=11)).timestamp()
    os.utime(old, (stale, stale))
    os.utime(other, (stale, stale))
    removed = cleanup_expired_tool_outputs()
    assert removed == 1
    assert not old.exists()
    assert fresh.exists()
    assert other.exists()


# 15. 进程重启：日志仍在，可按页读回原始内容
def test_log_survives_restart_and_is_readable(output_dir) -> None:
    text = "\n".join(f"payload-{i}" for i in range(500))
    log_path = str(save_tool_output(text, "run_shell"))
    assert Path(log_path).is_file()
    page = invoke_test_tool(handle_read_text_file, log_path, offset=0, limit=20, max_chars=800)
    assert page["ok"] is True
    assert page["total_lines"] >= 1
    assert page["lines_read"] >= 1
    # 新实例（模拟重启后）仍能读到同一文件
    assert cleanup_expired_tool_outputs() == 0
    assert Path(log_path).exists()


# 16. 清理不触碰专用目录之外的文件
def test_cleanup_ignores_outside_files(output_dir, tmp_path) -> None:
    outside = tmp_path / "keep.log"
    outside.write_text("keep", encoding="utf-8")
    stale = (datetime.now(timezone.utc) - timedelta(hours=48)).timestamp()
    os.utime(outside, (stale, stale))
    assert cleanup_expired_tool_outputs() == 0
    assert outside.exists()


# 17. 落盘文件唯一且原子：不产生残留临时文件
def test_save_is_atomic_and_unique(output_dir) -> None:
    first = save_tool_output("a", "run_shell")
    second = save_tool_output("a", "run_shell")
    assert first != second
    assert first.read_text(encoding="utf-8") == "a"
    assert list(output_dir.glob(".tmp-*")) == []


# 19. 大文件（> 5MB）仍可翻页读到末尾：不再有整文件扫描上限
def test_large_file_pages_past_old_scan_cap(output_dir) -> None:
    path = output_dir / "huge.log"
    total = 300_000
    with open(path, "w", encoding="utf-8") as handle:
        for i in range(total):
            handle.write(f"row-{i:06d}-{'x' * 12}\n")
    assert path.stat().st_size > 5 * 1024 * 1024
    first = invoke_test_tool(handle_read_text_file, str(path), offset=0, limit=5)
    assert first["total_lines"] == total
    tail = invoke_test_tool(handle_read_text_file, str(path), offset=total - 3, limit=5)
    assert tail["lines_read"] == 3
    assert tail["content"].splitlines()[0] == f"row-{total - 3:06d}-{'x' * 12}"
    assert tail["next_offset"] is None
    assert tail["has_more"] is False


# 20. 实际读取范围必须与 next_offset 一致（逐页回溯校验）
def test_page_range_matches_next_offset(output_dir) -> None:
    path = output_dir / "var.txt"
    lines = [f"l{i}-" + "y" * (i % 17) for i in range(400)]
    path.write_text("\n".join(lines), encoding="utf-8")
    offset = 0
    seen: list[str] = []
    for _ in range(200):
        page = invoke_test_tool(handle_read_text_file, str(path), offset=offset, limit=7, max_chars=200)
        page_lines = page["content"].splitlines() if page["content"] else []
        assert page["lines_read"] == len(page_lines)
        assert page["line_range"] == [offset, offset + len(page_lines) - 1]
        assert page_lines == lines[offset:offset + len(page_lines)]
        seen.extend(page_lines)
        if page["next_offset"] is None:
            break
        assert page["next_offset"] == offset + len(page_lines)
        offset = page["next_offset"]
    assert seen == lines


# 21. 符号链接按真实文件系统解析
def test_symlink_target_is_read(output_dir, tmp_path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    link = output_dir / "link.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("当前平台不支持创建符号链接")
    result = invoke_test_tool(handle_read_text_file, str(link))
    assert result["ok"] is True
    assert result["content"] == "secret"


# 22. .. 相对路径按真实文件系统解析
def test_dotdot_traversal_resolves(output_dir, tmp_path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    crafted = os.path.join(str(output_dir), "..", "secret.txt")
    result = invoke_test_tool(handle_read_text_file, crafted)
    assert result["ok"] is True
    assert result["content"] == "secret"


def test_mcp_envelope_result_summarized(output_dir) -> None:
    inner = {"rows": [{"id": i, "blob": "b" * 300} for i in range(200)]}
    value = {"ok": True, "result": inner}
    guarded = guard_tool_output("mcp_fake_query", value)
    parsed = json.loads(guarded.content)
    assert parsed["ok"] and parsed["truncated"]
    assert parsed["total_chars"] == len(json.dumps(value))
    assert not list(output_dir.iterdir())


# 25. 行内续读：line_range / char_range / next_char_offset 语义一致
def test_char_range_semantics(output_dir) -> None:
    path = output_dir / "digits.log"
    digits = "0123456789" * 800  # 8000 字符单行
    path.write_text(digits, encoding="utf-8")
    page = invoke_test_tool(handle_read_text_file, str(path), max_chars=1000)
    assert page["line_truncated"] is True
    assert page["line_range"] == [0, 0]
    assert page["char_range"] == [0, 1000]
    assert page["content"] == digits[page["char_range"][0]:page["char_range"][1]]
    assert page["next_offset"] == page["line_range"][0]
    assert page["next_char_offset"] == page["char_range"][1]
    nxt = invoke_test_tool(handle_read_text_file, str(path), char_offset=page["next_char_offset"], max_chars=1000)
    assert nxt["char_range"] == [1000, 2000]
    assert nxt["content"] == digits[1000:2000]
    assert nxt["next_char_offset"] == 2000


# 26. 非截断分页：不返回 char_range，line_range 与 next_offset 严格衔接
def test_multi_line_page_has_no_char_range(output_dir) -> None:
    path = output_dir / "plain.txt"
    lines = [f"v{i}" for i in range(30)]
    path.write_text("\n".join(lines), encoding="utf-8")
    page = invoke_test_tool(handle_read_text_file, str(path), offset=3, limit=5)
    assert "char_range" not in page
    assert page["line_range"] == [3, 7]
    assert page["content"] == "\n".join(lines[3:8])
    assert page["next_offset"] == page["line_range"][1] + 1
