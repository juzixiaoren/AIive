"""Search projections for captured episodes and durable separation of imported goal schedules."""
import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector

revision = "c21ad63984b1"
down_revision = "b76f4315e210"
branch_labels = depends_on = None

old_sources = "source_type IN ('memory_record','segment_summary','epoch_checkpoint')"
new_sources = old_sources[:-1] + ",'experience_episode')"


def change_sources(expression):
    with op.batch_alter_table("retrieval_index_entries") as table:
        table.drop_constraint("ck_retrieval_entry_src", type_="check")
        table.create_check_constraint("ck_retrieval_entry_src", expression)


def upgrade():
    op.add_column("task_evidence", sa.Column("checkpoint_version", sa.Integer()))
    op.create_index("ix_evidence_task_checkpoint", "task_evidence", ["task_id", "checkpoint_version"])
    op.add_column("experience_episodes", sa.Column("trajectory", sa.JSON()))
    op.add_column("experience_episodes", sa.Column("embedding_model", sa.String(128)))
    op.add_column("experience_episodes", sa.Column("embedding", Vector(512).with_variant(sa.JSON(), "sqlite")))
    change_sources(new_sources)
    conn = op.get_bind()
    tasks = sa.table("agent_tasks", sa.column("id"), sa.column("task_state", sa.JSON))
    checkpoints = sa.table("agent_task_checkpoints", sa.column("task_id"), sa.column("version"),
                           sa.column("state", sa.JSON), sa.column("plan", sa.JSON))
    cursor = ""
    while rows := conn.execute(sa.select(tasks).where(tasks.c.id > cursor,
            tasks.c.task_state["legacy_goal_revision"].as_integer().is_not(None))
            .order_by(tasks.c.id).limit(100)).mappings().all():
        for row in rows:
            state = dict(row["task_state"])
            if "imported_goal" in state:
                continue
            plan = state.get("plan")
            original = None
            for snapshot, archived_plan in conn.execute(sa.select(checkpoints.c.state, checkpoints.c.plan)
                    .where(checkpoints.c.task_id == row["id"]).order_by(checkpoints.c.version.desc())):
                saved = (snapshot.get("task_state") or {}).get("goal") or archived_plan
                if isinstance(saved, dict) and saved.get("revision") == state["legacy_goal_revision"]:
                    original = saved
                    break
                if original is None and isinstance(saved, dict) and saved.get("steps"):
                    original = saved
            imported = original or (plan if isinstance(plan, dict) else {})
            state["imported_goal"] = imported
            state["interrupted_goal_steps"] = [step["id"] for step in imported.get("steps", [])
                                                if step.get("status") in {"interrupted", "running"}]
            if not isinstance(plan, list):
                state["plan"] = []
            if not imported:
                state["resume_requirements"] = list(dict.fromkeys([
                    *state.get("resume_requirements", []), "missing_historical_schedule",
                ]))
            conn.execute(tasks.update().where(tasks.c.id == row["id"]).values(task_state=state))
        cursor = rows[-1]["id"]
    # Reuse the fenced capture worker to project historical episodes and recheck Forget.
    from uuid import uuid4
    from datetime import datetime, timezone
    jobs = sa.Table("outbox_jobs", sa.MetaData(), autoload_with=conn)
    episodes = sa.table("experience_episodes", sa.column("id"), sa.column("kind"), sa.column("source_id"))
    cursor = ""
    while rows := conn.execute(sa.select(episodes).where(episodes.c.id > cursor)
                               .order_by(episodes.c.id).limit(100)).all():
        now = datetime.now(timezone.utc)
        for identity, kind, source in rows:
            key = "task_id" if kind == "task" else "turn_record_id"
            conn.execute(jobs.insert().values(id=str(uuid4()), operation_id="experience_reindex:" + identity,
                         job_type="experience_capture", status="pending", retry_count=0, max_retries=3,
                         schema_version=1, available_at=now, created_at=now, updated_at=now,
                         payload={key: source, "schema_version": 1}))
        cursor = rows[-1][0]


def downgrade():
    op.drop_index("ix_evidence_task_checkpoint", table_name="task_evidence")
    op.drop_column("task_evidence", "checkpoint_version")
    conn = op.get_bind()
    conn.execute(sa.text("DELETE FROM retrieval_index_tokens WHERE entry_id IN "
                         "(SELECT id FROM retrieval_index_entries WHERE source_type='experience_episode')"))
    conn.execute(sa.text("DELETE FROM retrieval_index_entries WHERE source_type='experience_episode'"))
    change_sources(old_sources)
    for name in ("embedding", "embedding_model", "trajectory"):
        op.drop_column("experience_episodes", name)
