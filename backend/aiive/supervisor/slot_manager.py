"""
槽位管理模块。

实现 A/B 双槽位（slot）管理系统，支持蓝绿部署模式。
每个槽位包含独立的代码副本和版本 manifest，通过活跃槽位文件进行切换。
提供槽位初始化、状态查询、活跃槽位读写和 manifest 校验功能。
"""

import hashlib
import json
import logging
import os
import shutil
import tempfile

from aiive.project_paths import runtime_root, slots_root
from uuid import uuid4

logger = logging.getLogger(__name__)
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SLOTS_ROOT = slots_root()
ACTIVE_SLOT_FILE = runtime_root() / "active_slot"

@dataclass
class SlotInfo:
    """槽位信息数据类。"""
    name: str  # 槽位名称："A" 或 "B"
    root: Path  # 槽位根目录
    active: bool  # 是否为当前活跃槽位
    manifest: dict[str, Any] = field(default_factory=dict)  # 版本 manifest 内容
    manifest_checksum: str = ""  # manifest 的 SHA-256 校验和（前16位）


class SlotManager:
    """A/B 槽位管理器，负责槽位的创建、查询和切换。"""

    def __init__(self, base_dir: Path | None = None):
        """
        初始化槽位管理器。

        参数:
            base_dir: 槽位基础目录，默认使用 SLOTS_ROOT。
        """
        self._base_dir: Path = base_dir.resolve() if base_dir else slots_root()
        self._active_file: Path = base_dir.parent / "runtime" / "active_slot" if base_dir else runtime_root() / "active_slot"

    @property
    def base_dir(self) -> Path:
        """槽位根目录（A/B 所在目录）。"""
        return self._base_dir

    @property
    def runtime_dir(self) -> Path:
        """运行时目录：与 active_slot 标记文件同级。"""
        return self._active_file.parent

    def active_app_root(self) -> Path:
        return (self.base_dir / self.get_active_slot() / "app").resolve()

    def has_local_slot_paths(self, name: str) -> bool:
        root = self.base_dir / name
        expected = self.base_dir.resolve() / name
        return root.resolve() == expected and (root / "app").resolve() == expected / "app"

    def get_active_slot(self) -> str:
        """
        获取当前活跃槽位名称。

        返回:
            "A" 或 "B"。默认返回 "A"。
        """
        if self._active_file.exists():
            return self._active_file.read_text().strip()
        return "A"

    def set_active_slot(self, name: str) -> None:
        """
        设置当前活跃槽位。

        参数:
            name: 槽位名称（"A" 或 "B"）。
        """
        if name not in {"A", "B"}:
            raise ValueError("active slot must be A or B")
        self._active_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._active_file.parent / f".{self._active_file.name}.{uuid4().hex}.tmp"
        try:
            with temporary.open("x", encoding="utf-8") as stream:
                stream.write(name)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._active_file)
            # Best-effort directory fsync makes the rename durable across a crash.
            try:
                directory_fd = os.open(self._active_file.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                logger.debug("active slot directory fsync unavailable", exc_info=True)
        finally:
            temporary.unlink(missing_ok=True)

    def list_slots(self) -> list[SlotInfo]:
        """
        列出所有槽位信息。

        返回:
            SlotInfo 列表，包含 A 和 B 两个槽位的详情。
        """
        active = self.get_active_slot()
        result: list[SlotInfo] = []
        for name in ("A", "B"):
            root = self._base_dir / name
            manifest = self.read_manifest(root)
            checksum = _compute_manifest_checksum(manifest) if manifest else ""
            result.append(SlotInfo(
                name=name,
                root=root,
                active=(name == active),
                manifest=manifest,
                manifest_checksum=checksum,
            ))
        return result

    def ensure_initialized(self, canonical: Path) -> None:
        """Seed the first deployed version without resetting or replacing an existing slot."""
        from filelock import FileLock

        from aiive.supervisor.control import write_json_atomic
        from aiive.task_runtime.workspace import copy_files, source_files

        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self.runtime_dir / "slot-bootstrap.lock"), timeout=120):
            active = self.get_active_slot()
            if active not in {"A", "B"}:
                raise ValueError("invalid_active_slot")
            populated: list[str] = []
            for name in ("A", "B"):
                if not self.has_local_slot_paths(name):
                    raise ValueError("invalid_slot_path")
                root = self.base_dir / name
                app = root / "app"
                app.mkdir(parents=True, exist_ok=True)
                if any(app.iterdir()):
                    populated.append(name)
                manifest = root / "version_manifest.json"
                if not manifest.exists():
                    write_json_atomic(manifest, create_version_manifest(name))
            if not populated:
                if not (canonical / "backend" / "aiive" / "main.py").is_file():
                    raise ValueError("canonical_source_missing")
                root = self.base_dir / active
                with tempfile.TemporaryDirectory(prefix="bootstrap-", dir=self.base_dir) as directory:
                    staged = Path(directory) / "app"
                    staged.mkdir()
                    from aiive.project_paths import checkout_identity
                    checkout = checkout_identity(canonical)
                    copy_files(canonical, staged, source_files(canonical, git=(canonical / ".git").exists()))
                    if not (staged / "backend" / "aiive" / "main.py").is_file():
                        raise ValueError("canonical_snapshot_incomplete")
                    manifest = self.read_manifest(root)
                    manifest["bootstrap_snapshot"] = True
                    manifest["snapshot_fingerprint"] = tree_fingerprint(staged)
                    manifest.pop("source_commit", None)
                    if checkout.get("state") == "clean" and checkout == checkout_identity(canonical):
                        manifest["source_commit"] = checkout["head"]
                    write_json_atomic(root / "version_manifest.json", manifest)
                    (root / "app").rmdir()
                    staged.replace(root / "app")
            if not self._active_file.exists():
                self.set_active_slot(active if not populated or active in populated else populated[0])

    def refresh_image_bootstrap(self, image: Path) -> None:
        """Standalone Docker only. A promoted release always wins over the image."""
        from filelock import FileLock
        from aiive.supervisor.control import write_json_atomic
        from aiive.task_runtime.workspace import copy_files, source_files

        with FileLock(str(self.runtime_dir / "slot-bootstrap.lock"), timeout=120):
            slot = self.get_active_slot()
            root = self.base_dir / slot
            manifest = self.read_manifest(root)
            if (not manifest.get("bootstrap_snapshot") or manifest.get("source_snapshot")
                    or not self.has_local_slot_paths(slot)):
                return
            app = root / "app"
            current = tree_fingerprint(app)
            if manifest.get("snapshot_fingerprint") not in (None, current):
                logger.warning("Preserving locally modified bootstrap slot %s", slot)
                return
            with tempfile.TemporaryDirectory(prefix="image-", dir=self.base_dir) as tmp:
                staged = Path(tmp) / "app"
                staged.mkdir()
                copy_files(image, staged, source_files(image))
                if not (staged / "backend/aiive/main.py").is_file():
                    raise ValueError("image_snapshot_incomplete")
                fingerprint = tree_fingerprint(staged)
                if not fingerprint or fingerprint == current:
                    return
                # Keep a permanent backup for legacy, unverifiable slots only.
                # A verified pristine bootstrap needs rollback space just during the swap.
                backup = (Path(tmp) / "previous" if manifest.get("snapshot_fingerprint")
                          else self.base_dir / f"{slot}-before-image-{uuid4().hex}")
                backup.mkdir()
                write_json_atomic(backup / "version_manifest.json", manifest)
                manifest.pop("source_commit", None)
                manifest["snapshot_fingerprint"] = fingerprint
                app.rename(backup / "app")
                try:
                    staged.rename(app)
                    write_json_atomic(root / "version_manifest.json", manifest)
                except OSError:
                    if app.exists():
                        app.rename(staged)
                    (backup / "app").rename(app)
                    raise

    def init_slots(self) -> None:
        """
        初始化 A/B 槽位结构。

        创建槽位目录、写入默认 version_manifest.json，并设置 A 为活跃槽位。
        """
        for name in ("A", "B"):
            slot_dir = self._base_dir / name / "app"
            slot_dir.mkdir(parents=True, exist_ok=True)
            manifest = create_version_manifest(name)
            manifest_path = slot_dir.parent / "version_manifest.json"
            manifest_path.write_text(json.dumps(manifest, indent=2))

        self.set_active_slot("A")

    def read_manifest(self, slot_root: Path) -> dict[str, Any]:
        """
        读取槽位的 version_manifest.json。

        参数:
            slot_root: 槽位根目录。

        返回:
            manifest 字典，文件不存在时返回空字典。
        """
        manifest_path = slot_root / "version_manifest.json"
        if manifest_path.exists():
            return json.loads(manifest_path.read_text())
        return {}


