"""长期目标（Goal）生命周期与事件驱动推进的验收测试（全离线，Fake LLM）。"""
from __future__ import annotations


import uuid
from datetime import datetime, timedelta

import pytest

from aiive.db.models import (
    AgentTask,
    AgentTaskEvent,
    AgentTaskWatch,
    Event,
    OutboxJob,
    Thread,
)
from aiive.task_runtime.goal_plan import GoalStepStatus, parse_datetime
from aiive.task_runtime.goal_service import GoalError, GoalService
from aiive.task_runtime.repository import TaskRepository, utcnow
from aiive.task_runtime.schemas import TaskStatus
from aiive.task_runtime.watchers import WatcherService




def _thread(db) -> Thread:
    thread = Thread(id=str(uuid.uuid4()), title="long term goal test")
    db.add(thread)
    db.flush()
    return thread


def _plan(**overrides) -> dict:
    plan = {
        "summary": "三个月后开始求职，每周三模拟面试",
        "deadline": "2027-01-31",
        "acceptance": ["简历完成", "至少三次模拟面试"],
        "timezone": "Asia/Shanghai",
        "steps": [
            {"id": "resume", "title": "整理简历", "kind": "autonomous", "acceptance": ["简历文件存在"]},
            {"id": "portfolio", "title": "整理作品集", "kind": "autonomous"},
        ],
    }
    plan.update(overrides)
    return plan


def _propose(db, thread: Thread, plan: dict | None = None) -> AgentTask:
    task = TaskRepository(db).create_task(
        thread_id=thread.id,
        goal="三个月后开始求职",
        title="求职计划",
        # 测试只需要一个确定可执行的能力；真实提案走 unified 能力面。
        task_brief={"scope": {"allowed_capabilities": ["get_runtime_identity"]}},
        enqueue=False,
    )
    GoalService(db).attach_plan(task, plan or _plan())
    db.commit()
    return task


def _fresh(db, task: AgentTask) -> AgentTask:
    db.expire_all()
    stored = db.get(AgentTask, task.id)
    assert stored is not None
    return stored


def _jobs(db, task_id: str) -> list[OutboxJob]:
    return db.query(OutboxJob).filter(
        OutboxJob.job_type == "agent_task_run",
        OutboxJob.operation_id.like(f"agent_task_run:{task_id}:%"),
    ).all()


def _notifications(db, task_id: str, category: str | None = None) -> list[Event]:
    events = db.query(Event).filter(
        Event.trace_id == task_id,
        Event.event_type == "notification_created",
    ).all()
    if category is None:
        return events
    return [item for item in events if (item.payload or {}).get("category") == category]


def _active_watches(db, task_id: str) -> list[AgentTaskWatch]:
    return db.query(AgentTaskWatch).filter(
        AgentTaskWatch.task_id == task_id,
        AgentTaskWatch.status == "active",
    ).all()


def _make_due(db, watch: AgentTaskWatch, *, at: datetime | None = None) -> None:
    when = at or (utcnow() - timedelta(minutes=1))
    watch.config = {**(watch.config or {}), "at": when.isoformat()}
    watch.next_check_at = when
    db.flush()


def _poll(db) -> int:
    triggered = WatcherService(db).poll_due()
    db.commit()
    return triggered








# ----------------------------------------------------------------------
# 1. 提案未确认不执行；确认只启动一次
# ----------------------------------------------------------------------
def test_proposal_does_not_run_before_confirmation_and_confirm_starts_once(db_session) -> None:
    task = _propose(db_session, _thread(db_session))
    stored = _fresh(db_session, task)

    assert stored.status == TaskStatus.BLOCKED_USER.value
    assert stored.wake_at is not None
    assert _jobs(db_session, task.id) == []
    assert GoalService(db_session).detail(stored)["plan"]["status"] == "proposed"

    GoalService(db_session).confirm(task.id)
    db_session.commit()
    jobs = _jobs(db_session, task.id)
    assert len(jobs) == 1
    assert jobs[0].payload["trigger"] == "goal_confirmed"

    with pytest.raises(GoalError):
        GoalService(db_session).confirm(task.id)
    assert len(_jobs(db_session, task.id)) == 1


