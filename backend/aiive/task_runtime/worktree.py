"""显式请求时为代码任务创建隔离 Git worktree。

Windows 下子进程默认按本地代码页（如 GBK）解码 git 输出，仓库路径含非 ASCII
字符时 reader 线程会 UnicodeDecodeError 并使 stdout 退化为 None；git 输出按
UTF-8 处理并容错解码，避免路径探测被本地化编码破坏。
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from aiive.project_paths import worker_subprocess_env

GIT_TIMEOUT_SECONDS = 30


def run_git(args: list[str], cwd: Path, *, check: bool) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=worker_subprocess_env(),
        check=check,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=GIT_TIMEOUT_SECONDS,
    )


class WorktreeIsolation:
    """管理共享对象库的任务检出，目录由任务 ID 与工作区标识确定。"""

    def __init__(self, repo_root: Path):
        self.repo_root: Path = repo_root.resolve()
        probe = run_git(["rev-parse", "--show-toplevel"], self.repo_root, check=False)
        if probe.returncode != 0 or Path(probe.stdout.strip()).resolve() != self.repo_root:
            raise ValueError("workspace_is_not_git_repository")

    @staticmethod
    def _safe_task_id(task_id: str) -> str:
        safe = re.sub(r"[^a-zA-Z0-9-]", "", task_id)[:36]
        if not safe:
            raise ValueError("invalid_task_id")
        return safe

    @classmethod
    def storage_key(cls, task_id: str, workspace_id: str = "backend") -> str:
        safe = cls._safe_task_id(task_id)
        if workspace_id == "backend":
            return safe
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,35}", workspace_id):
            raise ValueError("invalid_workspace_id")
        return f"{safe}--{workspace_id}"

    @classmethod
    def path_for(cls, task_id: str, workspace_id: str = "backend") -> Path:
        from aiive.storage.data_paths import data_path

        from aiive.storage.data_paths import data_root

        directory = data_path("task-worktrees")
        if directory != data_root() / "task-worktrees":
            raise ValueError("managed_worktree_directory_is_aliased")
        return directory / cls.storage_key(task_id, workspace_id)

    def is_registered_worktree(self, destination: Path) -> bool:
        if not destination.is_dir():
            return False
        probe = run_git(["rev-parse", "--show-toplevel"], destination, check=False)
        return (
            probe.returncode == 0
            and bool(probe.stdout.strip())
            and Path(probe.stdout.strip()).resolve() == destination.resolve()
            and self._common_dir(destination) == self._common_dir(self.repo_root)
        )

    @staticmethod
    def _common_dir(path: Path) -> Path:
        return Path(run_git(["rev-parse", "--path-format=absolute", "--git-common-dir"], path, check=True).stdout.strip()).resolve()

    def create(self, task_id: str, base_ref: str = "HEAD", *, checkout: bool = True, workspace_id: str = "backend") -> Path:
        destination = self.path_for(task_id, workspace_id)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if self.is_registered_worktree(destination):
                return destination
            raise RuntimeError("worktree_destination_conflict")

        branch = f"aiive/task-{self.storage_key(task_id, workspace_id)}"
        branch_ref = f"refs/heads/{branch}"
        branch_probe = run_git(
            ["show-ref", "--verify", "--quiet", branch_ref], self.repo_root, check=False,
        )
        if branch_probe.returncode not in (0, 1):
            raise subprocess.CalledProcessError(
                branch_probe.returncode,
                branch_probe.args,
                output=branch_probe.stdout,
                stderr=branch_probe.stderr,
            )
        command = ["git", "-c", "core.hooksPath=/dev/null", "worktree", "add"]
        if not checkout:
            command.append("--no-checkout")
        if branch_probe.returncode == 1:
            command.extend(["-b", branch])
        command.extend([str(destination), branch if branch_probe.returncode == 0 else base_ref])
        run_git(command[1:], self.repo_root, check=True)
        return destination

    def remove(self, task_id: str, *, force: bool = False, workspace_id: str = "backend") -> None:
        destination = self.path_for(task_id, workspace_id)
        if not destination.exists():
            return
        if not self.is_registered_worktree(destination):
            raise ValueError("worktree_destination_conflict")
        flags = ["--force"] if force else []
        run_git(["worktree", "remove", *flags, str(destination)], self.repo_root, check=True)
        if force:
            run_git(["branch", "-D", f"aiive/task-{self.storage_key(task_id, workspace_id)}"], self.repo_root, check=False)
