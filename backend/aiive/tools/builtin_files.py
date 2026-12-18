"""Domain tool handlers (implementation) split from builtin_tools."""

from typing import override

from aiive.tools.base import BaseTool, ToolExecutionContext
from aiive.tools.page_limits import MAX_TEXT_PAGE_LINES, TEXT_PAGE_CHARS, TEXT_PAGE_LINES, WHOLE_FILE_CHARS

import logging

logger = logging.getLogger(__name__)

import os
import shutil
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TextIO


class SafeDeleteTool(BaseTool):
    @override
    def _run(
        self, path: str, scope_id: str = "test_artifacts", mode: str = "trash",
        _execution: ToolExecutionContext | None = None,
    ):
        """删除文件。Worker 直接删除进程有权限删除的文件，无任务级目录白名单。

        删除采用 trash/quarantine 同目录子文件夹的可恢复方式；文件系统与
        操作系统用户权限是唯一边界，AIive 不再按 allowed_roots 或 scope 拦截。

        参数:
            path: 要删除的文件路径
            scope_id: 保留参数，不影响 Worker 删除（其他入口仍走安全删除注册表）
            mode: 删除模式（trash / quarantine）

        返回:
            包含 ok、allowed、reason、resolved_path、changed 的字典。
        """
        # 非 Worker 入口保留原有安全删除语义，避免改变其他业务通道行为。
        if _execution is None or _execution.channel != "task_action":
            from aiive.tools.safe_delete import safe_delete as do_safe_delete

            decision = do_safe_delete(path, scope_id, mode)
            return {
                "ok": decision.allowed,
                "allowed": decision.allowed,
                "reason": decision.reason,
                "resolved_path": decision.resolved_path,
                "changed": decision.allowed,
            }

        if mode not in {"trash", "quarantine"}:
            return {"ok": False, "allowed": False, "error_type": "invalid_mode", "reason": f"Unsupported mode: {mode}"}
        try:
            resolved = Path(path).expanduser().resolve()
        except (OSError, RuntimeError, ValueError) as error:
            return {"ok": False, "allowed": False, "error_type": "invalid_path", "reason": str(error)}
        if not resolved.exists():
            return {"ok": False, "allowed": False, "error_type": "not_found",
                    "reason": "Path does not exist", "resolved_path": str(resolved)}
        try:
            destination_dir = resolved.parent / f".{mode}"
            destination_dir.mkdir(exist_ok=True)
            destination = destination_dir / resolved.name
            if destination.exists():
                destination = destination_dir / f"{resolved.name}.{int(time.time())}"
            shutil.move(str(resolved), str(destination))
        except OSError as error:
            return {"ok": False, "allowed": False, "error_type": "delete_failed",
                    "reason": str(error), "resolved_path": str(resolved)}
        return {"ok": True, "allowed": True, "reason": f"Deleted with mode={mode}",
                "resolved_path": str(resolved), "changed": True}


# 单页回填的默认字符预算与硬上限；分页必须同时受二者约束。
FILE_PAGE_CHAR_BUDGET = TEXT_PAGE_CHARS
FILE_PAGE_CHAR_LIMIT = WHOLE_FILE_CHARS
# 流式读取的块大小与单行硬上限：超长行按上限切成续行，内存有界且内容不丢。
FILE_CHUNK_CHARS = 64 * 1024
FILE_MAX_LINE_CHARS = 1_000_000


def _iter_lines(handle: TextIO) -> Iterator[str]:
    """流式按行读取：内存只保留一个块，超长行按硬上限切分为续行。"""
    buffer = ""
    while True:
        chunk = handle.read(FILE_CHUNK_CHARS)
        if not chunk:
            if buffer:
                yield buffer
            return
        buffer += chunk
        while True:
            index = buffer.find("\n")
            if index < 0:
                break
            yield buffer[:index + 1]
            buffer = buffer[index + 1:]
        if len(buffer) > FILE_MAX_LINE_CHARS:
            yield buffer[:FILE_MAX_LINE_CHARS]
            buffer = buffer[FILE_MAX_LINE_CHARS:]


