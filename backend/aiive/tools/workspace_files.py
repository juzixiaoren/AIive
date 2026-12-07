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
from pathlib import Path
from typing import Any, override

from aiive.context.run_context import RunContext
from aiive.tools.base import BaseTool, ToolError, ToolExecutionContext


def workspace_path(ctx: RunContext | None, path: str = ".") -> Path:
    from aiive.control.scope import blocked_local_path
    from aiive.task_runtime.workspace import default_worker_directory

    if not ctx or not (ctx.task_workspace or ctx.unrestricted_local):
        raise ValueError("task_workspace_required")
    root = Path(ctx.task_workspace or default_worker_directory()).resolve()
    target = (root / Path(path).expanduser()).resolve()
    if blocked_local_path(target):
        raise ValueError(f"protected_system_path:{target}")
    if ctx.task_workspace and not target.is_relative_to(root):
        raise ValueError(f"path_outside_task_workspace:{target}; root={root}")
    if ctx.canonical_source_root and (root / ".git").is_file() and target == root / ".git":
        raise ValueError("workspace_git_metadata_is_managed")
    return target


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
    path: Path, *, start_line: int = 1, end_line: int | None = None,
    char_offset: int = 0, byte_offset: int | None = None, byte_length: int = 8000,
    limit: int = 8000, encoding: str | None = None,
) -> dict[str, Any]:
    if not path.is_file():
        raise ValueError("regular_file_required")
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("regular_file_required")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        result = {"path": str(path), "size": info.st_size, "mtime_ns": info.st_mtime_ns, "sha256": digest}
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
                return {**result, **_text_page(content, start_line, end_line, char_offset, limit), "encoding": codec}
        except (LookupError, UnicodeDecodeError):
            return {**result, "ok": False, "error": "Use byte_offset or specify the file encoding"}


def _text_page(content: io.TextIOWrapper, start: int, end: int | None, offset: int, limit: int) -> dict[str, Any]:
    if end is not None and end < start:
        raise ValueError("end_line_before_start_line")
    line, column, next_line, next_column = 1, 0, start, offset
    parts: list[str] = []
    remaining = limit
    complete = True
    while chunk := content.readline(65536):
        if len(chunk) == 65536 and chunk.endswith("\r"):
            position = content.tell()
            if content.read(1) == "\n":
                chunk += "\n"
            else:
                content.seek(position)
        ends_line = chunk.endswith(("\n", "\r"))
        in_range = line >= start and (end is None or line <= end)
        if in_range:
            skip = max(0, offset - column) if line == start else 0
            piece = chunk[skip:]
            if len(piece) > remaining:
                complete = False
            if piece and remaining > 0:
                taken = piece[:remaining]
                parts.append(taken)
                remaining -= len(taken)
                next_line = line + int(ends_line and len(taken) == len(piece))
                next_column = 0 if next_line > line else column + skip + len(taken)
        if ends_line:
            line, column = line + 1, 0
        else:
            column += len(chunk)
    line_count = line - int(column == 0)
    return {"content": "".join(parts), "start_line": start, "line_count": line_count,
            "complete": complete, "eof": complete and (end is None or end >= line_count),
            "next_start_line": next_line, "next_char_offset": next_column}


def _normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _newline(text: str) -> str:
    match = re.search(r"\r\n|\n|\r", text)
    return match.group() if match else "\n"


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            if mode is not None:
                temporary.chmod(mode)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


class ReadFileTool(BaseTool):
    @override
    def _run(self, path: str, ctx: RunContext | None = None, **ranges: Any) -> dict[str, Any]:
        return read_page(workspace_path(ctx, path), **ranges)


class ListFilesTool(BaseTool):
    @override
    def _run(
        self, path: str = ".", pattern: str = "*", recursive: bool = False,
        offset: int = 0, limit: int = 100, ctx: RunContext | None = None,
    ) -> dict[str, Any]:
        root = workspace_path(ctx, path)
        rows = _entries(root, pattern, recursive=recursive)
        items = [{"path": str(item), "type": "directory" if item.is_dir() else "file"}
                 for item in rows]
        return _listing_page(root, items, offset, limit)


class SearchFilesTool(BaseTool):
    @override
    def _run(
        self, query: str, path: str = ".", pattern: str = "*", case_sensitive: bool = False,
        offset: int = 0, limit: int = 50, ctx: RunContext | None = None,
    ) -> dict[str, Any]:
        from itertools import islice

        root = workspace_path(ctx, path)
        needle = query if case_sensitive else query.casefold()

        def matches():
            for item in _entries(root, pattern, recursive=True):
                try:
                    if not item.is_file() or item.stat().st_size > 4 * 1024 * 1024:
                        continue
                    with item.open(encoding="utf-8") as text:
                        for line_no, line in enumerate(text, 1):
                            if needle in (line if case_sensitive else line.casefold()):
                                yield {"path": str(item), "line": line_no, "preview": line.rstrip()[:400]}
                except (OSError, UnicodeDecodeError):
                    continue

        window = list(islice(matches(), offset, offset + limit + 1))
        return {"root": str(root), "items": window[:limit], "next_offset": offset + limit if len(window) > limit else None}