# ----------------------------------------------------------------------
# 2. 单步完成后更新进度并推进下一步
# ----------------------------------------------------------------------




# ----------------------------------------------------------------------
# 3. 无证据不得标记成功
# ----------------------------------------------------------------------


# ----------------------------------------------------------------------
# 4. 等待用户输入只阻塞依赖步骤
# ----------------------------------------------------------------------


# ----------------------------------------------------------------------
# 5. 定时触发通过 Outbox 执行且不重复
# ----------------------------------------------------------------------






# ----------------------------------------------------------------------
# 6. 重启恢复
# ----------------------------------------------------------------------


# ----------------------------------------------------------------------
# 7. 暂停 / 恢复 / 修改 / 结束
# ----------------------------------------------------------------------
def test_pause_resume_modify_end_invalidate_old_plan(db_session) -> None:
    at = (utcnow() + timedelta(days=3)).isoformat()
    plan = {
        "summary": "生命周期",
        "steps": [
            {"id": "first", "title": "第一步", "kind": "autonomous"},
            {"id": "later", "title": "后续", "kind": "autonomous", "schedule": {"kind": "once", "at": at}},
        ],
    }
    task = _propose(db_session, _thread(db_session), plan)
    GoalService(db_session).confirm(task.id)
    db_session.commit()
    assert len(_jobs(db_session, task.id)) == 1

    GoalService(db_session).pause(task.id)
    db_session.commit()
    stored = _fresh(db_session, task)
    assert stored.status == TaskStatus.BLOCKED_USER.value
    assert GoalService(db_session).load_plan(stored).status == "paused"
    assert _active_watches(db_session, task.id) == []

    GoalService(db_session).resume(task.id)
    db_session.commit()
    stored = _fresh(db_session, task)
    assert stored.status == TaskStatus.QUEUED.value
    assert len(_jobs(db_session, task.id)) == 2

    before = GoalService(db_session).load_plan(stored)
    new_at = (utcnow() + timedelta(days=10)).isoformat()
    updated = GoalService(db_session).modify(task.id, {
        "steps": [
            {"id": "first", "title": "第一步", "kind": "autonomous"},
            {"id": "later", "title": "后续", "kind": "autonomous", "schedule": {"kind": "once", "at": new_at}},
        ]
    })
    db_session.commit()
    assert updated["plan"]["revision"] == before.revision + 1
    watches = _active_watches(db_session, task.id)
    assert len(watches) == 1
    assert parse_datetime(watches[0].config["occurrence"]) == parse_datetime(new_at)

    GoalService(db_session).end(task.id, "用户放弃")
    db_session.commit()
    stored = _fresh(db_session, task)
    assert stored.status == TaskStatus.CANCELLED.value
    assert GoalService(db_session).load_plan(stored).status == "abandoned"
    assert _active_watches(db_session, task.id) == []


# ----------------------------------------------------------------------
# 8. 预算耗尽不得自行扩大
# ----------------------------------------------------------------------


# ----------------------------------------------------------------------
# 11. 主 Agent 通过 delegate_task 提案（工具面不变）
# ----------------------------------------------------------------------


# ----------------------------------------------------------------------
# 12. REST 控制面（任务中心）
# ----------------------------------------------------------------------
def _client(db_session):
    from fastapi.testclient import TestClient

    from aiive.db.base import get_db
    from aiive.main import create_app

    app = create_app()
    app.dependency_overrides[get_db] = lambda: db_session
    return TestClient(app)


