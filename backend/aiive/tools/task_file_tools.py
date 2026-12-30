"""Save file artifacts and read visible Worker evidence and artifacts."""
from __future__ import annotations

import codecs
from typing import Any, override

from aiive.context.run_context import RunContext
from aiive.db.models import AgentTask
from aiive.task_runtime.evidence import ArtifactStore, EvidenceStore, is_text_task_file
from aiive.task_runtime.read_repository import TaskReadRepository, inherit_sources
from aiive.task_runtime.schemas import WorkContinuation
from aiive.tools.page_limits import ARTIFACT_PAGE_BYTES, WORKER_CONTEXT_PAGE_CHARS
from aiive.tools.base import DatabaseTool
from sqlalchemy.orm import Session


def _task(reader: TaskReadRepository, ctx: RunContext | None) -> AgentTask:
    task = reader.get_task(ctx.task_id) if ctx and ctx.task_id else None
    if task is None or ctx is None or task.thread_id != ctx.thread_id:
        raise ValueError("task_files_unavailable")
    return task


def _file_owner(reader: TaskReadRepository, task: AgentTask, identity: str, kind: str) -> str:
    link = WorkContinuation.from_state(task.task_state)
    if link is not None and identity in (link.evidence_ids if kind == "evidence" else link.artifact_ids):
        from aiive.task_runtime.continuation import visible_continuation_parent

        parent = visible_continuation_parent(reader, task, link)
        if parent is not None:
            return parent.id
    from aiive.task_runtime.handoff import conversation_origin, declared_reference, file_owner

    owner = file_owner(reader, task, kind, identity)
    if owner and (conversation_origin(task) or declared_reference(task, kind, identity)):
        return owner
    if owner and owner != task.id:
        child = reader.get_task(owner)
        if child is not None and child.parent_task_id == task.id and child.completed_at is not None:
            return owner
    return task.id


class ReadContinuationReportTool(DatabaseTool):
    @override
    def _run(self, db: Session, ctx: RunContext | None, cursor: str):
        from aiive.forget.concurrency import acquire_forget_shared_lock
        from aiive.task_runtime.continuation import visible_continuation_parent
        from aiive.task_runtime.report_pages import report_page

        acquire_forget_shared_lock(db)
        reader = TaskReadRepository(db)
        task = _task(reader, ctx)
        link = WorkContinuation.from_state(task.task_state)
        parent = visible_continuation_parent(reader, task, link) if link else None
        summary = (parent.report or {}).get("summary") if parent else None
        if parent is None or not isinstance(summary, str):
            return {"ok": False, "error_type": "continuation_source_unavailable"}
        if ctx and ctx.action_id:
            inherit_sources(db, "agent_action", ctx.action_id, [("agent_task", parent.id)])
        return {"ok": True, **report_page(parent.id, summary, limit=WORKER_CONTEXT_PAGE_CHARS, cursor=cursor)}


class ListTaskFilesTool(DatabaseTool):
    @override
    def _run(self, db: Session, ctx: RunContext | None, kind: str, cursor: str = "", limit: int = 10, task_id: str = ""):
        from aiive.task_runtime.handoff import conversation_origin
        from aiive.task_runtime.work_read_model import WorkReadModel

        reader = TaskReadRepository(db)
        task = _task(reader, ctx)
        if task_id and task_id != task.id:
            owner_task = reader.get_task(task_id)
            if (owner_task is None or owner_task.thread_id != task.thread_id
                    or not (conversation_origin(task) or (
                        owner_task.parent_task_id == task.id and owner_task.completed_at is not None
                    ))):
                raise ValueError("task_files_unavailable")
        page = WorkReadModel(db).metadata_page(task_id or task.id, kind, cursor or None, limit)
        owner = "task_evidence" if kind == "evidence" else "task_artifact"
        if ctx and ctx.action_id:
            inherit_sources(db, "agent_action", ctx.action_id, [(owner, item["id"]) for item in page["items"]])
        for item in page["items"]:
            item["summary"] = item["summary"][:200]
            item["created_at"] = item["created_at"].isoformat()
        return page


