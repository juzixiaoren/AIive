"""
补丁执行模块。

负责将 SelfDevPlanner 生成的补丁计划应用到非活跃槽位（inactive slot）。
支持三种操作：add_file（新增文件）、modify_file（修改文件）、delete_file（删除文件）。
执行前会从活跃槽位复制 manifest 和 app 目录到非活跃槽位，确保变更隔离。
"""

import logging
from pathlib import Path

from aiive.supervisor.slot_manager import SlotManager, sync_app_tree
from aiive.selfdev.trusted_core import normalize_repo_path, validate_operations
from aiive.tools.safe_delete import SafeDeleteScopeRegistry, safe_delete
from typing import Any

logger = logging.getLogger(__name__)


class PatchExecutor:
    """补丁执行器，将操作列表应用到非活跃槽位。"""

    def __init__(self, manager: SlotManager | None = None):
        """
        初始化补丁执行器。

        参数:
            manager: 槽位管理器实例，默认自动创建。
        """
        self._manager: SlotManager = manager or SlotManager()

    def apply_to_inactive(
        self, operations: list[dict[str, Any]], *, reuse_candidate: bool = False
    ) -> dict[str, Any]:
        """
        将活跃槽位的 manifest 和 app 目录复制到非活跃槽位，然后应用操作列表。

        参数:
            operations: 操作列表，每项包含 operation、target_file、content 等字段。

        返回:
            包含 active_slot、inactive_slot、operations_applied、
            operations_failed 的结果字典。
        """
        path_issues = validate_operations(operations)
        if path_issues:
            return {
                "ok": False,
                "error": "invalid_patch_target",
                "issues": path_issues,
                "operations_applied": [],
                # 失败项必须是带 reason 的诊断记录；直接回填原始 operations 会丢失
                # 拒绝原因，调用方只能看到一堆没有 reason 的入参副本。
                "operations_failed": [
                    {
                        "ok": False,
                        "target_file": issue.get("target_file", ""),
                        "reason": issue.get("reason", "policy_denied"),
                    }
                    for issue in path_issues
                ],
            }
        slots = self._manager.list_slots()
        active_name = self._manager.get_active_slot()
        inactive_name = "B" if active_name == "A" else "A"

        active_slot = next((s for s in slots if s.name == active_name), None)
        inactive_slot = next((s for s in slots if s.name == inactive_name), None)
        if not active_slot or not inactive_slot:
            return {"ok": False, "error": "Slots not initialized"}
        if not self._manager.has_local_slot_paths(active_name):
            return {"ok": False, "error": "invalid_active_slot_path"}
        if not self._manager.has_local_slot_paths(inactive_name):
            return {"ok": False, "error": "invalid_inactive_slot_path"}
        src_app = active_slot.root / "app"
        dst_app = inactive_slot.root / "app"
        if not src_app.is_dir() or not dst_app.is_dir():
            return {"ok": False, "error": "Slots not initialized"}

        # 第一步：从活跃槽位复制 manifest 到非活跃槽位
        src_manifest = active_slot.root / "version_manifest.json"
        dst_manifest = inactive_slot.root / "version_manifest.json"
        if dst_manifest.resolve() != inactive_slot.root.resolve() / dst_manifest.name:
            return {"ok": False, "error": "invalid_inactive_slot_manifest_path"}
        if src_manifest.exists():
            from aiive.supervisor.control import write_json_atomic

            manifest = {key: value for key, value in active_slot.manifest.items()
                        if not key.startswith("workspace_") and key not in {"source_commit", "github_candidate"}}
            write_json_atomic(dst_manifest, {**manifest, "slot": inactive_name})

        # 第二步：每次 apply 前从活跃槽位重新同步基线，避免上一次 apply 的
        # 残留文件叠加到本次结果（apply 本身保持幂等：同一操作列表重复应用
        # 总是得到 "active 基线 + 本次操作" 的确定结果）。
        # 与 CandidateSlotGuard.restore 共用同一份"整树同步"实现，
        # 保证"应用补丁"和"失败回滚"得到完全相同的基线语义。
        if not reuse_candidate:
            sync_app_tree(src_app, dst_app)
        dst_app_resolved = dst_app.resolve()

        # 第三步：逐一应用操作
        results = []
        for op in operations:
            # 跳过标记为不可执行的操作
            if op.get("not_allowed_yet"):
                results.append({"ok": False, "reason": "not_allowed_yet", "op": op})
                continue

            raw_target = str(op.get("target_file", "") or "")
            op_type = op.get("operation", "add_file")

            # 路径安全校验：拒绝绝对路径与 ../ 穿越，目标必须落在 dst_app 内
            try:
                candidate = (dst_app / normalize_repo_path(raw_target)).resolve()
            except Exception:
                candidate = None
            if (
                not raw_target
                or Path(raw_target).is_absolute()
                or candidate is None
                or candidate == dst_app_resolved
                or not candidate.is_relative_to(dst_app_resolved)
            ):
                results.append({
                    "ok": False,
                    "file": raw_target,
                    "reason": "path_escape_denied: target must be a relative path inside the inactive slot app dir",
                })
                continue
            target = candidate

            try:
                if op_type in ("add_file", "modify_file"):
                    content = op.get("content")
                    if not isinstance(content, str):
                        results.append({
                            "ok": False,
                            "file": str(target),
                            "reason": "missing_content: add_file/modify_file requires a 'content' string",
                        })
                        continue
                    if op_type == "modify_file" and not target.exists():
                        results.append({"ok": False, "file": str(target), "reason": "not found"})
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")
                    results.append({"ok": True, "file": str(target)})
                elif op_type == "delete_file":
                    if target.exists():
                        # 删除必须走 safe_delete 唯一入口：scope 仅放行 inactive
                        # 槽位的 app 目录，可拦截 ../ 路径穿越与符号链接删除。
                        registry = SafeDeleteScopeRegistry()
                        scope_id = f"inactive_slot_app_{inactive_name}"
                        registry.register(scope_id, inactive_slot.root / "app")
                        decision = safe_delete(
                            str(target), scope_id, mode="trash", registry=registry
                        )
                        if decision.allowed:
                            results.append(
                                {"ok": True, "file": str(target), "deleted": True}
                            )
                        else:
                            results.append(
                                {
                                    "ok": False,
                                    "file": str(target),
                                    "reason": decision.reason,
                                }
                            )
                    else:
                        results.append({"ok": False, "file": str(target), "reason": "not found"})
                else:
                    results.append({"ok": False, "reason": f"Unknown op: {op_type}"})
            except Exception as e:
                logger.error("补丁操作失败: target=%s op_type=%s", str(target), op_type, exc_info=True)
                results.append({"ok": False, "file": str(target), "error": str(e)})

        applied = [r for r in results if r["ok"]]
        failed = [r for r in results if not r["ok"]]
        # ok 语义：无失败操作，且（有操作被应用，或本来就是空操作列表）。
        # 全部失败 / 部分失败均为 ok=False，由调用方决定 partial 状态。
        return {
            "ok": (not failed) and (bool(applied) or not operations),
            "active_slot": active_name,
            "inactive_slot": inactive_name,
            "candidate_root": str(inactive_slot.root / "app"),
            "operations_applied": applied,
            "operations_failed": failed,
        }