def test_goal_api_exposes_plan_and_guards_state(db_session) -> None:
    task = _propose(db_session, _thread(db_session))
    client = _client(db_session)

    detail = client.get(f"/api/agent-tasks/{task.id}/goal")
    assert detail.status_code == 200
    body = detail.json()
    assert body["plan"]["status"] == "proposed"
    assert body["summary"]["progress"]["total"] == 2

    confirmed = client.post(f"/api/agent-tasks/{task.id}/goal/confirm")
    assert confirmed.status_code == 200
    assert confirmed.json()["plan"]["status"] == "active"
    assert len(_jobs(db_session, task.id)) == 1

    again = client.post(f"/api/agent-tasks/{task.id}/goal/confirm")
    assert again.status_code == 409
    assert again.json()["detail"] == "goal_not_proposed"

    paused = client.post(f"/api/agent-tasks/{task.id}/goal/pause")
    assert paused.status_code == 200
    assert paused.json()["plan"]["status"] == "paused"

    resumed = client.post(f"/api/agent-tasks/{task.id}/goal/resume")
    assert resumed.status_code == 200
    assert resumed.json()["plan"]["status"] == "active"

    ended = client.post(f"/api/agent-tasks/{task.id}/goal/end", json={"reason": "不做了"})
    assert ended.status_code == 200
    assert ended.json()["plan"]["status"] == "abandoned"
    stored = _fresh(db_session, task)
    assert stored.status == TaskStatus.CANCELLED.value


def test_goal_api_rejects_unknown_task(db_session) -> None:
    client = _client(db_session)
    assert client.get("/api/agent-tasks/not-exist/goal").status_code == 404
    assert client.post("/api/agent-tasks/not-exist/goal/confirm").status_code == 404


# ----------------------------------------------------------------------
# 13. 真实调用链：watch 到期 → Outbox job → handler → runtime → 步骤结算
# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
# 14. approval_required：未审批不执行，审批后只启动一次
# ----------------------------------------------------------------------


# ----------------------------------------------------------------------
# 15. 交互步骤：不自动起跑，只提示；等待 24h 提醒一次
# ----------------------------------------------------------------------

def test_goal_api_approves_approval_step(db_session) -> None:
    plan = {
        "summary": "审批后执行",
        "steps": [
            {"id": "migrate", "title": "迁移数据", "kind": "approval_required"},
            {"id": "verify", "title": "校验结果", "kind": "autonomous", "depends_on": ["migrate"]},
        ],
    }
    task = _propose(db_session, _thread(db_session), plan)
    client = _client(db_session)
    assert client.post(f"/api/agent-tasks/{task.id}/goal/confirm").status_code == 200

    approved = client.post(f"/api/agent-tasks/{task.id}/goal/steps/migrate/approve")
    assert approved.status_code == 200
    assert approved.json()["plan"]["steps"][0]["approved_at"]

    again = client.post(f"/api/agent-tasks/{task.id}/goal/steps/migrate/approve")
    assert again.status_code == 409
    assert again.json()["detail"] == "step_already_approved"

    wrong = client.post(f"/api/agent-tasks/{task.id}/goal/steps/verify/approve")
    assert wrong.status_code == 409
    assert wrong.json()["detail"] == "step_not_approvable"

# ----------------------------------------------------------------------
# 16. 修改计划：执行内容变化 vs 调度时间变化
# ----------------------------------------------------------------------
def _two_step_plan(**overrides) -> dict:
    plan = {
        "summary": "求职准备",
        "steps": [
            {"id": "resume", "title": "整理简历", "kind": "autonomous", "acceptance": ["简历文件存在"]},
            {"id": "portfolio", "title": "整理作品集", "kind": "autonomous"},
        ],
    }
    plan.update(overrides)
    return plan


def _modified_event(db, task_id: str) -> dict:
    event = db.query(AgentTaskEvent).filter(
        AgentTaskEvent.task_id == task_id,
        AgentTaskEvent.event_type == "goal_modified",
    ).order_by(AgentTaskEvent.sequence.desc()).first()
    assert event is not None
    return event.payload or {}


