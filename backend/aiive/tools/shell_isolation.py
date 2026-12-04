"""Filesystem and process isolation for the protected candidate's Bash command."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from aiive.project_paths import slots_root, source_root


def isolated_argv(
    workspace: str, cwd: str, argv: list[str], *, network: bool,
    read_only: bool = False, protect_git: bool = True,
) -> list[str]:
    bubblewrap = shutil.which("bwrap") if sys.platform.startswith("linux") else None
    if not bubblewrap:
        raise ValueError("candidate_shell_isolation_unavailable: requires Linux with Bubblewrap (bwrap)")
    root = Path(workspace).resolve(strict=True)
    source, slots = source_root(), slots_root()
    if not Path(cwd).is_relative_to(root) or any(
        path.is_relative_to(root) for path in (source, slots)
    ) or root.is_relative_to(slots) or (protect_git and not (root / ".git").is_file()):
        raise ValueError("candidate_shell_workspace_invalid")
    git_link = str(root / ".git")
    return [
        bubblewrap, "--unshare-all", *(["--share-net"] if network else []),
        "--unshare-user", "--disable-userns", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
        "--ro-bind", "/", "/", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/dev/shm",
        # Unix sockets for host services are commonly under /run.
        *([] if root.is_relative_to("/run") else ["--tmpfs", "/run"]),
        "--ro-bind" if read_only else "--bind", str(root), str(root),
        *(["--ro-bind", git_link, git_link] if protect_git else []),
        "--chdir", cwd, "--", *argv,
    ]


def validation_environment(env: dict[str, str]) -> dict[str, str]:
    # Candidate checks receive the toolchain and their own disposable application state.
    allowed = {
        "PATH", "LANG", "LC_ALL", "LC_CTYPE", "CI", "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT",
        "PYTHONIOENCODING", "PYTHONPATH", "DATABASE_URL", "AIIVE_SOURCE_ROOT", "AIIVE_DATA_DIR",
        "AIIVE_SLOTS_ROOT", "AIIVE_RUNTIME_DIR", "AIIVE_RUNTIME_APP_ROOT", "AIIVE_TEST_CLEANUP_REPORT_ROOT",
        "AIIVE_ENV_FILE", "AIIVE_MEMORY_VECTOR_ENABLED", "AIIVE_TOOL_DISCOVERY_VECTOR_ENABLED",
    }
    return {**{key: value for key, value in env.items() if key in allowed},
            "HOME": "/dev/shm", "XDG_CACHE_HOME": "/dev/shm", "TMPDIR": "/dev/shm",
            "LITELLM_LOCAL_MODEL_COST_MAP": "true"}


def isolation_error(workspace: str, *, network: bool) -> str | None:
    """Check namespaces before accepting a background session or dispatching a shell."""
    try:
        argv = isolated_argv(workspace, workspace, ["/bin/true"], network=network)
        result = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return f"candidate_shell_isolation_unavailable: {error}"
    if result.returncode:
        return f"candidate_shell_isolation_unavailable: {result.stderr.strip()[:600]}"
    return None