def _compute_manifest_checksum(manifest: dict[str, Any]) -> str:
    """
    计算 manifest 的 SHA-256 校验和。

    参数:
        manifest: manifest 字典。

    返回:
        校验和的前 16 位十六进制字符串。
    """
    raw = json.dumps(manifest, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# 候选槽位状态文件：与 app/ 同级，记录该槽位当前是否允许晋升。
CANDIDATE_STATE_FILE = "candidate_state.json"

# 指纹计算时忽略的目录：构建产物与缓存不属于候选代码语义。
_FINGERPRINT_IGNORED_DIRS: frozenset[str] = frozenset({
    "__pycache__", ".git", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "node_modules", ".venv", "dist", "build", ".next", "coverage",
})
_FINGERPRINT_IGNORED_SUFFIXES: frozenset[str] = frozenset({".pyc", ".pyo"})


def tree_fingerprint(root: Path | str | None) -> str | None:
    """计算目录树的确定性指纹（相对路径 + 文件内容 SHA-256）。

    参数:
        root: 目录路径；None 或目录不存在时返回 None。

    返回:
        十六进制指纹字符串；**None 表示"无法验证"**，调用方必须按失败处理，
        不能当成"验证通过"。
    """
    if root is None:
        return None
    base = Path(root)
    if not base.is_dir():
        return None
    entries: list[str] = []
    for path in sorted(base.rglob("*")):
        try:
            if not path.is_file():
                continue
            relative = path.relative_to(base).as_posix()
        except OSError:
            continue
        if any(part in _FINGERPRINT_IGNORED_DIRS for part in relative.split("/")[:-1]):
            continue
        if path.suffix in _FINGERPRINT_IGNORED_SUFFIXES:
            continue
        digest = hashlib.sha256()
        try:
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1 << 20), b""):
                    digest.update(chunk)
        except OSError:
            continue
        entries.append(f"{relative}:{digest.hexdigest()}")
    return hashlib.sha256("\n".join(entries).encode("utf-8")).hexdigest()