def _seed_historical_steps(db, task, *step_ids):
    service = GoalService(db)
    plan = service.load_plan(task)
    for identity in step_ids:
        step = plan.step(identity)
        step.status = GoalStepStatus.DONE
        step.evidence_refs = [f"historical-evidence:{identity}"]
    plan.current_step_id = None
    service.save_plan(task, plan)
    db.commit()


def test_modify_content_change_invalidates_done_step_and_evidence(db_session) -> None:
    task = _propose(db_session, _thread(db_session), _two_step_plan())
    GoalService(db_session).confirm(task.id)
    db_session.commit()
    _seed_historical_steps(db_session, task, "resume")

    stored = _fresh(db_session, task)
    before = GoalService(db_session).load_plan(stored)
    assert before.step("resume").status == GoalStepStatus.DONE.value
    assert before.step("resume").evidence_refs

    # 只改验收标准（执行内容），调度时间完全没变
    GoalService(db_session).modify(task.id, {"steps": [
        {"id": "resume", "title": "整理简历", "kind": "autonomous", "acceptance": ["简历通过评审"]},
        {"id": "portfolio", "title": "整理作品集", "kind": "autonomous"},
    ]})
    db_session.commit()

    stored = _fresh(db_session, task)
    after = GoalService(db_session).load_plan(stored)
    # 内容变化后该步骤被重新排为待执行（_advance 会把它 arm 成 ready）。
    assert after.step("resume").status == GoalStepStatus.READY.value
    assert after.current_step_id == "resume"
    assert after.step("resume").evidence_refs == []
    assert after.step("resume").note == "content_changed"
    assert after.status == "active"
    payload = _modified_event(db_session, task.id)
    assert {"step_id": "resume", "reason": "content_changed"} in payload["invalidated"]
    assert payload["rescheduled"] == []


def test_modify_schedule_only_keeps_completed_step(db_session) -> None:
    at = (utcnow() + timedelta(days=2)).isoformat()
    plan = {
        "summary": "求职准备",
        "steps": [
            {"id": "resume", "title": "整理简历", "kind": "autonomous"},
            {"id": "review", "title": "周期复盘", "kind": "autonomous", "schedule": {"kind": "once", "at": at}},
        ],
    }
    task = _propose(db_session, _thread(db_session), plan)
    GoalService(db_session).confirm(task.id)
    db_session.commit()
    _seed_historical_steps(db_session, task, "resume")

    stored = _fresh(db_session, task)
    before = GoalService(db_session).load_plan(stored)
    evidence_before = list(before.step("resume").evidence_refs)
    assert before.step("resume").status == GoalStepStatus.DONE.value
    assert evidence_before

    new_at = (utcnow() + timedelta(days=9)).isoformat()
    GoalService(db_session).modify(task.id, {"steps": [
        {"id": "resume", "title": "整理简历", "kind": "autonomous"},
        {"id": "review", "title": "周期复盘", "kind": "autonomous", "schedule": {"kind": "once", "at": new_at}},
    ]})
    db_session.commit()

    stored = _fresh(db_session, task)
    after = GoalService(db_session).load_plan(stored)
    # 仅改时间：已完成步骤的完成状态与证据必须保留
    assert after.step("resume").status == GoalStepStatus.DONE.value
    assert after.step("resume").evidence_refs == evidence_before
    assert after.step("review").status == GoalStepStatus.PENDING.value
    watches = _active_watches(db_session, task.id)
    assert len(watches) == 1
    assert parse_datetime(watches[0].config["occurrence"]) == parse_datetime(new_at)
    payload = _modified_event(db_session, task.id)
    assert payload["invalidated"] == []
    assert payload["rescheduled"] == ["review"]


