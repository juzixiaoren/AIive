"""Action 结果的有界摘要、Evidence/Artifact 对象存储。"""
from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from sqlalchemy.orm import Session

from aiive.db.models import AgentAction, TaskArtifact, TaskEvidence
from aiive.tools.page_limits import OBSERVATION_CHARS
from aiive.runtime.tool_output_guard import UNTRUSTED_NOTE, guard_tool_output
from aiive.storage.object_store import ObjectRef, get_range, import_content_addressed, put_content_addressed


INLINE_LIMIT = 4096
SUMMARY_LIMIT = 1200


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")


def _summary(
    tool_name: str,
    value: Any,
    *,
    thread_id: str = "",
    trace_id: str = "",
    tool_call_id: str = "",
) -> str:
    """Evidence 摘要复用统一回填守卫。

    后台任务的工具结果只有这份摘要会再次进入 LLM 上下文，因此必须走同一个入口：
    小结果原样保留；大结果落盘并给出总量、日志路径与续读位置，且保持 JSON 结构完整，
    而不是在字符预算处把 JSON 从中间切断。
    """
    text = json.dumps(value, ensure_ascii=False, default=str)
    if tool_name == "search_mcp" and len(text) > SUMMARY_LIMIT:
        if summary := _mcp_search_summary(value):
            return summary
    limit = OBSERVATION_CHARS if tool_name in FULL_OBSERVATION_TOOLS else SUMMARY_LIMIT
    # Already bounded by the file reader or shell capture. JSON escaping must
    # not turn a valid page into a second, shorter preview with a stale cursor.
    if isinstance(value, dict):
        page = value.get("result", value.get("details", value))
        if isinstance(page, dict) and (
            (tool_name == "read_file" and "sha256" in page and "complete" in page)
            or (tool_name == "read_text_file" and page.get("paged") is True)
            or (tool_name in {"read_document", "read_knowledge_chunk", "fetch_web_page"}
                and "text" in page and "next_offset" in page)
            or (tool_name == "run_shell" and "preview_chars" in page)
        ):
            return text
    return guard_tool_output(
        tool_name,
        text,
        thread_id=thread_id,
        trace_id=trace_id,
        tool_call_id=tool_call_id,
        max_chars=limit,
    ).content


def _mcp_search_summary(value: Any) -> str | None:
    """Keep source completeness and whole installation identities in the Worker's evidence budget."""
    if not isinstance(value, dict):
        return None
    result = value.get("result", value)
    if not isinstance(result, dict):
        return None
    sources, candidates = result.get("sources"), result.get("candidates")
    if not isinstance(sources, dict) or not isinstance(candidates, list):
        return None

    preview: list[dict[str, Any]] = []
    summary = {
        "ok": bool(value.get("ok", True)),
        "sources": {
            key: {**{field: stats[field] for field in ("status", "truncated", "matches", "installable") if field in stats},
                  "error": str(stats.get("error", ""))[:80]}
            for key, stats in sources.items() if isinstance(stats, dict)
        },
        "candidates": preview,
        "omitted_candidates": len(candidates),
        "hint": "通过 read_task_evidence 和 next_offset 读取完整候选及启动参数。",
        "note": UNTRUSTED_NOTE,
    }
    fields = ("name", "source", "version", "registry_version", "descriptor_hash", "installable",
              "install_reason", "required_env", "uses_network", "launch_args")
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        preview.append({field: candidate[field] for field in fields if field in candidate and candidate[field] != ""})
        if len(json.dumps(summary, ensure_ascii=False, separators=(",", ":"))) > SUMMARY_LIMIT:
            preview.pop()
            break
    summary["omitted_candidates"] = len(candidates) - len(preview)
    return json.dumps(summary, ensure_ascii=False, separators=(",", ":"))


FULL_OBSERVATION_TOOLS = frozenset({
    "read_file", "read_text_file", "list_files", "search_files", "shell_session", "run_selfdev_tests", "run_selfdev_repair",
    "desktop_fs_read_text", "desktop_fs_list", "desktop_fs_search",
    "read_attachment", "list_thread_attachments",
    "read_continuation_report", "list_task_files", "read_task_artifact", "read_task_evidence", "read_experience_episode",
    "read_document", "search_knowledge", "read_knowledge_chunk",
    "fetch_web_page", "get_runtime_identity", "get_task_pr_status",
})