def sync_app_tree(source_app: Path, target_app: Path) -> None:
    """把 source_app 完整同步为 target_app（先删旧树，再整树复制）。"""
    from aiive.task_runtime.workspace import copy_files, source_files

    if source_app.exists():
        paths = source_files(source_app, git=(source_app / ".git").exists())
        if target_app.exists():
            shutil.rmtree(target_app)
        copy_files(source_app, target_app, paths)
    target_app.mkdir(parents=True, exist_ok=True)


def candidate_state_path(slot_root: Path | str) -> Path:
    """槽位候选状态文件路径。"""
    return Path(slot_root) / CANDIDATE_STATE_FILE


def read_candidate_state(slot_root: Path | str) -> dict[str, Any]:
    """读取槽位候选状态；文件不存在或损坏时返回空字典。"""
    try:
        raw = json.loads(candidate_state_path(slot_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def write_candidate_state(slot_root: Path | str, payload: dict[str, Any]) -> None:
    """原子写入槽位候选状态。"""
    path = candidate_state_path(slot_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{uuid4().hex}.tmp"
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def clear_candidate_state(slot_root: Path | str) -> None:
    """删除槽位候选状态文件。"""
    candidate_state_path(slot_root).unlink(missing_ok=True)


def candidate_promotion_block(slot_root: Path | str, *, task_id: str | None = None) -> str | None:
    """晋升前的候选状态核对（fail-closed）：返回阻断原因，None 表示放行。

    - 状态标记 promotable=false：槽位里是失败/未验证的代码，禁止晋升；
    - 登记的代码指纹与当前 app/ 不一致：验证之后代码被改动，禁止晋升。
    没有状态文件时返回 None，保持未接入修复流程的槽位原有行为。
    """
    from aiive.supervisor.control import read_json

    root = Path(slot_root)
    state = read_candidate_state(root)
    manifest = read_json(root / "version_manifest.json")
    if not state and candidate_state_path(root).exists():
        return "candidate_state_unreadable"
    if state and state.get("promotable") is not True:
        return "candidate_not_promotable: " + str(state.get("reason") or "unknown")
    expected = str(state.get("fingerprint") or "")
    owner = manifest.get("workspace_task_id")
    if os.environ.get("AIIVE_GITHUB_PUBLISHER_URL"):
        if (owner or not manifest.get("source_commit") or not expected or not state.get("run_id")
                or state.get("gate_ok") is not True or state.get("source_commit") != manifest["source_commit"]):
            return "github_release_requires_merged_commit"
    if owner or state.get("workspace_hash"):
        if not task_id or owner != task_id or state.get("workspace_task_id") != task_id:
            return "candidate_belongs_to_another_task"
        if (not expected or not state.get("run_id") or state.get("gate_ok") is not True
                or manifest.get("workspace_action_id") != state.get("run_id")
                or not state.get("workspace_hash")
                or manifest.get("workspace_hash") != state["workspace_hash"]):
            return "workspace_candidate_requires_redelivery"
        from aiive.task_runtime.workspace import verified_workspace_hash

        if verified_workspace_hash(task_id) != state["workspace_hash"]:
            return "workspace_changed_since_validation: deliver and validate the current workspace"
    if expected and tree_fingerprint(root / "app") != expected:
        return (
            "candidate_fingerprint_mismatch: candidate code changed after verification"
        )
    return None


def create_version_manifest(slot: str, version: str = "0.1.0") -> dict[str, Any]:
    """
    创建新的版本 manifest 字典。

    参数:
        slot: 槽位名称。
        version: 版本号，默认 "0.1.0"。

    返回:
        包含 slot、version、includes、excludes 等字段的 manifest 字典。
    """
    return {
        "slot": slot,
        "version": version,
        "includes": ["backend/", "frontend/", "tests/", "scripts/"],
        "excludes": [
            "data/", "postgres/", "qdrant/", "object_store/",
            "logs/", ".env", "slots/", "runtime/",
        ],
        "config_templates": [".env.example"],
        "dependency_files": ["pyproject.toml", "frontend/package.json"],
    }