def test_modify_dependency_change_invalidates_downstream(db_session) -> None:
    plan = {
        "summary": "链式目标",
        "steps": [
            {"id": "a", "title": "第一步", "kind": "autonomous"},
            {"id": "b", "title": "第二步", "kind": "autonomous", "depends_on": ["a"]},
            {"id": "c", "title": "独立步骤", "kind": "autonomous"},
        ],
    }
    task = _propose(db_session, _thread(db_session), plan)
    GoalService(db_session).confirm(task.id)
    db_session.commit()
    _seed_historical_steps(db_session, task, "a", "b")
    service = GoalService(db_session)
    original = service.load_plan(task)
    original.step("c").status = GoalStepStatus.READY
    service.save_plan(task, original)

    stored = _fresh(db_session, task)
    before = GoalService(db_session).load_plan(stored)
    assert before.step("a").status == GoalStepStatus.DONE.value
    assert before.step("b").status == GoalStepStatus.DONE.value

    # 改 a 的执行内容：依赖 a 的 b 也不能继续算完成
    GoalService(db_session).modify(task.id, {"steps": [
        {"id": "a", "title": "第一步（重做）", "kind": "autonomous"},
        {"id": "b", "title": "第二步", "kind": "autonomous", "depends_on": ["a"]},
        {"id": "c", "title": "独立步骤", "kind": "autonomous"},
    ]})
    db_session.commit()

    stored = _fresh(db_session, task)
    after = GoalService(db_session).load_plan(stored)
    assert after.step("a").status == GoalStepStatus.READY.value
    assert after.current_step_id == "a"
    assert after.step("b").status == GoalStepStatus.PENDING.value
    assert after.step("b").note == "dependency_changed:a"
    assert after.step("b").evidence_refs == []
    # 与 a 无关的步骤不受影响
    assert after.step("c").status == GoalStepStatus.READY.value


def test_modify_content_change_invalidates_approval(db_session) -> None:
    plan = {
        "summary": "数据迁移",
        "steps": [
            {"id": "migrate", "title": "迁移数据", "kind": "approval_required", "acceptance": ["迁移完成"]},
            {"id": "verify", "title": "校验数据", "kind": "autonomous", "depends_on": ["migrate"]},
        ],
    }
    task = _propose(db_session, _thread(db_session), plan)
    GoalService(db_session).confirm(task.id)
    db_session.commit()
    GoalService(db_session).approve_step(task.id, "migrate")
    db_session.commit()
    _seed_historical_steps(db_session, task, "migrate")

    stored = _fresh(db_session, task)
    before = GoalService(db_session).load_plan(stored)
    assert before.step("migrate").status == GoalStepStatus.DONE.value
    assert before.step("migrate").approved_at
    jobs_before = len(_jobs(db_session, task.id))

    # 执行内容变了：旧审批不得继续授权新操作
    GoalService(db_session).modify(task.id, {"steps": [
        {
            "id": "migrate", "title": "迁移数据到新库",
            "kind": "approval_required", "acceptance": ["新旧库一致"],
        },
        {"id": "verify", "title": "校验数据", "kind": "autonomous", "depends_on": ["migrate"]},
    ]})
    db_session.commit()

    stored = _fresh(db_session, task)
    after = GoalService(db_session).load_plan(stored)
    assert after.step("migrate").approved_at is None
    assert after.step("migrate").status == GoalStepStatus.WAITING_USER.value
    assert after.step("migrate").evidence_refs == []
    assert after.step("verify").status == GoalStepStatus.PENDING.value
    assert after.step("verify").note == "dependency_changed:migrate"
    assert len(_jobs(db_session, task.id)) == jobs_before
    payload = _modified_event(db_session, task.id)
    assert payload["approval_invalidated"] == ["migrate"]

def test_repeated_approval_keeps_single_run(db_session) -> None:
    plan = {
        "summary": "审批一次",
        "steps": [{"id": "migrate", "title": "迁移数据", "kind": "approval_required"}],
    }
    task = _propose(db_session, _thread(db_session), plan)
    GoalService(db_session).confirm(task.id)
    db_session.commit()
    assert _jobs(db_session, task.id) == []

    GoalService(db_session).approve_step(task.id, "migrate")
    db_session.commit()
    stored = _fresh(db_session, task)
    approved_at = GoalService(db_session).load_plan(stored).step("migrate").approved_at
    assert approved_at
    assert len(_jobs(db_session, task.id)) == 1

    with pytest.raises(GoalError):
        GoalService(db_session).approve_step(task.id, "migrate")
    stored = _fresh(db_session, task)
    assert GoalService(db_session).load_plan(stored).step("migrate").approved_at == approved_at
    assert len(_jobs(db_session, task.id)) == 1