def _entries(root: Path, pattern: str, *, recursive: bool):
    from aiive.control.scope import blocked_local_path

    if not root.is_dir():
        raise ValueError(f"directory_required:{root}")
    remaining = 10_000
    for directory, subdirs, files in os.walk(root, followlinks=False):
        base = Path(directory)
        subdirs[:] = sorted(name for name in subdirs if name != ".git" and not (base / name).is_symlink()
                           and not blocked_local_path(base / name))
        for name in sorted(subdirs + files):
            remaining -= 1
            if remaining < 0:
                raise ValueError("search_scope_too_large: choose a narrower directory")
            target = base / name
            if name != ".git" and not target.is_symlink() and not blocked_local_path(target) and (
                fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(target.relative_to(root).as_posix(), pattern)
            ):
                yield target
        if not recursive:
            break


def _listing_page(root: Path, items: list[dict[str, Any]], offset: int, limit: int) -> dict[str, Any]:
    return {"root": str(root), "items": items[offset:offset + limit],
            "next_offset": offset + limit if offset + limit < len(items) else None}


class WorkspaceMutationTool(BaseTool, ABC):
    @override
    def normalize_error(self, error: Exception, context: ToolExecutionContext) -> ToolError:
        if isinstance(error, (OSError, ValueError, LookupError)):
            return ToolError("workspace_file_error", str(error), retry_hint="correct_arguments")
        return super().normalize_error(error, context)


class EditFileTool(WorkspaceMutationTool):
    @override
    def _run(
        self, path: str, old_text: str, new_text: str, expected_sha256: str = "",
        encoding: str | None = None, ctx: RunContext | None = None,
    ) -> dict[str, Any]:
        target = workspace_path(ctx, path)
        for _ in range(3):
            original = target.read_bytes()
            observed = hashlib.sha256(original).hexdigest()
            if expected_sha256 and expected_sha256 != observed:
                return {"ok": False, "error_type": "edit_conflict", "sha256": observed,
                        "error": "File changed after the supplied SHA256. Read it and retry."}
            text, codec, bom = _decode(original, encoding)
            # Match line endings without normalizing untouched bytes in the file.
            needle = _normalize(old_text)
            pattern = r"(?:\r\n|\n|\r)".join(re.escape(line) for line in needle.split("\n"))
            matches = list(re.finditer(pattern, text)) if needle else []
            if len(matches) != 1:
                return {"ok": False, "error_type": "edit_conflict",
                        "error": "Expected one exact match in the current file. Read it and select a unique anchor.",
                        "sha256": observed, "matches": len(matches)}
            match = matches[0]
            replacement = _normalize(new_text).replace("\n", _newline(match.group() or text))
            if "\n" not in needle:
                replacement = _normalize(new_text).replace("\n", _newline(text))
            data = bom + (text[:match.start()] + replacement + text[match.end():]).encode(codec)
            if target.read_bytes() != original:
                continue
            if data != original:
                _atomic_write(target, data)
            return {"path": path, "sha256": hashlib.sha256(data).hexdigest(),
                    "changed": data != original, "rebased": False}
        return {"ok": False, "error_type": "edit_conflict", "error": "File changed during edit. Read the current file and retry."}


def write_workspace_file(
    path: str, content: str, encoding: str | None = None,
    expected_sha256: str = "", ctx: RunContext | None = None,
) -> dict[str, Any]:
    target = workspace_path(ctx, path)
    exists = target.exists()
    original = target.read_bytes() if exists else b""
    if expected_sha256 and hashlib.sha256(original).hexdigest() != expected_sha256:
        return {"ok": False, "error_type": "edit_conflict", "error": "Read the current file before overwriting it."}
    text, codec, bom = _decode(original, encoding)
    data = bom + _normalize(content).replace("\n", _newline(text)).encode(codec)
    changed = not exists or data != original
    if changed:
        _atomic_write(target, data)
    return {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "changed": changed}


class WriteFileTool(WorkspaceMutationTool):
    @override
    def _run(
        self, path: str, content: str, encoding: str | None = None,
        expected_sha256: str = "", ctx: RunContext | None = None,
    ) -> dict[str, Any]:
        return write_workspace_file(path, content, encoding, expected_sha256, ctx)


class ApplyPatchTool(WorkspaceMutationTool):
    @override
    def _run(self, patch: str, strip: int | None = None, ctx: RunContext | None = None, path: str = ".") -> dict[str, Any]:
        from aiive.task_runtime.workspace import protected_path

        cwd = workspace_path(ctx, path)
        if strip is None:
            strip = int(bool(re.search(r"^(?:diff --git a/|--- a/|\+\+\+ b/)", patch, re.M)))
        argv = ["git", "apply", f"-p{strip}", "--recount", "--whitespace=nowarn"]
        diff = (patch.rstrip("\n") + "\n").encode("utf-8")
        environment = {**os.environ, "GIT_CEILING_DIRECTORIES": str(cwd.parent)}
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
                target = workspace_path(ctx, str(cwd / name))
                if not target.is_relative_to(cwd) or protected_path(target) and not (ctx and ctx.canonical_source_root):
                    raise ValueError(f"patch_target_outside_workspace:{target}")
                targets.append(str(target))
        proc = subprocess.run(
            [*argv, "-"], input=diff, cwd=cwd, env=environment, capture_output=True, timeout=30,
        )
        return {"ok": proc.returncode == 0, "changed": proc.returncode == 0 and bool(targets),
                "paths": list(dict.fromkeys(targets)) if proc.returncode == 0 else [],
                "exit_code": proc.returncode, "error": proc.stderr.decode("utf-8", errors="replace")}
