"""Source navigation without launching a language server or importing project code."""
from __future__ import annotations

import ast
import io
import json
from collections.abc import Callable, Iterable, Iterator
from copy import copy
from pathlib import Path
from time import monotonic
from typing import Any

import regex

from aiive.config import settings
from aiive.tools.page_limits import EDIT_MATCH_LOCATIONS, SEARCH_FILE_BYTES, SEARCH_LINE_CHARS, SEARCH_PAGE_CHARS


_Definition = ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef


def _signature(node: _Definition) -> str:
    # Format only matched headers, never the body (or the bodies of nested classes).
    header = copy(node)
    header.decorator_list = []
    header.body = [ast.Pass()]
    text = ast.unparse(header).rsplit("\n", 1)[0]
    return text if len(text) <= SEARCH_LINE_CHARS else text[:SEARCH_LINE_CHARS] + "…"


def python_symbols(source: str) -> Iterator[tuple[dict[str, Any], _Definition]]:
    """Yield declarations in source order, including methods and nested definitions."""
    def visit(parent: ast.AST, prefix: str) -> Iterator[tuple[dict[str, Any], _Definition]]:
        for node in ast.iter_child_nodes(parent):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                name = prefix + node.name
                start = node.decorator_list[0].lineno if node.decorator_list else node.lineno
                yield {"symbol": name, "kind": "class" if isinstance(node, ast.ClassDef) else "function",
                       "line": node.lineno, "start_line": start, "end_line": node.end_lineno}, node
                yield from visit(node, name + ".")
            elif isinstance(node, (ast.stmt, ast.ExceptHandler, ast.match_case)):
                yield from visit(node, prefix)

    yield from visit(ast.parse(source), "")


def select_symbol(text: str, symbol: str) -> dict[str, Any]:
    """Read by exact name only. Overloads and shadowed names require explicit lines."""
    try:
        entries = [
            item for item, _ in python_symbols(text)
            if symbol in (item["symbol"], item["symbol"].rsplit(".", 1)[-1])
        ]
    except (SyntaxError, RecursionError) as exc:
        return {"ok": False, "error_type": "symbol_parse_failed", "error": str(exc),
                "instruction": "文件无法解析，请用 search_files 搜索文本，再用 read_file 按行读取。"}
    if len(entries) != 1:
        return {"ok": False, "error_type": "symbol_ambiguous" if entries else "symbol_not_found",
                "error": f"{symbol} 匹配到 {len(entries)} 个定义。", "retry_hint": "correct_arguments",
                "candidates": entries[:EDIT_MATCH_LOCATIONS], "matches": len(entries),
                "instruction": "按候选限定名或起止行读取。更多定义用 search_files 的 symbols 模式查找。"}
    return entries[0]


