"""Persistent Agent Task REST/WS API；旧 `/api/tasks` 提醒接口保持兼容。"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import PurePath
from typing import Annotated, Any, ClassVar, Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from aiive.auth.guard import authenticate_websocket
from aiive.db.base import SessionLocal, get_db
from aiive.db.models import AgentTaskEvent
from aiive.task_runtime.evidence import EvidenceStore, artifact_bytes
from aiive.task_runtime.repository import TaskRepository
from aiive.task_runtime.read_repository import TaskReadRepository, TaskContentUnavailable
from aiive.task_runtime.work_read_model import WorkReadModel, WorkReadRetry


router = APIRouter(prefix="/api/agent-tasks", tags=["agent-tasks"])


class CreateAgentTaskRequest(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    thread_id: str = Field(min_length=1, max_length=36)
    goal: str = Field(min_length=1, max_length=20_000)
    title: str = Field(default="", max_length=255)
    source_turn_record_id: str | None = None
    target_node_id: str | None = None
    task_brief: dict[str, Any] = Field(default_factory=dict)
    budgets: dict[str, Any] | None = None
    priority: int = Field(default=50, ge=0, le=100)


class TaskInputRequest(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")
    content: str = Field(min_length=1, max_length=20_000)


class WorkContinuationRequest(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", str_strip_whitespace=True)

    request_id: UUID
    instruction: str = Field(min_length=1, max_length=2000)
    artifact_ids: list[Annotated[str, Field(min_length=1, max_length=36)]] = Field(default_factory=list, max_length=5)
    evidence_ids: list[Annotated[str, Field(min_length=1, max_length=36)]] = Field(default_factory=list, max_length=5)


class ReconcileActionRequest(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", str_strip_whitespace=True)

    resolution: Literal["completed", "not_executed"]
    observation: str = Field(min_length=1, max_length=500)
    attempt_id: str = Field(min_length=1, max_length=80)


@router.post("/{task_id}/actions/{action_id}/resolve")
def resolve_task_action(
    task_id: str, action_id: str, request: ReconcileActionRequest, db: Session = Depends(get_db),
) -> dict[str, str]:
    from aiive.task_runtime.manual_reconciliation import resolve_unknown_action

    try:
        result = resolve_unknown_action(db, task_id, action_id, request.resolution, request.observation, request.attempt_id)
        db.commit()
        return result
    except LookupError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("")
def create_agent_task(request: CreateAgentTaskRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    try:
        task = TaskRepository(db).create_task(
            thread_id=request.thread_id,
            source_turn_record_id=request.source_turn_record_id,
            goal=request.goal,
            title=request.title or None,
            target_node_id=request.target_node_id,
            task_brief=request.task_brief,
            budgets=request.budgets,
            priority=request.priority,
        )
        db.commit()
        return TaskRepository(db).detail(task, include_events=True)
    except ValueError as error:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("")
def list_agent_tasks(
    thread_id: str | None = None,
    status: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    tasks = TaskReadRepository(db).tasks(thread_id=thread_id, status=status, limit=limit)
    repo = TaskRepository(db)
    return [repo.summary(task) for task in tasks]


@contextmanager
def work_read_errors() -> Generator[None]:
    try:
        yield
    except WorkReadRetry as error:
        raise HTTPException(status_code=503, detail=str(error), headers={"Retry-After": "1"}) from error
    except TaskContentUnavailable as error:
        raise HTTPException(status_code=404, detail="任务不存在") from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@router.get("/inbox")
def get_work_inbox(
    bucket: str = Query(default="attention", pattern="^(attention|active|waiting|ended)$"),
    limit: int = Query(default=30, ge=1, le=50),
    cursor: str | None = Query(default=None, max_length=2048),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    with work_read_errors():
        return WorkReadModel(db).inbox(bucket, limit, cursor)


@router.get("/{task_id}/work-view")
def get_work_view(task_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    with work_read_errors():
        return WorkReadModel(db).work_view(task_id)


@router.get("/{task_id}/report")
def get_work_report(task_id: str, cursor: str = Query(min_length=1, max_length=100),
                    db: Session = Depends(get_db)):
    with work_read_errors():
        return WorkReadModel(db).report_page(task_id, cursor)


@router.post("/{task_id}/continuations")
def continue_work(
    task_id: str, request: WorkContinuationRequest, db: Session = Depends(get_db),
) -> dict[str, str]:
    from aiive.task_runtime.continuation import create_work_continuation

    try:
        task = create_work_continuation(
            db, task_id, request.request_id, request.instruction, request.artifact_ids, request.evidence_ids,
        )
        result = {"task_id": task.id, "status": task.status}
        db.commit()
        return result
    except TaskContentUnavailable as error:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ValueError as error:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.get("/{task_id}/timeline")
def get_work_timeline(task_id: str, after_sequence: int = Query(default=0, ge=0),
                      limit: int = Query(default=50, ge=1, le=50),
                      before_sequence: int | None = Query(default=None, gt=0),
                      db: Session = Depends(get_db)) -> dict[str, Any]:
    with work_read_errors():
        model = WorkReadModel(db)
        if before_sequence is not None:
            return model.timeline_history(task_id, before_sequence, limit, after_sequence=after_sequence)
        return model.timeline(task_id, after_sequence, limit)


@router.get("/{task_id}/evidence")
@router.get("/{task_id}/artifacts")
def list_work_files(
    task_id: str,
    request: Request,
    cursor: str | None = Query(default=None, max_length=512),
    limit: int = Query(default=50, ge=1, le=50),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    kind = request.url.path.rsplit("/", 1)[-1]
    with work_read_errors():
        return WorkReadModel(db).metadata_page(task_id, kind, cursor, limit)


@router.get("/{task_id}")
def get_agent_task(task_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    task = TaskRepository(db).get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return TaskRepository(db).detail(task, include_events=True)


@router.get("/{task_id}/events")
def get_agent_task_events(
    task_id: str,
    after_sequence: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=1000),
    db: Session = Depends(get_db),
) -> list[dict[str, Any]]:
    if TaskRepository(db).get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    events = TaskReadRepository(db).events(task_id, after_sequence, limit)
    return [
        {
            "id": item.id, "sequence": item.sequence, "event_type": item.event_type,
            "visibility": item.visibility, "run_id": item.run_id, "action_id": item.action_id,
            "payload": item.payload or {}, "created_at": item.created_at,
        }
        for item in events
    ]


@router.post("/{task_id}/cancel")
def cancel_agent_task(task_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    try:
        task = TaskRepository(db).cancel_task(task_id)
        db.commit()
        return {"task_id": task.id, "status": task.status}
    except ValueError as error:
        db.rollback()
        raise HTTPException(status_code=404, detail=str(error)) from error


@router.post("/{task_id}/input")
def send_agent_task_input(
    task_id: str, request: TaskInputRequest, db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        task = TaskRepository(db).send_input(task_id, request.content)
        db.commit()
        return {"task_id": task.id, "status": task.status, "input_accepted": True}
    except ValueError as error:
        db.rollback()
        status = 404 if str(error) == "task_not_found" else 409
        raise HTTPException(status_code=status, detail=str(error)) from error


class ResumeTaskRequest(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")
    version: int = Field(ge=1)
    confirmations: list[str] = Field(default_factory=list, max_length=64)
    budgets: dict[str, Any] | None = None


@router.post("/{task_id}/resume")
def resume_task(task_id: str, request: ResumeTaskRequest, db: Session = Depends(get_db)):
    try:
        task = TaskRepository(db).resume(task_id, request.version, request.confirmations, request.budgets)
        db.commit()
        return {"task_id": task.id, "status": task.status}
    except ValueError as error:
        db.rollback()
        raise HTTPException(status_code=404 if str(error) == "task_not_found" else 409, detail=str(error)) from error


class GoalRejectRequest(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")
    reason: str = Field(default="", max_length=500)


class GoalModifyRequest(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")
    summary: str | None = Field(default=None, max_length=2000)
    deadline: str | None = None
    timezone: str | None = None
    acceptance: list[str] | None = None
    steps: list[dict[str, Any]] | None = None


def _goal_http_error(error: Exception) -> HTTPException:
    message = str(error)
    if message in {"task_not_found", "goal_not_found", "step_not_found"}:
        return HTTPException(status_code=404, detail=message)
    return HTTPException(status_code=409, detail=message)


def _preserve_unedited_steps(db: Session, task_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    """The safe view omits trigger match/context; an editor must not erase those fields.

    Existing step IDs accept partial fields. Omitted steps are still removed and
    explicit field values retain the existing modify API semantics.
    """
    if not isinstance(changes.get("steps"), list):
        return changes
    from aiive.task_runtime.goal_plan import GoalPlan

    task = TaskReadRepository(db).get_task(task_id, for_update=True)
    if task is None or not TaskReadRepository(db).plan_visible(task):
        raise ValueError("goal_not_found")
    plan = GoalPlan.model_validate((task.task_state or {}).get("goal"))
    originals = {step.id: step.model_dump(mode="json") for step in plan.steps}
    steps: list[dict[str, Any]] = []
    for step in changes["steps"]:
        if not isinstance(step, dict):
            raise ValueError("plan_changes_invalid")
        steps.append({**originals.get(str(step.get("id", "")), {}), **step})
    return {**changes, "steps": steps}


def _goal_call(db: Session, task_id: str, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """统一的 Goal 写入口：成功提交、可预期拒绝回滚并转 4xx。"""
    from aiive.task_runtime.goal_service import GoalService

    service = GoalService(db)
    try:
        if action == "confirm":
            result = service.confirm(task_id)
        elif action == "reject":
            result = service.reject(task_id, (payload or {}).get("reason", ""))
        elif action == "pause":
            result = service.pause(task_id)
        elif action == "resume":
            result = service.resume(task_id)
        elif action == "end":
            result = service.end(task_id, (payload or {}).get("reason", ""))
        elif action == "modify":
            result = service.modify(task_id, _preserve_unedited_steps(db, task_id, payload or {}))
        elif action == "start_step":
            result = service.start_step(task_id, str((payload or {}).get("step_id") or ""))
        elif action == "approve_step":
            result = service.approve_step(task_id, str((payload or {}).get("step_id") or ""))
        else:  # pragma: no cover - 路由层不会传入未知 action
            raise ValueError("unknown_goal_action")
        db.commit()
        return result
    except ValueError as error:
        # 目标服务的拒绝都发生在写入之前；回滚由 get_db 依赖统一负责，
        # 这里不再 rollback，避免把调用方（如任务中心长轮询）的事务一并撤销。
        raise _goal_http_error(error) from error


@router.get("/{task_id}/goal")
def get_agent_task_goal(task_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    from aiive.task_runtime.goal_service import GoalService

    task = TaskRepository(db).get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        return GoalService(db).detail(task)
    except ValueError as error:
        raise _goal_http_error(error) from error


class AnswerGoalQuestionRequest(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")
    step_id: str = Field(min_length=1, max_length=64)
    question_id: str | None = Field(default=None, min_length=1, max_length=128)
    answer: str = Field(min_length=1, max_length=2000)
    intent: Literal["answer", "modify_plan", "reject"] = "answer"
    plan_changes: dict[str, Any] | None = None


@router.post("/{task_id}/goal/questions/answer")
def answer_goal_step_question(task_id: str, request: AnswerGoalQuestionRequest,
                              db: Session = Depends(get_db)) -> dict[str, Any]:
    from aiive.task_runtime.goal_plan import GoalPlan
    from aiive.task_runtime.goal_questions import load_question, resolve_question
    from aiive.task_runtime.goal_service import GoalError, GoalService
    from aiive.task_runtime.read_repository import record_input_source

    try:
        with db.begin_nested():
            task = TaskReadRepository(db).get_task(task_id, for_update=True)
            if task is None or not GoalService.is_goal_task(task):
                raise HTTPException(status_code=404, detail="goal_not_found")
            try:
                plan = GoalPlan.model_validate((task.task_state or {}).get("goal"))
            except ValueError as error:
                raise HTTPException(status_code=409, detail="goal_not_found") from error
            step = plan.step(request.step_id)
            if plan.status != "active" or step is None or step.status != "waiting_user":
                raise HTTPException(status_code=409, detail="goal_or_step_not_waiting")
            question = None
            if request.question_id:
                question = load_question(db, request.question_id)
                if not question or not question.is_open or question.task_id != task.id or question.step_id != step.id:
                    raise HTTPException(status_code=409, detail="question_not_open")
            else:
                # The legacy fallback is available only when this step has never
                # had a recorded question; hidden and closed questions fail closed.
                recorded = db.query(AgentTaskEvent.id).filter(
                    AgentTaskEvent.task_id == task.id,
                    AgentTaskEvent.event_type == "goal_question_asked",
                    AgentTaskEvent.payload["step_id"].as_string() == step.id,
                ).first()
                if recorded or step.kind != "autonomous" or not step.note.strip():
                    raise HTTPException(status_code=409, detail="question_id_required")
            text = request.answer.strip()
            if not text:
                raise HTTPException(status_code=422, detail="answer_required")
            user_event_id = record_input_source(db, task, {"answer": text, "intent": request.intent,
                                                           "plan_changes": request.plan_changes})
            outcome = GoalService(db).answer_step_question(
                task.id, step.id, answer=text, question_id=request.question_id or "",
                user_event_id=user_event_id, intent=request.intent,
                plan_changes=_preserve_unedited_steps(db, task.id, request.plan_changes)
                if request.plan_changes is not None else None,
            )
            if question and not resolve_question(db, question=question, user_event_id=user_event_id,
                    answer=text, intent=request.intent, outcome=outcome):
                raise HTTPException(status_code=409, detail="question_already_resolved")
        db.commit()
        return {"status": "applied", "task_id": task_id, "step_id": request.step_id,
                "question_id": request.question_id, "user_event_id": user_event_id, **outcome}
    except GoalError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@router.post("/{task_id}/goal/confirm")
def confirm_agent_task_goal(task_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    return _goal_call(db, task_id, "confirm")


@router.post("/{task_id}/goal/reject")
def reject_agent_task_goal(
    task_id: str, request: GoalRejectRequest | None = None, db: Session = Depends(get_db),
) -> dict[str, Any]:
    return _goal_call(db, task_id, "reject", {"reason": (request.reason if request else "")})


@router.post("/{task_id}/goal/pause")
def pause_agent_task_goal(task_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    return _goal_call(db, task_id, "pause")


@router.post("/{task_id}/goal/resume")
def resume_agent_task_goal(task_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    return _goal_call(db, task_id, "resume")


@router.post("/{task_id}/goal/end")
def end_agent_task_goal(
    task_id: str, request: GoalRejectRequest | None = None, db: Session = Depends(get_db),
) -> dict[str, Any]:
    return _goal_call(db, task_id, "end", {"reason": (request.reason if request else "")})


@router.post("/{task_id}/goal/modify")
def modify_agent_task_goal(
    task_id: str, request: GoalModifyRequest, db: Session = Depends(get_db),
) -> dict[str, Any]:
    return _goal_call(db, task_id, "modify", request.model_dump(exclude_none=True))


@router.post("/{task_id}/goal/steps/{step_id}/start")
def start_agent_task_goal_step(
    task_id: str, step_id: str, db: Session = Depends(get_db),
) -> dict[str, Any]:
    return _goal_call(db, task_id, "start_step", {"step_id": step_id})


@router.post("/{task_id}/goal/steps/{step_id}/approve")
def approve_agent_task_goal_step(
    task_id: str, step_id: str, db: Session = Depends(get_db),
) -> dict[str, Any]:
    """审批 approval_required 步骤；通过后运行时才会执行该步骤。"""
    return _goal_call(db, task_id, "approve_step", {"step_id": step_id})

@router.get("/{task_id}/evidence/{evidence_id}")
def read_task_evidence(
    task_id: str,
    evidence_id: str,
    offset: int = Query(default=0, ge=0),
    max_bytes: int = Query(default=65536, ge=1, le=1_048_576),
    db: Session = Depends(get_db),
) -> Response:
    evidence = TaskReadRepository(db).get_evidence(task_id, evidence_id)
    if evidence is None or evidence.task_id != task_id:
        raise HTTPException(status_code=404, detail="Evidence 不存在")
    try:
        data, truncated = EvidenceStore.read(db, evidence, offset, max_bytes)
    except TaskContentUnavailable as error:
        raise HTTPException(status_code=404, detail="Evidence 不存在") from error
    return Response(
        content=data,
        media_type=evidence.mime_type,
        headers={
            "X-AIive-Content-Hash": evidence.content_hash,
            "X-AIive-Truncated": "true" if truncated else "false",
            "X-AIive-Next-Offset": str(offset + len(data)),
        },
    )


@router.get("/{task_id}/artifacts/{artifact_id}")
def read_task_artifact(
    task_id: str,
    artifact_id: str,
    offset: int = Query(default=0, ge=0),
    max_bytes: int = Query(default=1_048_576, ge=1, le=1_048_576),
    db: Session = Depends(get_db),
) -> Response:
    artifact = TaskReadRepository(db).get_artifact(task_id, artifact_id)
    if artifact is None or artifact.task_id != task_id:
        raise HTTPException(status_code=404, detail="Artifact 不存在")
    try:
        data, truncated = artifact_bytes(db, artifact, offset, max_bytes)
    except TaskContentUnavailable as error:
        raise HTTPException(status_code=404, detail="Artifact 不存在") from error
    # Header 只使用 ASCII fallback + RFC 5987 编码，拒绝文件名中的路径和换行语义。
    raw_name = PurePath(artifact.name.replace("\\", "/")).name
    safe_name = "".join(char if char.isascii() and (char.isalnum() or char in "._-") else "_" for char in raw_name)
    safe_name = safe_name.strip(".")[:120] or "artifact"
    encoded_name = quote(raw_name or "artifact", safe="")
    return Response(
        content=data,
        media_type=artifact.mime_type,
        headers={
            "Content-Disposition": (
                f'attachment; filename="{safe_name}"; filename*=UTF-8\'\'{encoded_name}'
            ),
            "X-AIive-Content-Hash": artifact.content_hash,
            "X-AIive-Truncated": "true" if truncated else "false",
            "X-AIive-Next-Offset": str(offset + len(data)),
        },
    )


@router.websocket("/ws/{task_id}")
async def agent_task_event_socket(websocket: WebSocket, task_id: str) -> None:
    """轻量事件流；断线后客户端使用 sequence 从 REST 补齐。"""
    await websocket.accept()
    # 首帧认证通过后才读取任务事件；认证失败直接关闭，不泄露任何任务数据。
    if await authenticate_websocket(websocket) is None:
        return
    raw_cursor = websocket.query_params.get("after_sequence", "0")
    cursor: int | None
    if raw_cursor == "latest":
        cursor = None
    else:
        try:
            cursor = max(0, int(raw_cursor))
        except ValueError:
            cursor = 0
    try:
        while True:
            db = SessionLocal()
            try:
                if TaskReadRepository(db).get_task(task_id) is None:
                    await websocket.close(code=1008, reason="task not found")
                    return
                if cursor is None:
                    latest = db.query(AgentTaskEvent.sequence).filter(
                        AgentTaskEvent.task_id == task_id,
                    ).order_by(AgentTaskEvent.sequence.desc()).first()
                    cursor = int(latest[0]) if latest else 0
                events = TaskReadRepository(db).events(task_id, cursor, 200)
                for item in events:
                    cursor = int(item.sequence)
                    await websocket.send_text(json.dumps({
                        "type": "task_event",
                        "data": {
                            "id": item.id, "sequence": item.sequence,
                            "event_type": item.event_type, "visibility": item.visibility,
                            "run_id": item.run_id, "action_id": item.action_id,
                            "payload": item.payload or {}, "created_at": str(item.created_at),
                        },
                    }, ensure_ascii=False))
            finally:
                db.close()
            try:
                await asyncio.wait_for(websocket.receive_text(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
    except WebSocketDisconnect:
        pass
