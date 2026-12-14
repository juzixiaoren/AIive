"""Project instructions discovered from the real paths a Worker touches."""
from __future__ import annotations

import re
from pathlib import Path

from aiive.db.models import AgentTask

MAX_GUIDANCE_FILES = 24
MAX_GUIDANCE_CHARS = 12_000


def enters_source_root(command: str, root: str) -> bool:
    """Recognize literal navigation to the known checkout for project guidance only."""
    path = re.escape(root.rstrip("/")) + "/?"
    return bool(re.match(rf"""^\s*cd\s+(?:--\s+)?(?:'{path}'|"{path}"|{path})\s*&&""", command))


def remember_project_paths(task: AgentTask, paths: list[str]) -> None:
    if not paths:
        return
    state = dict(task.task_state or {})
    tracked = list(state.get("project_guidance_paths") or [])
    for value in paths:
        path = Path(value).resolve()
        directory = path if path.is_dir() else path.parent
        root = next((item for item in (directory, *directory.parents) if (item / ".git").exists()), directory)
        for item in (root, *reversed([p for p in directory.parents if p.is_relative_to(root) and p != root]), directory):
            tracked.append(str(item / "AGENTS.md"))
    tracked = list(dict.fromkeys(tracked))[-MAX_GUIDANCE_FILES:]
    if tracked != state.get("project_guidance_paths", []):
        task.task_state = {**state, "project_guidance_paths": tracked}


def project_guidance(task: AgentTask) -> list[dict[str, str]]:
    candidates = [
        Path(value) for value in (task.task_state or {}).get("project_guidance_paths", [])
    ]
    remaining = MAX_GUIDANCE_CHARS
    result = []
    for path in list(dict.fromkeys(candidates))[:MAX_GUIDANCE_FILES]:
        try:
            target = path.resolve()
            if not target.is_file() or path.is_symlink():
                continue
            with target.open(encoding="utf-8-sig") as stream:
                text = stream.read(remaining + 1)
        except (OSError, ValueError):
            continue
        result.append({"path": str(path), "content": text[:remaining]})
        remaining -= len(text[:remaining])
        if not remaining:
            break
    return result
