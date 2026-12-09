"""Remove Worker workspace state from tasks and actions."""
import json

import sqlalchemy as sa
from alembic import op

revision = "c7e9a1b4d8f2"
down_revision = "b4f9de2a18c3"
branch_labels = None
depends_on = None

_BRIEF_KEYS = ("workspace_requests",)
_SCOPE_KEYS = (
    "allowed_roots", "allowed_hosts", "allow_network", "read_only",
    "resolve_roots", "resolve_network", "unrestricted_local", "approve_outside_workspace",
)
_STATE_KEYS = ("workspaces", "workspace_delivery", "promotion_workspace_hash")


def upgrade():
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, task_brief, task_state FROM agent_tasks")).fetchall()
    for row in rows:
        raw_brief = row.task_brief
        raw_state = row.task_state
        brief = json.loads(raw_brief) if isinstance(raw_brief, str) else dict(raw_brief or {})
        state = json.loads(raw_state) if isinstance(raw_state, str) else dict(raw_state or {})
        changed = False
        for key in _BRIEF_KEYS:
            if key in brief:
                brief.pop(key)
                changed = True
        scope = brief.get("scope")
        if isinstance(scope, dict):
            for key in _SCOPE_KEYS:
                if key in scope:
                    scope.pop(key)
                    changed = True
        for key in _STATE_KEYS:
            if key in state:
                state.pop(key)
                changed = True
        failures = state.get("action_failures")
        if isinstance(failures, list) and any(isinstance(item, dict) and "workspace_id" in item for item in failures):
            state["action_failures"] = [
                {key: value for key, value in item.items() if key != "workspace_id"} if isinstance(item, dict) else item
                for item in failures
            ]
            changed = True
        if changed:
            serialize = json.dumps if bind.dialect.name == "sqlite" else lambda value: value
            bind.execute(
                sa.text("UPDATE agent_tasks SET task_brief = :brief, task_state = :state WHERE id = :id"),
                {"id": row.id, "brief": serialize(brief), "state": serialize(state)},
            )
    with op.batch_alter_table("agent_actions") as batch:
        batch.drop_column("workspace_id")


def downgrade():
    with op.batch_alter_table("agent_actions") as batch:
        batch.add_column(sa.Column("workspace_id", sa.String(36), nullable=True))
