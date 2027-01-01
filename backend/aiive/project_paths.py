from __future__ import annotations

import os
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version
from importlib.util import find_spec
from pathlib import Path
from typing import Any
from uuid import UUID

PUBLISHER_ENV_KEYS = frozenset({
    "AIIVE_HTTP_CREDENTIALS",
    "AIIVE_GITHUB_PUBLISHER_SECRET", "AIIVE_GITHUB_PUBLISHER_URL",
    "AIIVE_GITHUB_APP_PRIVATE_KEY_FILE", "AIIVE_GITHUB_APP_ID", "AIIVE_GITHUB_INSTALLATION_ID",
})


def source_root() -> Path:
    """Resolve the checkout from configuration or project markers at the launch cwd."""
    configured = os.environ.get("AIIVE_SOURCE_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    cwd = Path.cwd().resolve()
    for root in (cwd, *cwd.parents):
        if root.name == "app" and root.parent.name in {"A", "B"} and root.parent.parent.name == "slots":
            return root.parent.parent.parent
        if (root / "pyproject.toml").is_file() and (root / "backend" / "aiive").is_dir():
            return root
    return cwd


def slots_root() -> Path:
    return Path(os.environ.get("AIIVE_SLOTS_ROOT") or source_root() / "slots").expanduser().resolve()


def runtime_root() -> Path:
    return Path(os.environ.get("AIIVE_RUNTIME_DIR") or slots_root().parent / "runtime").expanduser().resolve()


def task_checkout(task: Any) -> dict[str, Any]:
    return (task.task_state or {}).get("development_workspace") or {}


def scratch_root() -> Path:
    from aiive.storage.data_paths import data_root

    return data_root() / "task-scratch"


def task_scratch(task: Any) -> Path | None:
    """New managed tasks start outside Git. Resumed legacy tasks keep their original cwd."""
    state = task.task_state or {}
    if state.get("default_directory") != "task" or state.get("development_started") or task_checkout(task):
        return None
    return scratch_root() / str(UUID(task.id))


def worker_cwd(checkout: str = "") -> Path:
    """Shared base for local Worker paths, including omitted directory arguments."""
    if checkout:
        return Path(checkout)
    return source_root() if os.environ.get("AIIVE_MANAGED_SOURCE_BRANCH") else Path.cwd()


def worker_shell_defaults(checkout: str = "") -> tuple[Path, str | None]:
    """Keep the slot on the host interpreter only. Python searches cwd before PYTHONPATH."""
    cwd = worker_cwd(checkout)
    pythonpath = str(cwd / "backend") if os.environ.get("AIIVE_MANAGED_SOURCE_BRANCH") else os.environ.get("PYTHONPATH")
    return cwd, pythonpath


# Only execution dependencies cross the service / Worker boundary. Task-specific
# overrides are applied by the shell after this, MCP uses its own declared keys.
_WORKER_ENV = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE",
    "TERM", "TZ", "TMP", "TMPDIR", "TEMP", "SYSTEMROOT", "WINDIR", "USERPROFILE",
    "HOMEDRIVE", "HOMEPATH", "PATHEXT", "COMSPEC", "APPDATA", "LOCALAPPDATA",
    "CI", "JAVA_HOME", "ANDROID_HOME", "ANDROID_SDK_ROOT",
    "VIRTUAL_ENV", "PYTHONPATH", "PYTHONUTF8", "PYTHONIOENCODING", "PYTHONDONTWRITEBYTECODE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "GIT_SSL_CAINFO",
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
    "AIIVE_SOURCE_ROOT",
})


def worker_subprocess_env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key.upper() in _WORKER_ENV}
    # Preserve managed checkout ownership and routing, never credential helpers or extraHeader.
    count = 0
    for index in range(int(os.environ.get("GIT_CONFIG_COUNT") or 0)):
        key = os.environ.get(f"GIT_CONFIG_KEY_{index}", "")
        if key.lower() in {"safe.directory", "http.proxy", "http.https://github.com/.proxy"}:
            env[f"GIT_CONFIG_KEY_{count}"] = key
            env[f"GIT_CONFIG_VALUE_{count}"] = os.environ[f"GIT_CONFIG_VALUE_{index}"]
            count += 1
    if count:
        env["GIT_CONFIG_COUNT"] = str(count)
    return env


