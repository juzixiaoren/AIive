from __future__ import annotations

import base64
import codecs
import fnmatch
import hashlib
import io
import os
import re
import stat
import subprocess
import tempfile
from abc import ABC
from itertools import islice
from pathlib import Path
from typing import Any, override

from aiive.project_paths import worker_subprocess_env
from aiive.tools.base import BaseTool, ToolError, ToolExecutionContext
from aiive.tools.page_limits import DEFAULT_BINARY_PAGE_BYTES, EDIT_MATCH_LOCATIONS, SEARCH_FILE_BYTES, WHOLE_FILE_CHARS
from aiive.tools.source_search import search_page, select_symbol


def resolve_path(path: str = ".") -> Path:
    """Resolve a real filesystem path.

    Worker file tools operate directly on the server filesystem. OS-level
    user and filesystem permissions are the only boundary; AIive applies no
    application-layer root, workspace or protected-path checks here.
    """
    return Path(path).expanduser().resolve()


def _codec(data: bytes, encoding: str | None) -> tuple[str, bytes]:
    for bom, codec in (
        (codecs.BOM_UTF32_LE, "utf-32-le"), (codecs.BOM_UTF32_BE, "utf-32-be"),
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"), (codecs.BOM_UTF16_BE, "utf-16-be"),
    ):
        if data.startswith(bom):
            return codec, bom
    return encoding or "utf-8", b""


def _decode(data: bytes, encoding: str | None) -> tuple[str, str, bytes]:
    codec, bom = _codec(data, encoding)
    return data[len(bom):].decode(codec), codec, bom


def read_page(
    path: Path, *, start_line: int | None = None, end_line: int | None = None,
    char_offset: int | None = None, byte_offset: int | None = None, byte_length: int = DEFAULT_BINARY_PAGE_BYTES,
    max_chars: int | None = None, encoding: str | None = None, symbol: str | None = None,
    ranges: list[list[int]] | None = None,
) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError(f"regular_file_required:{path} (use list_files on the parent directory to locate the file)")
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("regular_file_required")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        result = {"path": str(path), "size": info.st_size, "mtime_ns": info.st_mtime_ns, "sha256": digest}
        if ranges is not None:
            if symbol or any(value is not None for value in (byte_offset, start_line, end_line)):
                raise ValueError("Use ranges alone, without symbol, byte_offset, start_line or end_line")
            ranges = _merge_ranges(ranges)
        if symbol and (byte_offset is not None or start_line is not None or end_line is not None or char_offset is not None):
            raise ValueError("Use symbol alone, or omit symbol to read an explicit range")
        if byte_offset is not None:
            stream.seek(byte_offset)
            chunk = stream.read(byte_length)
            next_offset = byte_offset + len(chunk)
            return {**result, "byte_offset": byte_offset, "next_byte_offset": next_offset,
                    "content_base64": base64.b64encode(chunk).decode("ascii"),
                    "complete": next_offset >= info.st_size, "eof": next_offset >= info.st_size}
        stream.seek(0)
        codec, bom = _codec(stream.read(4), encoding)
        stream.seek(len(bom))
        try:
            with io.TextIOWrapper(stream, encoding=codec, newline="") as content:
                if symbol:
                    if path.suffix.lower() not in (".py", ".pyi") or info.st_size > SEARCH_FILE_BYTES:
                        raise ValueError("Use search_files and read_file line ranges for this file")
                    selected = select_symbol(content.read(), symbol)
                    if selected.get("ok") is False:
                        return {**result, **selected}
                    result.update(selected)
                    start_line, end_line = selected["start_line"], selected["end_line"]
                    content.seek(len(bom))
                paged = any(value is not None for value in (start_line, end_line, char_offset, max_chars, ranges))
                page = _text_page(content, start_line or 1, end_line, char_offset or 0, max_chars or WHOLE_FILE_CHARS, ranges)
                if not paged and not page["complete"]:
                    total = page["total_chars"]
                    return {
                        **result, "ok": False, "error_type": "file_pagination_required",
                        "error": f"{path} 共 {total} 个字符，超过整文件读取上限 {WHOLE_FILE_CHARS}，请分页读取。",
                        "total_chars": total, "line_count": page["line_count"], "encoding": codec,
                        "retry_hint": "correct_arguments", "complete": False,
                        "next_start_line": 1, "next_char_offset": 0,
                        "instruction": f"用 read_file 读取同一路径，指定 start_line=1, max_chars={WHOLE_FILE_CHARS}，"
                                       + "之后按 next_start_line 和 next_char_offset 续读。",
                    }
                if end_line is not None:
                    result["end_line"] = end_line
                return {**result, **page, "encoding": codec}
        except (LookupError, UnicodeDecodeError):
            return {**result, "ok": False, "error": "Use byte_offset or specify the file encoding"}