def read_text_task_file(
    item: Any, read: Any, db: Session, offset: int, max_bytes: int, *, tail: bool = False,
) -> dict[str, Any]:
    if item is None:
        return {"ok": False, "error_type": "task_file_unavailable"}
    mime = item.mime_type
    if not is_text_task_file(mime):
        return {"ok": True, "id": item.id, "mime_type": mime, "size": item.content_size,
                "download_in_work_center": True}
    if tail:
        if offset:
            raise ValueError("Use either offset or tail")
        offset = max(0, item.content_size - max_bytes)
    data, has_more = read(db, item, offset, max_bytes)
    if tail and offset:
        # The range may start in a multibyte UTF-8 character.
        skip = 0
        while skip < len(data) and data[skip] & 0xC0 == 0x80:
            skip += 1
        data, offset = data[skip:], offset + skip
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    content = decoder.decode(data, final=not has_more)
    consumed = len(data) - len(decoder.getstate()[0])
    return {"ok": True, "id": item.id, "mime_type": mime, "content": content, "offset": offset,
            "next_offset": offset + consumed if has_more else None, "has_more": has_more}


class ReadTaskEvidenceTool(DatabaseTool):
    @override
    def _run(self, db: Session, ctx: RunContext | None, evidence_id: str, offset: int = 0, max_bytes: int = ARTIFACT_PAGE_BYTES):
        reader = TaskReadRepository(db)
        task = _task(reader, ctx)
        evidence = reader.get_evidence(_file_owner(reader, task, evidence_id, "evidence"), evidence_id)
        if evidence and ctx and ctx.action_id:
            inherit_sources(db, "agent_action", ctx.action_id, [("task_evidence", evidence.id)])
        return read_text_task_file(evidence, EvidenceStore.read, db, offset, max_bytes)


class SaveTaskArtifactTool(DatabaseTool):
    """Freeze an existing server file, independent of later edits or removal."""

    @override
    def _run(self, db: Session, ctx: RunContext | None, path: str):
        import mimetypes

        from aiive.db.models import AgentAction, TaskArtifact
        from aiive.forget.concurrency import acquire_forget_shared_lock
        from aiive.storage.object_store import import_content_addressed
        from aiive.tools.workspace_files import resolve_path

        acquire_forget_shared_lock(db)
        reader = TaskReadRepository(db)
        task = _task(reader, ctx)
        action = db.get(AgentAction, ctx.action_id) if ctx and ctx.action_id else None
        if (action is None or action.task_id != task.id or action.capability_id != "save_task_artifact"
                or not reader.visible_child("agent_action", action)):
            raise ValueError("artifact_action_unavailable")
        source = resolve_path(path)
        if not source.is_file():
            raise ValueError("artifact_requires_regular_file")
        ref, digest, size = import_content_addressed("task-artifacts", source)
        mime = "text/markdown" if source.suffix.lower() == ".md" else mimetypes.guess_type(source.name)[0]
        artifact = TaskArtifact(
            task_id=task.id, action_id=action.id, name=source.name[:255], artifact_type="file",
            object_bucket=ref.bucket, object_key=ref.key, content_hash=digest, content_size=size,
            mime_type=(mime or "application/octet-stream")[:255],
        )
        db.add(artifact)
        db.flush()
        inherit_sources(db, "task_artifact", artifact.id, [("agent_task", task.id), ("agent_action", action.id)])
        return {"artifact_id": artifact.id, "name": artifact.name, "size": size, "sha256": digest}


class ReadTaskArtifactTool(DatabaseTool):
    @override
    def _run(
        self, db: Session, ctx: RunContext | None, artifact_id: str,
        offset: int = 0, max_bytes: int = ARTIFACT_PAGE_BYTES, tail: bool = False,
    ):
        reader = TaskReadRepository(db)
        task = _task(reader, ctx)
        artifact = reader.get_artifact(_file_owner(reader, task, artifact_id, "artifact"), artifact_id)
        if artifact and ctx and ctx.action_id:
            inherit_sources(db, "agent_action", ctx.action_id, [("task_artifact", artifact.id)])
        return read_text_task_file(artifact, ArtifactStore.read, db, offset, max_bytes, tail=tail)