class ReadTextFileTool(BaseTool):
    @override
    def _run(self,
        path: str,
        offset: int | None = None,
        limit: int | None = None,
        max_chars: int | None = None,
        char_offset: int | None = None,
        _execution: ToolExecutionContext | None = None,
    ):
        """分页读取文本文件，单页回填受字符预算约束。

        直接读取进程可访问的真实路径；AIive 不设应用层目录白名单，
        文件系统与操作系统用户权限是唯一边界。
        文件按行流式扫描：内存只保留当前页，不整文件载入，因此超大文件也能
        通过 next_offset 持续翻页直到读完。

        参数:
            path: 文件路径
            offset: 起始行号（从 0 开始）
            limit: 本次最多读取的行数
            max_chars: 单页字符预算，超出后提前结束本页并给出下一页位置
            char_offset: 当前行的字符偏移，用于超长行的行内续读

        返回:
            分页结构：path / offset / total_lines / total_chars / lines_read /
            line_range / content / next_offset / next_char_offset / has_more / hint
        """
        real_path = os.path.realpath(path)
        if not os.path.isfile(real_path):
            return {"ok": False, "error": "File not found", "error_type": "not_found", "path": path}

        paged = any(arg is not None for arg in (offset, limit, max_chars, char_offset))
        start = max(0, int(offset or 0))
        if paged:
            line_limit = max(1, min(int(limit or TEXT_PAGE_LINES), MAX_TEXT_PAGE_LINES))
            budget = max(1, min(int(max_chars or FILE_PAGE_CHAR_BUDGET), FILE_PAGE_CHAR_LIMIT))
        else:
            # At most one line per character in a whole-file response.
            line_limit = budget = FILE_PAGE_CHAR_LIMIT
        char_start = max(0, int(char_offset or 0))

        taken: list[str] = []
        used = 0
        total_lines = 0
        total_chars = 0
        next_offset: int | None = None
        next_char_offset: int | None = None
        line_truncated = False
        truncated_line_chars = 0
        page_full = False
        try:
            with open(real_path, "r", encoding="utf-8", errors="replace", newline="") as handle:
                for index, raw_line in enumerate(_iter_lines(handle)):
                    line = raw_line.removesuffix("\n").removesuffix("\r")
                    total_lines = index + 1
                    total_chars += len(raw_line)
                    if index < start or page_full:
                        continue
                    if index >= start + line_limit:
                        next_offset, next_char_offset = index, 0
                        page_full = True
                        continue
                    piece = line[char_start:] if index == start and char_start else line
                    if not taken and len(piece) > budget:
                        # 单行超过预算：只回填预算内片段，并给出同一行的续读偏移。
                        taken.append(piece[:budget])
                        next_offset, next_char_offset = index, char_start + budget
                        line_truncated = True
                        truncated_line_chars = len(line)
                        page_full = True
                        used = budget
                        continue
                    if taken and used + len(piece) + 1 > budget:
                        next_offset, next_char_offset = index, 0
                        page_full = True
                        continue
                    taken.append(piece)
                    used += len(piece) + int(len(taken) > 1)
        except OSError as error:
            logger.warning("读取文本文件失败: path=%s, error=%s", real_path, error)
            return {"ok": False, "error": str(error), "error_type": "read_failed", "path": path}

        if not paged and total_chars > FILE_PAGE_CHAR_LIMIT:
            return {
                "ok": False, "error_type": "file_pagination_required", "retry_hint": "correct_arguments",
                "error": f"{real_path} 共 {total_chars} 个字符，超过整文件读取上限 {FILE_PAGE_CHAR_LIMIT}，请分页读取。",
                "path": real_path, "total_chars": total_chars, "total_lines": total_lines,
                "instruction": "用 read_text_file 读取同一路径，指定 offset=0, limit=50，之后按 next_offset 和 next_char_offset 续读。",
                "next_offset": 0, "next_char_offset": 0,
            }

        if next_offset is None and start + len(taken) < total_lines:
            next_offset, next_char_offset = start + len(taken), 0

        content = "\n".join(taken)
        result = {
            "ok": True,
            "path": real_path,
            "offset": start,
            "limit": line_limit,
            "total_lines": total_lines,
            "total_chars": total_chars,
            "lines_read": len(taken),
            "line_range": [start, start + len(taken) - 1] if taken else [],
            "content": content,
            "next_offset": next_offset,
            "next_char_offset": next_char_offset,
            "has_more": next_offset is not None,
            "truncated": line_truncated,
            "line_truncated": line_truncated,
            "paged": True,
        }
        if line_truncated:
            # 行内续读：line_range 指同一行，char_range 才是本次实际读取的字符窗口
            # （0 基、左闭右开），next_char_offset 恒等于 char_range[1]。
            result["char_range"] = [char_start, char_start + len(taken[0])]
        if total_lines and start >= total_lines:
            result["error_type"] = "offset_out_of_range"
        if next_offset is not None:
            # 明确下一页位置：行内续读用 char_offset，否则用 offset 翻页。
            if line_truncated:
                result["hint"] = (
                    f"本行共 {truncated_line_chars} 字符，已返回从第 {char_start} 字符起的 {budget} 字符；"
                    f"续读调用 read_text_file(path, offset={next_offset}, char_offset={next_char_offset}, max_chars={budget})"
                )
            else:
                result["hint"] = (
                    f"共 {total_lines} 行 / {total_chars} 字符，已返回第 {start + 1}-{start + len(taken)} 行；"
                    f"下一页调用 read_text_file(path, offset={next_offset}, limit={line_limit})"
                )
        return result