def checkout_identity(root: Path) -> dict[str, Any]:
    """Report checkout provenance separately from the running build. Never expose remote URLs."""
    from aiive.task_runtime.worktree import run_git

    if not (root / ".git").exists():
        return {"state": "not_repository"}
    try:
        head = run_git(["rev-parse", "--verify", "HEAD"], root, check=True).stdout.strip()
        status = run_git(["--no-optional-locks", "status", "--porcelain", "--untracked-files=normal"],
                         root, check=True)
        branch = run_git(["symbolic-ref", "--quiet", "--short", "HEAD"], root, check=False)
    except (OSError, subprocess.SubprocessError):
        return {"state": "unavailable"}
    return {"state": "dirty" if status.stdout else "clean", "head": head,
            "branch": branch.stdout.strip() or None}


def runtime_identity(workspace: dict[str, Any] | None = None) -> dict[str, Any]:
    from aiive.runtime.system_contract import stable_contract_audit
    from aiive.selfdev.development import development_status
    from aiive.supervisor.slot_manager import SlotManager

    package = find_spec("aiive")
    module = find_spec("aiive.runtime.system_contract")
    source = Path(workspace["path"]) if workspace else source_root()
    package_path = Path(package.origin).resolve() if package and package.origin else None
    app_root = package_path.parents[2] if package_path and package_path.parent.parent.name == "backend" else None
    manager = SlotManager()
    try:
        pointer = (manager.runtime_dir / "active_slot").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        pointer = None
    active = pointer if pointer in {"A", "B"} else None
    actual_slot = next(
        (slot for slot in ("A", "B") if app_root == (manager.base_dir / slot / "app").resolve()),
        None,
    )
    matches = actual_slot == active if actual_slot and active else None
    deployment_state = "unknown"
    if matches is not None:
        deployment_state = "loaded_active_slot" if matches else "restart_required"
    elif app_root == source and not os.environ.get("AIIVE_SLOT"):
        deployment_state = "standalone_source"
    managed = os.environ.get("AIIVE_MANAGED_BY_SUPERVISOR") == "1"
    slot_version = os.environ.get("AIIVE_LOADED_SLOT_VERSION") if actual_slot == os.environ.get("AIIVE_SLOT") else None
    slot_revision = os.environ.get("AIIVE_LOADED_SLOT_REVISION") if slot_version else None
    try:
        package_version = version("aiive")
    except PackageNotFoundError:
        package_version = None
    return {
        "canonical_source_root": str(source),
        "source_checkout": checkout_identity(source),
        "development": development_status(workspace) if workspace else development_status(),
        "mode": "supervisor" if managed else "standalone",
        "loaded_slot": actual_slot,
        "runtime_app_root": str(app_root) if app_root else None,
        "active_slot_pointer": active,
        "loaded_slot_matches_active": matches,
        "deployment_state": deployment_state,
        "package_version": package_version,
        "loaded_slot_version": slot_version,
        "loaded_slot_revision": slot_revision,
        "loaded_source_commit": os.environ.get("AIIVE_LOADED_SOURCE_COMMIT") if slot_version else None,
        "pid": os.getpid(),
        "parent_pid": os.getppid(),
        "python": sys.executable,
        "pythonpath": os.environ.get("PYTHONPATH", ""),
        "python_module_search_path": list(sys.path),
        "package_path": package.origin if package else None,
        "system_contract_module": module.origin if module else None,
        **stable_contract_audit(),
    }


def slot_environment(app: Path, slot: str, *, slots: Path, runtime: Path) -> dict[str, str]:
    from aiive.storage.data_paths import data_root
    from aiive.supervisor.slot_manager import SlotManager

    manifest = SlotManager(base_dir=slots).read_manifest(app.parent)
    return {
        "AIIVE_SOURCE_ROOT": str(source_root()),
        "AIIVE_ENV_FILE": os.environ.get("AIIVE_ENV_FILE") or str(source_root() / ".env"),
        "AIIVE_SLOTS_ROOT": str(slots.resolve()),
        "AIIVE_RUNTIME_DIR": str(runtime.resolve()),
        "AIIVE_RUNTIME_APP_ROOT": str(app.resolve()),
        "AIIVE_DATA_DIR": str(data_root()),
        "AIIVE_SLOT": slot,
        "AIIVE_LOADED_SLOT_VERSION": str(manifest.get("version") or ""),
        "AIIVE_LOADED_SLOT_REVISION": str(manifest.get("workspace_hash") or manifest.get("snapshot_fingerprint") or ""),
        "AIIVE_LOADED_SOURCE_COMMIT": str(manifest.get("source_commit") or ""),
        "PYTHONPATH": str((app / "backend").resolve()),
    }
