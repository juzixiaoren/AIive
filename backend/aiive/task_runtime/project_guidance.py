"""Project instructions scoped to the workspace and directories the Worker touches."""
from __future__ import annotations

from pathlib import Path

from aiive.control.scope import blocked_local_path
from aiive.db.models import AgentTask
from aiive.task_runtime.workspace import backend_workspaces, discover_project_resources, effective_scope

MAX_GUIDANCE_FILES = 24
MAX_GUIDANCE_CHARS = 12_000


def _roots(task: AgentTask) -> list[Path]:
    workspaces = backend_workspaces(task)
    ready = [Path(item["path"]).resolve() for item in workspaces.values()
             if item.get("status") == "ready" and item.get("path")]
    if workspaces:
        return ready
    return list(dict.fromkeys(Path(item["root"]).resolve() for item in discover_project_resources(task)))


def remember_project_paths(task: AgentTask, paths: list[str]) -> None:
    if not paths:
        return
    scope = effective_scope(task)
    roots = _roots(task)
    state = dict(task.task_state or {})
    tracked = list(state.get("project_guidance_paths") or [])
    for value in paths:
        path = Path(value).resolve()
        directory = path if path.is_dir() else path.parent
        containing = [root for root in roots if directory.is_relative_to(root)]
        if not containing and scope.unrestricted_local:
            root = next((item for item in (directory, *directory.parents) if (item / ".git").exists()), directory)
            containing = [root]
        if containing:
            root = max(containing, key=lambda item: len(item.parts))
            for item in (root, *reversed([p for p in directory.parents if p.is_relative_to(root) and p != root]), directory):
                tracked.append(str(item / "AGENTS.md"))
    tracked = list(dict.fromkeys(tracked))[-MAX_GUIDANCE_FILES:]
    if tracked != state.get("project_guidance_paths", []):
        task.task_state = {**state, "project_guidance_paths": tracked}


def project_guidance(task: AgentTask) -> list[dict[str, str]]:
    scope = effective_scope(task)
    roots = _roots(task)
    candidates = [*(root / "AGENTS.md" for root in roots),
                  *(Path(value) for value in (task.task_state or {}).get("project_guidance_paths", []))]
    remaining = MAX_GUIDANCE_CHARS
    result = []
    for path in list(dict.fromkeys(candidates))[:MAX_GUIDANCE_FILES]:
        try:
            target = path.resolve()
            if (not target.is_file() or path.is_symlink() or blocked_local_path(target)
                    or not (scope.unrestricted_local or any(target.is_relative_to(root) for root in roots))):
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