def _snippet(line: str, index: int) -> tuple[int, str]:
    start = max(0, index - SEARCH_LINE_CHARS // 3)
    return start, line[start:start + SEARCH_LINE_CHARS].rstrip("\r\n")


def _matcher(patterns: list[str], literal: bool, case_sensitive: bool) -> Callable[[str], int]:
    # VERSION1 preserves full Unicode case folding and offsets in the original string.
    flags = regex.VERSION1 if case_sensitive else regex.VERSION1 | regex.IGNORECASE
    expression = "|".join(f"(?:{regex.escape(p) if literal else p})" for p in patterns)
    try:
        compiled = regex.compile(expression, flags)
    except regex.error as exc:
        raise ValueError(f"Invalid regular expression: {exc}. Use literal=true for exact text.") from exc
    deadline = monotonic() + settings.tool_default_timeout_seconds

    def column(line: str) -> int:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("Search timed out. Narrow path or glob, or simplify patterns.")
        hit = compiled.search(line, timeout=remaining)
        return hit.start() if hit else -1

    return column


def _rows(text: str, mode: str, column: Callable[[str], int]) -> Iterator[dict[str, Any]]:
    if mode == "symbols":
        for entry, node in python_symbols(text):
            if column(entry["symbol"]) >= 0:
                yield {**entry, "signature": _signature(node)}
        return

    first = count = 0
    for number, line in enumerate(io.StringIO(text), 1):
        index = column(line.removesuffix("\n"))
        if index < 0:
            continue
        if mode == "files":
            first = first or number
            count += 1
            continue
        start, preview = _snippet(line, index)
        yield {"line": number, "char_offset": start, "preview": preview}
    if count:
        yield {"first_line": first, "matching_lines": count}


def _with_context(row: dict[str, Any], lines: list[str], radius: int,
                  previous: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
    """Return one window, replacing the previous window if their ranges touch."""
    number = row["line"]
    start, end = max(1, number - radius), min(len(lines), number + radius)
    if previous and start <= previous["end_line"] + 1:
        merged = {**previous, "end_line": end, "match_lines": [*previous["match_lines"], number]}
        preview = previous["preview"].split("\n")
        preview.extend(line[:SEARCH_LINE_CHARS] for line in lines[previous["end_line"]:end])
        preview[number - previous["start_line"]] = row["preview"]
        return {**merged, "preview": "\n".join(preview)}, True
    preview = [line[:SEARCH_LINE_CHARS] for line in lines[start - 1:end]]
    preview[number - start] = row["preview"]
    return {**row, "start_line": start, "end_line": end, "match_lines": [number], "preview": "\n".join(preview)}, False


def search_page(
    root: Path, paths: Iterable[Path], patterns: list[str], *, mode: str, literal: bool,
    case_sensitive: bool, offset: int, max_results: int, context_lines: int,
) -> dict[str, Any]:
    """Group by file, paging by hits before merging adjacent context windows."""
    if context_lines and mode != "matches":
        raise ValueError("context_lines requires mode=matches")
    column = _matcher(patterns, literal, case_sensitive)
    files: list[dict[str, Any]] = []
    seen = consumed = chars = 0
    skipped: dict[str, int] = {}

    def page(more: bool) -> dict[str, Any]:
        result: dict[str, Any] = {"root": str(root), "files": files, "next_offset": offset + consumed if more else None}
        if skipped:
            result["skipped"] = skipped
        return result

    for path in paths:
        if mode == "symbols" and path.suffix.lower() not in (".py", ".pyi"):
            continue
        try:
            if not path.is_file():
                continue
            if path.stat().st_size > SEARCH_FILE_BYTES:
                skipped["oversize"] = skipped.get("oversize", 0) + 1
                continue
            text = path.read_text(encoding="utf-8-sig")
            if "\0" in text:
                continue
            group: dict[str, Any] = {"path": path.relative_to(root).as_posix()}
            lines: list[str] = []
            matches: list[dict[str, Any]] = []
            last_size = 0
            for row in _rows(text, mode, column):
                seen += 1
                if seen <= offset:
                    continue
                if consumed == max_results:
                    return page(True)
                replace = False
                if context_lines:
                    if not lines:
                        lines = text.removesuffix("\n").split("\n")
                    row, replace = _with_context(row, lines, context_lines, matches[-1] if matches else None)
                if mode == "files":
                    group.update(row)
                    added = len(json.dumps(group, ensure_ascii=False))
                else:
                    size = len(json.dumps(row, ensure_ascii=False))
                    added = size - last_size if replace else size
                    last_size = size
                    if not matches:
                        group["matches"] = matches
                        added += len(json.dumps(group, ensure_ascii=False))
                if consumed and chars + added > SEARCH_PAGE_CHARS:
                    return page(True)
                chars += added
                consumed += 1
                if not matches:
                    files.append(group)
                if mode == "files":
                    break
                if replace:
                    matches[-1] = row
                else:
                    matches.append(row)
        except TimeoutError:
            raise
        except (OSError, UnicodeDecodeError, SyntaxError, RecursionError) as exc:
            key = type(exc).__name__
            skipped[key] = skipped.get(key, 0) + 1
    return page(False)