def _merge_ranges(ranges: list[list[int]]) -> list[list[int]]:
    if not ranges:
        raise ValueError("Supply at least one [start_line, end_line] pair")
    merged: list[list[int]] = []
    for first, last in sorted(ranges):
        if first < 1 or last < first:
            raise ValueError("Ranges require 1 <= start_line <= end_line")
        if merged and first <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], last)
        else:
            merged.append([first, last])
    return merged


def _text_page(
    content: io.TextIOWrapper, start: int, end: int | None, offset: int, max_chars: int,
    ranges: list[list[int]] | None = None,
) -> dict[str, Any]:
    if end is not None and end < start:
        raise ValueError("end_line_before_start_line")
    line, column, next_line, next_column = 1, 0, start, offset
    parts: list[str] = []
    sections: list[dict[str, Any]] = []
    continuation: dict[str, Any] = {}
    index = last_taken = 0
    if ranges:
        start, end = ranges[0]
    total_chars = 0
    remaining = max_chars
    complete = True
    while chunk := content.readline(65536):
        if len(chunk) == 65536 and chunk.endswith("\r"):
            position = content.tell()
            if content.read(1) == "\n":
                chunk += "\n"
            else:
                content.seek(position)
        total_chars += len(chunk)
        ends_line = chunk.endswith(("\n", "\r"))
        if ranges and end is not None and line > end and index + 1 < len(ranges):
            if parts:
                sections.append({"start_line": start, "end_line": last_taken, "content": "".join(parts)})
                parts.clear()
            index += 1
            start, end = ranges[index]
            offset = 0
        if complete and line >= start and (end is None or line <= end):
            skip = max(0, offset - column) if line == start else 0
            piece = chunk[skip:]
            if len(piece) > remaining:
                complete = False
                if ranges:
                    continuation = {"ranges": [[line, end], *ranges[index + 1:]],
                                    "char_offset": column + skip + remaining, "max_chars": max_chars}
            if piece and remaining > 0:
                taken = piece[:remaining]
                parts.append(taken)
                last_taken = line
                remaining -= len(taken)
                next_line = line + int(ends_line and len(taken) == len(piece))
                next_column = 0 if next_line > line else column + skip + len(taken)
        if ends_line:
            line, column = line + 1, 0
        else:
            column += len(chunk)
    line_count = line - int(column == 0)
    if ranges:
        if parts:
            sections.append({"start_line": start, "end_line": last_taken, "content": "".join(parts)})
        return {"sections": sections, "line_count": line_count, "total_chars": total_chars,
                "complete": complete, "eof": complete and ranges[-1][1] >= line_count,
                **({"continuation": continuation} if continuation else {})}
    return {"content": "".join(parts), "start_line": start, "line_count": line_count, "total_chars": total_chars,
            "complete": complete, "eof": complete and (end is None or end >= line_count),
            "next_start_line": next_line, "next_char_offset": next_column}


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _newline(text: str) -> str:
    match = re.search(r"\r\n|\n|\r", text)
    return match.group() if match else "\n"


