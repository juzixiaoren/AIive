"""Refresh captured Turn episodes that have retained tool receipt Events."""
from datetime import datetime, timezone
from uuid import uuid4

import sqlalchemy as sa
from alembic import op

revision = "ef31b581a402"
down_revision = "c21ad63984b1"
branch_labels = depends_on = None


def upgrade():
    conn = op.get_bind()
    meta = sa.MetaData()
    episodes = sa.Table("experience_episodes", meta, autoload_with=conn)
    turns = sa.Table("turn_records", meta, autoload_with=conn)
    events = sa.Table("events", meta, autoload_with=conn)
    jobs = sa.Table("outbox_jobs", meta, autoload_with=conn)
    receipt = sa.exists(sa.select(events.c.id).where(
        events.c.thread_id == turns.c.thread_id,
        events.c.turn_id == turns.c.turn_id,
        events.c.event_type == "tool_result",
        events.c.payload["status"].as_string().in_(("completed", "succeeded", "failed", "execution_unknown")),
        sa.func.coalesce(events.c.payload["protocol_only"].as_boolean(), False).is_(False),
    ))
    query = sa.select(episodes.c.id, episodes.c.source_id).join(turns, turns.c.id == episodes.c.source_id).where(
        episodes.c.kind == "turn", receipt,
    )
    cursor = ""
    while rows := conn.execute(query.where(episodes.c.id > cursor).order_by(episodes.c.id).limit(200)).all():
        now = datetime.now(timezone.utc)
        conn.execute(jobs.insert(), [{
            "id": str(uuid4()), "operation_id": "experience_reindex_tool_trace:" + identity,
            "job_type": "experience_capture", "status": "pending", "retry_count": 0, "max_retries": 3,
            "schema_version": 1, "available_at": now, "created_at": now, "updated_at": now,
            "payload": {"turn_record_id": source, "schema_version": 1},
        } for identity, source in rows])
        cursor = rows[-1][0]


def downgrade():
    # Existing summaries and signals are readable by the previous release.
    jobs = sa.table("outbox_jobs", sa.column("operation_id"), sa.column("status"))
    op.execute(jobs.delete().where(jobs.c.operation_id.startswith("experience_reindex_tool_trace:"),
                                   jobs.c.status == "pending"))