class EvidenceStore:
    def capture_result(
        self,
        db: Session,
        *,
        task_id: str,
        run_id: str,
        action: AgentAction,
        result: Any,
        kind: str = "tool_result",
    ) -> TaskEvidence:
        from aiive.db.models import AgentTask
        from aiive.forget.concurrency import acquire_forget_shared_lock
        from aiive.forget.durable_sources import collect_sources, references_visible
        acquire_forget_shared_lock(db)
        task = db.get(AgentTask, task_id)
        from aiive.task_runtime.read_repository import TaskReadRepository, TaskContentUnavailable
        if task is not None and not TaskReadRepository(db).task_visible(task):
            raise TaskContentUnavailable("task_unavailable")
        origin = {"source_event_id": getattr(task, "source_event_id", None),
                  "source_turn_record_id": getattr(task, "source_turn_record_id", None)} if task else {}
        dependencies = set()
        for payload in (origin, action.arguments, result):
            collect_sources(payload, dependencies)
        grouped = {}
        for source_type, source_id in dependencies:
            grouped.setdefault(source_type, set()).add(source_id)
        if not references_visible(db, grouped):
            raise ValueError("forget_source_blocked")
        result = result if isinstance(result, dict) else {"value": result}
        artifact_result = result
        if action.capability_id in {"desktop_fs_deliver", "publish_task_pr"} and isinstance(result.get("result"), dict):
            result = {**result, "result": {k: v for k, v in result["result"].items() if k != "artifacts"}}
        if action.capability_id in {"run_shell", "shell_session"}:
            result = self._capture_shell_logs(db, task_id, action, result)
        data = _json_bytes(result)
        digest = hashlib.sha256(data).hexdigest()
        inline: dict[str, Any] | None
        bucket: str | None = None
        key: str | None = None
        if len(data) > INLINE_LIMIT:
            ref, digest = put_content_addressed(
                "task-evidence", data,
                {"task_id": task_id, "run_id": run_id, "action_id": action.id},
            )
            bucket, key = ref.bucket, ref.key
            inline = None
        else:
            inline = result
        evidence = TaskEvidence(
            task_id=task_id,
            run_id=run_id,
            action_id=action.id,
            kind=kind,
            summary=_summary(
                action.capability_id,
                result,
                thread_id=task_id,
                trace_id=run_id,
                tool_call_id=action.id,
            ),
            inline_payload=inline,
            object_bucket=bucket,
            object_key=key,
            content_hash=digest,
            content_size=len(data),
            mime_type="application/json",
        )
        db.add(evidence)
        db.flush()
        from aiive.forget.durable_sources import persist_sources
        persist_sources(db, "task_evidence", evidence.id, origin, action.arguments, result)
        from aiive.task_runtime.read_repository import inherit_sources
        inherit_sources(db, "task_evidence", evidence.id, [("agent_task", task_id), ("goal_plan", task_id), ("agent_action", action.id)])
        inherit_sources(db, "agent_action", action.id, [("task_evidence", evidence.id)])
        refs = list(action.evidence_refs or [])
        refs.append({"evidence_id": evidence.id, "kind": kind, "content_hash": digest})
        action.evidence_refs = refs
        summary: dict[str, Any] = {
            "ok": bool(result.get("ok", True)),
            "summary": evidence.summary,
            "evidence_id": evidence.id,
            "content_size": evidence.content_size,
            "truncated": evidence.summary != json.dumps(result, ensure_ascii=False, default=str),
        }
        shell_result = result.get("result", result.get("details", result))
        if action.capability_id == "read_file" and isinstance(shell_result, dict) and shell_result.get("complete") is False:
            # A complete JSON envelope may itself be just one page of the file.
            if "next_start_line" in shell_result:
                cursor = {"start_line": shell_result["next_start_line"],
                          "char_offset": shell_result.get("next_char_offset", 0)}
            elif "next_byte_offset" in shell_result:
                cursor = {"byte_offset": shell_result["next_byte_offset"]}
            else:
                cursor = {}
            if cursor:
                summary.update(truncated=True, continuation=cursor,
                               instruction="文件尚未读完。需要更多内容时，对同一路径使用 read_file 和 continuation 中的位置续读。")
        if not summary["ok"]:
            summary.update({key: result[key] for key in (
                "error_type", "retry_hint", "retryable", "outcome_known", "side_effect_started",
            ) if key in result})
            if isinstance(shell_result, dict) and shell_result.get("instruction"):
                summary["instruction"] = str(shell_result["instruction"])[:500]
        if action.capability_id in {"publish_task_pr", "get_task_pr_status"} and isinstance(shell_result, dict):
            if shell_result.get("ok") and shell_result.get("number"):
                summary["github_pr"] = {key: shell_result[key] for key in ("repository", "number", "head", "state")}
                summary["github_pr"]["ci"] = shell_result.get("ci", "pending")
        if action.capability_id in {"run_shell", "desktop_exec", "shell_session"} and isinstance(shell_result, dict):
            if shell_result.get("output_artifacts"):
                summary["output_artifacts"] = shell_result["output_artifacts"]
            streams = shell_result.get("truncated")
            if (isinstance(streams, dict) and any(streams.values())) or any(
                shell_result.get(key) for key in ("stdout_truncated", "stderr_truncated")
            ):
                summary["truncated"] = True
            # 统一错误封套将 stdout / stderr 放入 details。大结果引用化后，
            # 下一轮仍需要可直接判断失败原因的退出码和诊断片段。
            if "exit_code" in shell_result:
                summary["exit_code"] = shell_result["exit_code"]
            if not summary["ok"] and summary["truncated"]:
                summary["diagnostics"] = {key: str(shell_result[key])[-600:]
                                          for key in ("stdout", "stderr") if shell_result.get(key)}
        if action.capability_id in {"promote_slot", "rollback_slot", "run_selfdev_repair"} and isinstance(shell_result, dict):
            promotion = shell_result.get("promotion") if action.capability_id == "run_selfdev_repair" else shell_result
            if isinstance(promotion, dict):
                if promotion.get("status") == "switch_requested" and promotion.get("request_id"):
                    summary["promotion_request_id"] = promotion["request_id"]
                elif promotion.get("ok") and promotion.get("release_status") in {"monitoring", "restart_required"}:
                    summary["deployment_confirmation_required"] = True
        declared = self._capture_declared_artifacts(
            db, task_id, action,
            artifact_result if action.capability_id in {"desktop_fs_deliver", "publish_task_pr"} else result,
        )
        if declared:
            summary["artifacts"] = [{"artifact_id": item.id, "name": item.name, "size": item.content_size}
                                    for item in declared]
        action.result_summary = summary
        db.flush()
        return evidence

    @staticmethod
    def _capture_shell_logs(
        db: Session, task_id: str, action: AgentAction, result: dict[str, Any],
    ) -> dict[str, Any]:
        from pathlib import Path

        from aiive.runtime.tool_output_store import tool_output_root
        from aiive.task_runtime.read_repository import inherit_sources

        key = "result" if isinstance(result.get("result"), dict) else "details" if isinstance(result.get("details"), dict) else None
        payload = dict(result[key] if key else result)
        artifacts = {}
        for stream in ("stdout", "stderr"):
            raw_path = payload.pop(f"{stream}_log", None)
            if not raw_path:
                continue
            try:
                path = Path(raw_path)
                # Only output paths issued by this built-in executor are eligible.
                if path.is_symlink() or path.resolve().parent != tool_output_root().resolve() or path.suffix != ".log":
                    raise ValueError("unexpected Shell log path")
                ref, digest, size = import_content_addressed("task-artifacts", path)
            except (ValueError, OSError, RuntimeError):
                artifacts[stream] = {"available": False}
                continue
            if size == 0:
                continue
            artifact = TaskArtifact(
                task_id=task_id, action_id=action.id, name=f"Shell {stream}.log",
                artifact_type="shell_log", summary=f"Shell {stream}",
                object_bucket=ref.bucket, object_key=ref.key, content_hash=digest,
                mime_type="text/plain; charset=utf-8", content_size=size,
            )
            db.add(artifact)
            db.flush()
            inherit_sources(db, "task_artifact", artifact.id, [
                ("agent_task", task_id), ("goal_plan", task_id), ("agent_action", action.id),
            ])
            truncated = payload.get("capture_truncated") or {}
            artifacts[stream] = {"artifact_id": artifact.id, "size": size, "truncated": bool(truncated.get(stream))}
        if artifacts:
            payload["output_artifacts"] = artifacts
        return {**result, key: payload} if key else payload

    def _capture_declared_artifacts(
        self, db: Session, task_id: str, action: AgentAction, result: Any,
    ) -> list[TaskArtifact]:
        if not isinstance(result, dict):
            return []
        payload = result.get("result")
        inner = payload if isinstance(payload, dict) else result
        declared = inner.get("artifacts")
        raw_artifacts: list[Any] = list(declared) if isinstance(declared, list) else []
        captured: list[TaskArtifact] = []
        for index, raw in enumerate(raw_artifacts[:32]):
            if not isinstance(raw, dict):
                continue
            mime = str(raw.get("mime_type") or "application/octet-stream")
            if isinstance(raw.get("frozen_patch"), bytes):
                data = raw["frozen_patch"]
            elif isinstance(raw.get("content_base64"), str):
                try:
                    data = base64.b64decode(raw["content_base64"], validate=True)
                except Exception:
                    continue
            elif isinstance(raw.get("content"), str):
                data = raw["content"].encode("utf-8")
                if mime == "application/octet-stream":
                    mime = "text/plain; charset=utf-8"
            else:
                continue
            ref, digest = put_content_addressed(
                "task-artifacts", data,
                {"task_id": task_id, "action_id": action.id},
            )
            artifact = TaskArtifact(
                task_id=task_id,
                action_id=action.id,
                name=str(raw.get("name") or f"artifact-{index + 1}")[:255],
                artifact_type=str(raw.get("artifact_type") or "file")[:64],
                summary=str(raw.get("summary") or ""),
                object_bucket=ref.bucket,
                object_key=ref.key,
                content_hash=digest,
                mime_type=mime[:255],
                content_size=len(data),
            )
            db.add(artifact)
            db.flush()
            from aiive.task_runtime.read_repository import inherit_sources
            inherit_sources(db, "task_artifact", artifact.id, [("agent_task", task_id), ("goal_plan", task_id), ("agent_action", action.id)])
            captured.append(artifact)
        return captured

    @staticmethod
    def read(db: Session, evidence: TaskEvidence, offset: int, max_bytes: int) -> tuple[bytes, bool]:
        from aiive.task_runtime.read_repository import TaskReadRepository, TaskContentUnavailable
        if not TaskReadRepository(db).visible_child("task_evidence", evidence):
            raise TaskContentUnavailable("evidence_unavailable")
        if evidence.object_bucket and evidence.object_key:
            data = get_range(
                ObjectRef(evidence.object_bucket, evidence.object_key),
                offset=offset,
                max_bytes=max_bytes,
            )
            return data, offset + len(data) < evidence.content_size
        raw = _json_bytes(evidence.inline_payload or {})
        return raw[offset:offset + max_bytes], offset + max_bytes < len(raw)


class ArtifactStore:
    @staticmethod
    def read(db: Session, artifact: TaskArtifact, offset: int, max_bytes: int) -> tuple[bytes, bool]:
        from aiive.task_runtime.read_repository import TaskReadRepository, TaskContentUnavailable
        if not TaskReadRepository(db).visible_child("task_artifact", artifact):
            raise TaskContentUnavailable("artifact_unavailable")
        data = get_range(ObjectRef(artifact.object_bucket, artifact.object_key), offset=offset, max_bytes=max_bytes)
        return data, offset + len(data) < artifact.content_size


def is_text_task_file(mime_type: str) -> bool:
    return mime_type.startswith(("text/", "application/json"))


def artifact_bytes(db: Session, artifact: TaskArtifact, offset: int, max_bytes: int) -> tuple[bytes, bool]:
    """Compatibility wrapper; a Session and authorization are mandatory."""
    return ArtifactStore.read(db, artifact, offset, max_bytes)
