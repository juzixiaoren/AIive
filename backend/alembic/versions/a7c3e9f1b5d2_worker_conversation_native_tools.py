"""Worker 对话与原生工具调用：移除任务级预算，Action 与 tool_call 配对。

- agent_tasks.budgets 删除；用量统计（usage）保留。
- budget_pause / quota_window 与旧上下文容量暂停（worker_context_budget_exceeded、
  llm_context_window_exceeded）清除；清除后无待确认项的 blocked_user 任务回到队列。
- 供应商限流/额度暂停（llm_rate_limited / llm_quota_exhausted）及未知原因的
  execution_pause 原样保留，包括 task_state、wake_at 和已有 Watch。
- agent_actions 增加 tool_call_id（Task 内唯一），删除无人读取的 cancel_requested_at。
"""
import sqlalchemy as sa
from alembic import op

revision = "a7c3e9f1b5d2"
down_revision = "ef31b581a402"
branch_labels = None
depends_on = None

tasks = sa.table(
    "agent_tasks", sa.column("id", sa.String), sa.column("status", sa.String),
    sa.column("task_state", sa.JSON), sa.column("version", sa.Integer),
    sa.column("wake_at", sa.DateTime(timezone=True)),
)
LEGACY_CONTEXT_PAUSE_REASONS = frozenset({
    "worker_context_budget_exceeded",
    "llm_context_window_exceeded",
})


def upgrade():
    conn = op.get_bind()
    cursor = ""
    query = sa.select(tasks).where(
        tasks.c.status.not_in(("succeeded", "partial", "failed", "cancelled")),
    ).order_by(tasks.c.id)
    while rows := conn.execute(query.where(tasks.c.id > cursor).limit(200)).mappings().all():
        for row in rows:
            state = dict(row["task_state"] or {})
            pause = state.get("execution_pause")
            legacy_pause = isinstance(pause, dict) and pause.get("reason") in LEGACY_CONTEXT_PAUSE_REASONS
            cleared = "budget_pause" in state or legacy_pause
            if not cleared and "quota_window" not in state:
                continue
            state.pop("budget_pause", None)
            state.pop("quota_window", None)
            if legacy_pause:
                state.pop("execution_pause")
            changes = {"task_state": state}
            if (cleared and "execution_pause" not in state and row["status"] == "blocked_user"
                    and not state.get("resume_requirements")):
                changes.update(status="queued", version=(row["version"] or 0) + 1, wake_at=None)
            conn.execute(tasks.update().where(tasks.c.id == row["id"]).values(**changes))
        cursor = rows[-1]["id"]
    op.drop_column("agent_tasks", "budgets")
    with op.batch_alter_table("agent_actions") as batch:
        batch.add_column(sa.Column("tool_call_id", sa.String(128), nullable=True))
        batch.create_unique_constraint("uq_agent_action_task_tool_call", ["task_id", "tool_call_id"])
        batch.drop_column("cancel_requested_at")


def downgrade():
    with op.batch_alter_table("agent_actions") as batch:
        batch.add_column(sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True))
        batch.drop_constraint("uq_agent_action_task_tool_call", type_="unique")
        batch.drop_column("tool_call_id")
    op.add_column("agent_tasks", sa.Column("budgets", sa.JSON, nullable=False, server_default="{}"))
