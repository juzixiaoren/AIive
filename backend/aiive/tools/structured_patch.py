"""Translate explicit file operations to a single checked git apply input."""
from __future__ import annotations

import re
from pathlib import Path

from aiive.tools.page_limits import EDIT_MATCH_LOCATIONS, SEARCH_LINE_CHARS


def _update(name: str, original: list[str], body: list[str]) -> list[str]:
    result: list[str] = []
    cursor = 0
    pos = 0
    while pos < len(body):
        # Consecutive anchors narrow the search in order, e.g. class then method.
        start = cursor
        while pos < len(body) and (body[pos] == "@@" or body[pos].startswith("@@ ")):
            anchor = body[pos][2:].strip()
            pos += 1
            if anchor:
                location = next((i for i in range(start, len(original)) if original[i].strip() == anchor), None)
                if location is None:
                    raise ValueError(f"{name}: Missing @@ anchor after line {start}: {anchor}")
                start = location
        before: list[str] = []
        after: list[str] = []
        while pos < len(body) and not body[pos].startswith(("@@", "***")):
            line = body[pos]
            pos += 1
            if not line or line[0] not in " +-":
                raise ValueError("Prefix each Update File line with space, + or -")
            if line[0] != "+":
                before.append(line[1:])
            if line[0] != "-":
                after.append(line[1:])
        at_end = pos < len(body) and body[pos] == "*** End of File"
        if at_end:
            pos += 1
        if not before:
            raise ValueError("Update File requires existing context or removed lines")
        last = len(original) - len(before)
        matches = [i for i in range(start, last + 1)
                   if (not at_end or i == last) and original[i:i + len(before)] == before]
        if len(matches) != 1:
            if matches:
                locations = ", ".join(str(i + 1) for i in matches[:EDIT_MATCH_LOCATIONS])
                raise ValueError(f"{name}: {len(matches)} matches at lines {locations}. Supply unique context.")
            # Locate stale context for diagnostics only, never for a fuzzy write.
            for offset in dict.fromkeys((0, len(before) - 1)):
                marker = before[offset]
                if not marker.strip() or original.count(marker) != 1:
                    continue
                line = original.index(marker) - offset
                if line < start:
                    continue
                for index, expected in enumerate(before, line):
                    if index >= len(original) or original[index] != expected:
                        actual = original[index][:SEARCH_LINE_CHARS] if index < len(original) else "<EOF>"
                        raise ValueError(
                            f"{name}: Context starting at line {line + 1} differs at line {index + 1}. "
                            + f"Current line: {actual!r}. Read this range and retry."
                        )
            raise ValueError(f"{name}: No exact match after line {start}. Refresh this file and check whitespace.")
        result.extend(original[cursor:matches[0]])
        result.extend(after)
        cursor = matches[0] + len(before)
    result.extend(original[cursor:])
    return result


def _diff_lines(lines: list[str], sign: str, newline: str, terminated: bool) -> str:
    if not lines:
        return ""
    data = newline.join(sign + line for line in lines)
    return data + (newline if terminated else "\n\\ No newline at end of file\n")


def to_unified_diff(cwd: Path, patch: str) -> str:
    """Resolve exact anchors before any writes. Git checks the original again on apply."""
    lines = patch.replace("\r\n", "\n").strip("\n").split("\n")
    if lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch" or len(lines) < 3:
        raise ValueError("Expected *** Begin Patch, file operations and *** End Patch")
    diffs = []
    seen = set()
    pos = 1
    while pos < len(lines) - 1:
        header = re.fullmatch(r"\*\*\* (Add|Delete|Update) File: (.+)", lines[pos])
        if not header:
            raise ValueError("Expected *** Add File:, *** Delete File: or *** Update File:")
        operation, name = header.groups()
        path = Path(name)
        if path.is_absolute():
            if not path.is_relative_to(cwd):
                raise ValueError(f"{name} is outside patch directory {cwd}. Set path to the intended directory.")
            path = path.relative_to(cwd)
        target = cwd / path
        if (not path.parts or path.anchor or ".." in path.parts or ".git" in path.parts
                or name != name.strip() or any(c in path.as_posix() for c in '\t\r\0\\"')
                or target.resolve() != target or target in seen):
            raise ValueError(f"{name}: Expected a unique file inside {cwd} without symlinks")
        name = path.as_posix()
        seen.add(target)
        pos += 1
        start = pos
        while pos < len(lines) - 1 and (not lines[pos].startswith("***") or lines[pos] == "*** End of File"):
            pos += 1
        body = lines[start:pos]
        old: list[str] = []
        new: list[str] = []
        left, right = f"a/{name}", f"b/{name}"
        mode = ""
        newline = "\n"
        terminated = True
        if operation == "Add":
            if target.exists() or any(not line.startswith("+") for line in body):
                raise ValueError("Add File needs a new path and + prefixed lines")
            new = [line[1:] for line in body]
            mode, left = "new file mode 100644\n", "/dev/null"
        else:
            if not target.is_file():
                raise ValueError(f"Regular file required: {name}")
            text = target.read_bytes().decode("utf-8")
            if "\0" in text or ("\r\n" in text and "\n" in text.replace("\r\n", "")):
                raise ValueError("Use Unified Diff for binary or mixed line endings")
            newline = "\r\n" if "\r\n" in text else "\n"
            terminated = text.endswith("\n")
            old = text.removesuffix(newline).split(newline) if text else []
            if operation == "Delete":
                if body:
                    raise ValueError("Delete File takes no body")
                mode, right = "deleted file mode 100644\n", "/dev/null"
            else:
                new = _update(name, old, body)
                if new == old:
                    raise ValueError("Update File contains no changes")
        diff = f"diff --git a/{name} b/{name}\n{mode}"
        if old or new:
            diff += f"--- {left}\n+++ {right}\n@@ -{int(bool(old))},{len(old)} +{int(bool(new))},{len(new)} @@\n"
            diff += _diff_lines(old, "-", newline, terminated) + _diff_lines(new, "+", newline, terminated)
        diffs.append(diff)
    return "".join(diffs)