def _atomic_write(path: Path, data: bytes, *, create_only: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if not create_only and path.exists() else None
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            if mode is not None:
                temporary.chmod(mode)
            if create_only:
                # Publish completed bytes only if the destination is still absent.
                os.link(temporary, path)
            else:
                os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


class ReadFileTool(BaseTool):
    @override
    def _run(self, path: str, **ranges: Any) -> dict[str, Any]:
        return read_page(resolve_path(path), **ranges)


class ListFilesTool(BaseTool):
    @override
    def _run(
        self, path: str = ".", glob: str = "*", recursive: bool = False,
        offset: int = 0, max_results: int = 100,
    ) -> dict[str, Any]:
        root = resolve_path(path)
        rows = islice(_entries(root, glob, recursive=recursive), offset, offset + max_results + 1)
        items = [{"path": item.relative_to(root).as_posix(), "type": "directory" if item.is_dir() else "file"}
                 for item in rows]
        return {"root": str(root), "items": items[:max_results], "next_offset": offset + max_results if len(items) > max_results else None}


class SearchFilesTool(BaseTool):
    @override
    def _run(
        self, patterns: list[str], path: str = ".", glob: str = "*", literal: bool = False,
        case_sensitive: bool = False, offset: int = 0, max_results: int = 50,
        include_dependencies: bool = False, mode: str = "files", context_lines: int = 0,
    ) -> dict[str, Any]:
        target = resolve_path(path)
        ignored = set() if include_dependencies else {".venv", "node_modules", "__pycache__", ".pytest_cache"}
        single = target.is_file()
        paths = [target] if single else _entries(target, glob, recursive=True, ignored=ignored)
        return search_page(
            target.parent if single else target, paths, patterns, mode=mode, literal=literal,
            case_sensitive=case_sensitive, offset=offset, max_results=max_results, context_lines=context_lines,
        )


def _entries(root: Path, pattern: str, *, recursive: bool, ignored: set[str] | None = None):
    if not root.is_dir():
        raise ValueError(f"directory_required:{root} (use read_file for a single file)")
    excluded = {".git"} | (ignored or set())
    pattern = pattern.replace("\\", "/")
    patterns = (pattern, pattern[3:]) if pattern.startswith("**/") else (pattern,)
    for directory, subdirs, files in os.walk(root, followlinks=False):
        base = Path(directory)
        subdirs[:] = sorted(name for name in subdirs if name not in excluded and not (base / name).is_symlink())
        for name in sorted(subdirs + files):
            target = base / name
            if name != ".git" and not target.is_symlink() and (
                fnmatch.fnmatch(name, pattern) or any(fnmatch.fnmatch(target.relative_to(root).as_posix(), p) for p in patterns)
            ):
                yield target
        if not recursive:
            break


class FileMutationTool(BaseTool, ABC):
    @override
    def normalize_error(self, error: Exception, context: ToolExecutionContext) -> ToolError:
        if isinstance(error, (OSError, ValueError, LookupError)):
            return ToolError("file_error", str(error), retry_hint="correct_arguments")
        return super().normalize_error(error, context)


def _line_span(text: str, start: int, end: int) -> tuple[int, int]:
    """Use the same CR/LF line boundaries as read_page, including a final unterminated line."""
    offset = first = 0
    for number, line in enumerate(io.StringIO(text, newline=""), 1):
        if number == start:
            first = offset
        offset += len(line)
        if number == end:
            return first, offset
    raise ValueError("Requested lines exceed file length. Read the intended range again.")


class EditFileTool(FileMutationTool):
    @override
    def _run(
        self, path: str, old_text: str | None = None, new_text: str | None = None, expected_sha256: str = "",
        encoding: str | None = None, start_line: int | None = None, end_line: int | None = None,
    ) -> dict[str, Any]:
        if new_text is None:
            raise ValueError("Supply new_text, or an empty string for deletion")
        if old_text is not None and (not old_text or start_line is not None or end_line is not None):
            raise ValueError("Use non-empty old_text or a line range, never both")
        target = resolve_path(path)
        for _ in range(3):
            original = target.read_bytes()
            observed = hashlib.sha256(original).hexdigest()
            if expected_sha256 and expected_sha256 != observed:
                return {"ok": False, "error_type": "edit_conflict", "sha256": observed,
                        "error": "File changed after the supplied SHA256. Read it and retry."}
            text, codec, bom = _decode(original, encoding)
            if old_text is None:
                if start_line is None or end_line is None or not (1 <= start_line <= end_line) or not expected_sha256:
                    raise ValueError("Use start_line, end_line and expected_sha256 from read_file")
                start, end = _line_span(text, start_line, end_line)
                # Keep a line boundary before untouched code, even if omitted by the caller.
                if new_text and text[start:end].endswith(("\r", "\n")) and not new_text.endswith(("\r", "\n")):
                    new_text += "\n"
            else:
                needle = _normalize(old_text)
                # A lookahead also sees overlapping occurrences. Treat CRLF as a single boundary.
                pattern = r"(?:\r\n|(?<!\r)\n|\r(?!\n))".join(re.escape(line) for line in needle.split("\n"))
                matches = re.finditer(f"(?=({pattern}))", text)
                sample = list(islice(matches, EDIT_MATCH_LOCATIONS))
                if len(sample) != 1:
                    return {"ok": False, "error_type": "edit_conflict",
                            "error": "Expected one exact match. Use unique context or a versioned line range.",
                            "sha256": observed, "matches": len(sample) + sum(1 for _ in matches),
                            "match_lines": [_normalize(text[:m.start()]).count("\n") + 1 for m in sample]}
                start, end = sample[0].span(1)
            matched = text[start:end]
            newline = _newline(matched if "\n" in matched or "\r" in matched else text)
            replacement = _normalize(new_text).replace("\n", newline)
            data = bom + (text[:start] + replacement + text[end:]).encode(codec)
            if target.read_bytes() != original:
                continue
            if data != original:
                _atomic_write(target, data)
            return {"path": path, "sha256": hashlib.sha256(data).hexdigest(),
                    "changed": data != original, "rebased": False}
        return {"ok": False, "error_type": "edit_conflict", "error": "File changed during edit. Read the current file and retry."}


def write_file(
    path: str, content: str, encoding: str | None = None,
    expected_sha256: str = "", *, create_only: bool = False,
) -> dict[str, Any]:
    if create_only and expected_sha256:
        raise ValueError("create_only and expected_sha256 are mutually exclusive")
    target = Path(path).expanduser() if create_only else resolve_path(path)
    exists = not create_only and target.exists()
    original = target.read_bytes() if exists else b""
    if expected_sha256 and hashlib.sha256(original).hexdigest() != expected_sha256:
        return {"ok": False, "error_type": "edit_conflict", "error": "Read the current file before overwriting it."}
    text, codec, bom = _decode(original, encoding)
    data = bom + _normalize(content).replace("\n", _newline(text)).encode(codec)
    changed = not exists or data != original
    if changed:
        try:
            _atomic_write(target, data, create_only=create_only)
        except FileExistsError:
            if not create_only:
                raise
            return {"ok": False, "error_type": "file_exists", "path": path, "changed": False,
                    "error": "Destination already exists. Nothing was overwritten."}
    return {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "changed": changed}


class WriteFileTool(FileMutationTool):
    @override
    def _run(
        self, path: str, content: str, encoding: str | None = None,
        expected_sha256: str = "", create_only: bool = False,
    ) -> dict[str, Any]:
        return write_file(path, content, encoding, expected_sha256, create_only=create_only)


class ApplyPatchTool(FileMutationTool):
    @override
    def _run(self, patch: str, strip: int | None = None, path: str = ".") -> dict[str, Any]:
        cwd = resolve_path(path)
        if patch.lstrip("\r\n").startswith("*** Begin Patch"):
            from aiive.tools.structured_patch import to_unified_diff

            if strip is not None:
                raise ValueError("Omit strip for *** Begin Patch")
            patch = to_unified_diff(cwd, patch)
            strip = 1
        if strip is None:
            strip = int(bool(re.search(r"^(?:diff --git a/|--- a/|\+\+\+ b/)", patch, re.M)))
        argv = ["git", "apply", f"-p{strip}", "--recount", "--whitespace=nowarn"]
        diff = (patch.rstrip("\n") + "\n").encode("utf-8")
        environment = {**worker_subprocess_env(), "GIT_CEILING_DIRECTORIES": str(cwd.parent)}
        check = subprocess.run([*argv, "--numstat", "-z", "-"], input=diff, cwd=cwd, env=environment,
                               capture_output=True, timeout=30)
        if check.returncode:
            return {"ok": False, "error": check.stderr.decode("utf-8", errors="replace"), "changed": False}
        files = iter(check.stdout.decode("utf-8", errors="surrogateescape").split("\0"))
        targets = []
        for entry in filter(None, files):
            _, _, relative = entry.split("\t", 2)
            names = [relative] if relative else [next(files), next(files)]
            for name in names:
                target = (cwd / name).resolve()
                targets.append(str(target))
        if not targets:
            return {"ok": False, "changed": False, "error_type": "patch_no_targets",
                    "error": "Git found no target files. Check the patch directory, paths and strip count."}
        proc = subprocess.run(
            [*argv, "-"], input=diff, cwd=cwd, env=environment, capture_output=True, timeout=30,
        )
        return {"ok": proc.returncode == 0, "changed": proc.returncode == 0,
                "paths": list(dict.fromkeys(targets)) if proc.returncode == 0 else [],
                "exit_code": proc.returncode, "error": proc.stderr.decode("utf-8", errors="replace")}
