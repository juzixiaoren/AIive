"""Correct pending inbox entries for previously failed reminders."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "c94b1d6ea753"
down_revision = "6d9e20b18c4a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    events = sa.table("events", sa.column("trace_id"), sa.column("thread_id"),
                      sa.column("event_type"), sa.column("payload", sa.JSON()))
    tasks = sa.table("tasks", sa.column("id"), sa.column("thread_id"),
                     sa.column("status"), sa.column("task_type"))
    payload = events.c.payload
    task_id = sa.func.coalesce(payload["reminder_task_id"].as_string(),
                               payload["task_id"].as_string(), events.c.trace_id)
    failed_task = sa.select(tasks.c.id).where(
        tasks.c.id == task_id, tasks.c.status == "failed", tasks.c.task_type == "reminder",
        sa.func.coalesce(tasks.c.thread_id, "system") == events.c.thread_id,
    ).exists()
    if op.get_context().dialect.name == "postgresql":
        updated = sa.cast(sa.cast(payload, JSONB).op("||")(sa.literal_column("""'{"status":"failed"}'::jsonb""")), sa.JSON)
    else:
        updated = sa.func.json_set(payload, "$.status", "failed")
    op.execute(events.update().where(
        events.c.event_type == "reminder_created", payload["status"].as_string() == "pending",
        sa.func.coalesce(payload["dismissed"].as_boolean(), False).is_(False), failed_task,
    ).values(payload=updated))


def downgrade() -> None:
    # A data correction remains true after rollback. No schema changes to undo.
    pass
