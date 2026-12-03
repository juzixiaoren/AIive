"""Import unfinished goal plans into agent working memory and preserve consent boundaries."""
from copy import deepcopy

import sqlalchemy as sa
from alembic import op
from datetime import datetime, timezone

revision = "b76f4315e210"
down_revision = "21c785dab4e9"
branch_labels = None
depends_on = None

tasks = sa.table(
    "agent_tasks", sa.column("id", sa.String), sa.column("executor_type", sa.String),
    sa.column("task_state", sa.JSON), sa.column("status", sa.String), sa.column("task_brief", sa.JSON),
    sa.column("budgets", sa.JSON), sa.column("usage", sa.JSON),
    sa.column("wake_at", sa.DateTime(timezone=True)), sa.column("version", sa.Integer),
)
watches = sa.table("agent_task_watches", sa.column("task_id", sa.String), sa.column("status", sa.String),
                   sa.column("config", sa.JSON))


def upgrade():
    conn = op.get_bind()
    day = datetime.now(timezone.utc).date().isoformat()
    cursor = ""
    while rows := conn.execute(sa.select(tasks).where(tasks.c.id > cursor).order_by(tasks.c.id).limit(100)).mappings().all():
        for row in rows:
            state = dict(row["task_state"] or {})
            plan = state.get("goal")
            values = {}
            pending = state.get("pending_report") or {}
            if pending.get("budget_exhausted"):
                state.pop("pending_report", None)
                values["task_state"] = state
            if row["executor_type"] == "deterministic":
                values["executor_type"] = "agent"
                # The brief still records the requested call. Only a persisted Action may be dispatched.
                state.pop("deterministic_action_proposed", None)
            if isinstance(plan, dict) and row["status"] not in {"succeeded", "cancelled"}:
                state.pop("goal")
                state["legacy_goal_revision"] = plan.get("revision", 1)
                values["budgets"] = {**(row["budgets"] or {}), "period": "day"}
                state["quota_window"] = {"day": day, "baseline": {
                    key: (row["usage"] or {}).get(key, 0)
                    for key in ("runs", "actions", "model_calls", "tool_failures", "prompt_tokens", "completion_tokens")
                }}
                # Preserve the complete original schedule as migration input. Agent notes remain editable.
                state["imported_goal"] = deepcopy(plan)
                if not isinstance(state.get("plan"), list):
                    state["plan"] = []
                holds = []
                if plan.get("status") != "active":
                    holds.append("goal:" + str(plan.get("status")))
                for step in plan.get("steps") or []:
                    if not isinstance(step, dict) or not step.get("id") or step.get("status") in {"done", "skipped"}:
                        continue
                    if step.get("kind") == "approval_required" and not step.get("approved_at"):
                        holds.append("approval:" + step["id"])
                    elif step.get("status") == "waiting_user":
                        holds.append("input:" + step["id"])
                    if step.get("status") == "running":
                        state.setdefault("interrupted_goal_steps", []).append(step["id"])
                if holds:
                    state["resume_requirements"] = holds
                if row["status"] in {"queued", "blocked_user"}:
                    values["status"] = "blocked_user" if holds else "queued"
                values.update(wake_at=None, version=row["version"] + 1)
                # The scheduler repairs queued tasks transactionally. The agent reads all saved schedules.
                conn.execute(watches.update().where(watches.c.task_id == row["id"], watches.c.status == "active",
                             watches.c.config["goal_step_id"].as_string().is_not(None)).values(status="paused"))
            if values:
                conn.execute(tasks.update().where(tasks.c.id == row["id"]).values(**{**values, "task_state": state}))
        cursor = rows[-1]["id"]


def downgrade():
    conn = op.get_bind()
    imported = conn.execute(sa.select(tasks.c.id).where(
        tasks.c.task_state["legacy_goal_revision"].as_integer().is_not(None),
    ).limit(1)).first()
    if imported:
        raise RuntimeError("Restore a pre-upgrade backup to recover the old step execution semantics.")
