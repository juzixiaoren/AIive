"""Source navigation without launching a language server or importing project code."""
from __future__ import annotations

import ast
import io
import json
import re
from collections.abc import Iterable, Iterator
from copy import copy
from pathlib import Path
from typing import Any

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


def _rows(path: Path, text: str, needles: tuple[str, ...], sensitive: bool, mode: str,
          matcher: re.Pattern[str] | None) -> Iterator[dict[str, Any]]:
    source = text if sensitive else text.casefold()
    if mode == "symbols":
        if not any(term == "*" or term.rsplit(".", 1)[-1] in source for term in needles):
            return
        for entry, node in python_symbols(text):
            name = str(entry["symbol"])
            name = name if sensitive else name.casefold()
            leaf = name.rsplit(".", 1)[-1]
            if any(term == "*" or term in (name if "." in term else leaf) for term in needles):
                yield {"path": str(path), **entry, "signature": _signature(node)}
        return

    if not any(term in source for term in needles):
        return
    first = count = 0
    for number, line in enumerate(io.StringIO(text), 1):
        normalized = line if sensitive else line.casefold()
        if matcher is None:
            column = normalized.find(needles[0])
            if column < 0:
                continue
        else:
            match = matcher.search(normalized)
            if match is None:
                continue
            column = match.start()
        if mode == "files":
            first = first or number
            count += 1
            continue
        if len(normalized) != len(line):
            # Case folding may expand one character into several (e.g. ß).
            folded = 0
            for index, character in enumerate(line):
                folded += len(character.casefold())
                if folded > column:
                    column = index
                    break
        start, preview = _snippet(line, column)
        yield {"path": str(path), "line": number, "char_offset": start, "preview": preview}
    if count:
        yield {"path": str(path), "first_line": first, "matching_lines": count}


def _with_context(row: dict[str, Any], lines: list[str], radius: int,
                  previous: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
    """Return one window, replacing the previous window if their ranges touch."""
    number = row["line"]
    start, end = max(1, number - radius), min(len(lines), number + radius)
    if previous and previous["path"] == row["path"] and start <= previous["end_line"] + 1:
        merged = {**previous, "end_line": end, "match_lines": [*previous["match_lines"], number]}
        preview = previous["preview"].split("\n")
        preview.extend(line[:SEARCH_LINE_CHARS] for line in lines[previous["end_line"]:end])
        preview[number - previous["start_line"]] = row["preview"]
        return {**merged, "preview": "\n".join(preview)}, True
    preview = [line[:SEARCH_LINE_CHARS] for line in lines[start - 1:end]]
    preview[number - start] = row["preview"]
    return {**row, "start_line": start, "end_line": end, "match_lines": [number], "preview": "\n".join(preview)}, False


def search_page(
    paths: Iterable[Path], query: str | list[str], *, mode: str, case_sensitive: bool,
    offset: int, limit: int, context_lines: int,
) -> dict[str, Any]:
    """Page by hits before merging context, so the cursor never skips adjacent matches."""
    terms = [query] if isinstance(query, str) else query
    if not terms or not all(terms):
        raise ValueError("Supply a non-empty search string or list of non-empty strings")
    needles = tuple(dict.fromkeys(term if case_sensitive else term.casefold() for term in terms))
    # Only literal alternatives. Match each source line once, at its leftmost hit.
    matcher = re.compile("|".join(map(re.escape, needles))) if len(needles) > 1 and mode != "symbols" else None
    items: list[dict[str, Any]] = []
    seen = consumed = chars = last_size = 0
    skipped: dict[str, int] = {}

    def page(more: bool) -> dict[str, Any]:
        result: dict[str, Any] = {"items": items, "next_offset": offset + consumed if more else None}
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
            lines: list[str] = []
            for row in _rows(path, text, needles, case_sensitive, mode, matcher):
                seen += 1
                if seen <= offset:
                    continue
                if consumed == limit:
                    return page(True)
                replace = False
                if context_lines and mode == "matches":
                    if not lines:
                        lines = text.removesuffix("\n").split("\n")
                    row, replace = _with_context(row, lines, context_lines, items[-1] if items else None)
                size = len(json.dumps(row, ensure_ascii=False))
                added = size - last_size if replace else size
                if consumed and chars + added > SEARCH_PAGE_CHARS:
                    return page(True)
                chars += added
                last_size = size
                consumed += 1
                if replace:
                    items[-1] = row
                else:
                    items.append(row)
        except (OSError, UnicodeDecodeError, SyntaxError, RecursionError) as exc:
            key = type(exc).__name__
            skipped[key] = skipped.get(key, 0) + 1
    return page(False)
