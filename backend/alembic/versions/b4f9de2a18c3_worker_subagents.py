"""Link Worker subagents to their owning task."""
import sqlalchemy as sa
from alembic import op

revision = "b4f9de2a18c3"
down_revision = "a7c3e9f1b5d2"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("agent_tasks") as batch:
        batch.add_column(sa.Column("parent_task_id", sa.String(36), nullable=True))
        batch.add_column(sa.Column("delegation_id", sa.String(128), nullable=True))
        batch.create_foreign_key("fk_agent_task_parent", "agent_tasks", ["parent_task_id"], ["id"], ondelete="CASCADE")
        batch.create_unique_constraint("uq_agent_task_parent_delegation", ["parent_task_id", "delegation_id"])


def downgrade():
    with op.batch_alter_table("agent_tasks") as batch:
        batch.drop_constraint("uq_agent_task_parent_delegation", type_="unique")
        batch.drop_constraint("fk_agent_task_parent", type_="foreignkey")
        batch.drop_column("delegation_id")
        batch.drop_column("parent_task_id")
