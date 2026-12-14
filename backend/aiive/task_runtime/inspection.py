"""Read-only progress telemetry. Never used to authorize Shell or to stop a task."""
from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from aiive.tools.shell_policy import classify_shell_command

_READERS = {"read_file", "read_text_file", "list_files", "search_files"}
_REFERENCES = {"task_search_capabilities", "task_describe_capability", "read_task_artifact", "read_task_evidence"}
_WRITERS = {"write_file", "edit_file", "apply_patch"}
_CD = re.compile(r"""^\s*cd\s+(?:--\s+)?(?P<path>'[^']+'|"[^"$]+"|[\w./~-]+)\s*&&\s*""")
_REVIEW_AFTER = 8


def enters_source_root(command: str, root: str) -> bool:
    """Only recognize literal navigation to the known checkout for project guidance."""
    match = _CD.match(command)
    return bool(match and match["path"].strip("'\"").rstrip("/") == root.rstrip("/"))


def _inspection(name: str, args: dict[str, Any]) -> bool:
    if name in _READERS:
        return True
    if name != "run_shell" or args.get("background"):
        return False
    # 'cd /source && sed ...' is a common navigation pattern. Strip only for
    # telemetry; the broker must continue to classify the complete command.
    command = _CD.sub("", str(args.get("command") or ""), count=1)
    try:
        return bool(command) and classify_shell_command(command).read_only
    except (ValueError, IndexError):
        return False


def inspection_review(
    history: list[BaseMessage], tools: list[dict[str, Any]], *, read_only: bool,
) -> dict[str, int] | None:
    """Inspect paired, visible receipts since the last input or non-reading action."""
    if read_only or not any(t.get("function", {}).get("name") in _WRITERS for t in tools):
        return None
    reads = failures = truncated = 0
    latest_batch = None
    receipts: dict[str, ToolMessage] = {}
    for message in reversed(history):
        if isinstance(message, HumanMessage):
            break
        if isinstance(message, ToolMessage):
            receipts[message.tool_call_id] = message
        if not isinstance(message, AIMessage):
            continue
        stop = False
        for call in reversed(message.tool_calls):
            name = call["name"]
            if name in _REFERENCES:
                continue
            result = receipts.get(str(call["id"]))
            if result is None or result.name != name or not _inspection(name, call["args"]):
                stop = True
                break
            reads += 1
            failures += int(result.status == "error")
            if isinstance(result.content, str):
                try:
                    data = json.loads(result.content)
                except (ValueError, RecursionError):
                    continue
                truncated += int(isinstance(data, dict) and data.get("truncated") is True)
        if latest_batch is None:
            latest_batch = reads
            if not latest_batch:
                return None
        if stop:
            break
    # A single parallel batch can cross a checkpoint without landing on it.
    if not latest_batch or reads // _REVIEW_AFTER == (reads - latest_batch) // _REVIEW_AFTER:
        return None
    return {"reads": reads, "errors": failures, "truncated": truncated}