def test_approve_requires_dependencies_met(db_session) -> None:
    plan = {
        "summary": "顺序执行",
        "steps": [
            {"id": "a", "title": "第一步", "kind": "autonomous"},
            {"id": "b", "title": "第二步", "kind": "approval_required", "depends_on": ["a"]},
        ],
    }
    task = _propose(db_session, _thread(db_session), plan)
    GoalService(db_session).confirm(task.id)
    db_session.commit()
    assert len(_jobs(db_session, task.id)) == 1

    with pytest.raises(GoalError) as error:
        GoalService(db_session).approve_step(task.id, "b")
    assert str(error.value) == "step_dependencies_unmet"
    stored = _fresh(db_session, task)
    plan_after = GoalService(db_session).load_plan(stored)
    assert plan_after.step("b").approved_at is None
    assert len(_jobs(db_session, task.id)) == 1

def test_modify_rejected_while_step_is_running(db_session) -> None:
    task = _propose(db_session, _thread(db_session), _two_step_plan())
    GoalService(db_session).confirm(task.id)
    db_session.commit()

    stored = _fresh(db_session, task)
    repo = TaskRepository(db_session)
    repo.transition_task(stored, TaskStatus.DISPATCHING.value)
    repo.transition_task(stored, TaskStatus.RUNNING.value)
    db_session.flush()
    before_revision = GoalService(db_session).load_plan(stored).revision

    with pytest.raises(GoalError) as error:
        GoalService(db_session).modify(task.id, {"summary": "运行中改计划"})
    assert str(error.value) == "goal_running"

    stored = _fresh(db_session, task)
    plan_after = GoalService(db_session).load_plan(stored)
    assert plan_after.revision == before_revision
    assert plan_after.step("resume").status == GoalStepStatus.READY.value


def test_goal_api_preserves_retired_triggers_without_scheduling_them(db_session):
    rule = {"kind": "event_condition", "event_types": ["task_completed"], "match": {"key": "value"}}
    task = _propose(db_session, _thread(db_session), _plan(steps=[{
        "id": "legacy", "title": "历史步骤", "trigger": rule,
    }]))
    client = _client(db_session)
    url = f"/api/agent-tasks/{task.id}"
    confirmed = client.post(f"{url}/goal/confirm")
    assert confirmed.status_code == 200
    assert confirmed.json()["plan"]["blocked_reason"] == "legacy_goal_trigger_pending_migration"
    get = client.get(f"{url}/work-view").json()["goal"]["steps"][0]
    assert get["legacy_trigger_pending_migration"] and get["next_trigger_at"] is None

    for change in ({"id": "legacy", "trigger": {**rule, "event_types": ["task_cancelled"]}},
                   {"id": "legacy", "trigger": None},
                   {"id": "new", "title": "New step", "trigger": rule}):
        response = client.post(f"{url}/goal/modify", json={"steps": [change]})
        assert response.status_code == 409
        assert response.json()["detail"] == "legacy_goal_trigger_pending_migration"
    modified = client.post(f"{url}/goal/modify", json={"steps": [{"id": "legacy", "title": "保留历史规则"}]})
    assert modified.status_code == 200
    assert modified.json()["plan"]["steps"][0]["trigger"]["match"] == rule["match"]
    assert not _active_watches(db_session, task.id)
    assert not _jobs(db_session, task.id)

    replaced = client.post(f"{url}/goal/modify", json={"steps": [{"id": "manual", "title": "用户重新安排"}]})
    assert replaced.status_code == 200
    assert replaced.json()["plan"]["blocked_reason"] == ""
    assert replaced.json()["plan"]["current_step_id"] == "manual"
