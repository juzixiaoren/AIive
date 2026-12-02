"""Persist workspace placement and map legacy acceptance criteria.

Revision ID: 21c785dab4e9
Revises: 4f638a2c19de
"""
from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa
from alembic import op

revision = "21c785dab4e9"
down_revision = "4f638a2c19de"
branch_labels = None
depends_on = None

tasks = sa.table(
    "agent_tasks", sa.column("id", sa.String), sa.column("task_brief", sa.JSON), sa.column("task_state", sa.JSON),
)


def _backfill_acceptance(brief):
    requirements = brief.get("acceptance_criteria") or []
    if not requirements:
        return
    contract = dict(brief.get("verification_contract") or {})
    criteria = [dict(item) for item in contract.get("criteria") or []]
    mapped = {item["acceptance_index"] for item in criteria if item.get("acceptance_index") is not None}
    used_ids = {item["id"] for item in criteria}
    for index, requirement in enumerate(requirements, 1):
        if index in mapped:
            continue
        description = requirement.strip()
        match = next((item for item in criteria
                      if item.get("acceptance_index") is None and item["description"].strip() == description), None)
        if match is not None:
            match.update(acceptance_index=index, required=True)
            continue
        identity = f"acceptance-{index}"
        suffix = 1
        while identity in used_ids:
            suffix += 1
            identity = f"acceptance-{index}-{suffix}"
        used_ids.add(identity)
        criteria.append({
            "id": identity, "description": description[:1000] or f"Acceptance requirement {index}",
            "verification": "agent_judgment", "required": True, "capability_id": "", "acceptance_index": index,
        })
    brief["verification_contract"] = {**contract, "criteria": criteria}


def upgrade():
    op.add_column("agent_actions", sa.Column("workspace_id", sa.String(36), nullable=True))
    conn = op.get_bind()
    cursor = ""
    while rows := conn.execute(
        sa.select(tasks).where(tasks.c.id > cursor).order_by(tasks.c.id).limit(250),
    ).mappings().all():
        for row in rows:
            brief = dict(row["task_brief"] or {})
            state = dict(row["task_state"] or {})
            workspaces = dict(state.get("workspaces") or {})
            backend = dict(workspaces.get("backend") or {})
            requests = [dict(item) for item in brief.get("workspace_requests") or []]
            had_backend = False
            for index, request in enumerate(requests):
                remote = request["resource"] == "desktop_directory"
                if not remote and not had_backend:
                    had_backend = True
                    request.setdefault("workspace_id", "backend")
                    if backend:
                        backend.update(workspace_id="backend", resource=request["resource"],
                                       request_root=request["root"], access=request["access"],
                                       purpose=request.get("purpose", ""))
                        workspaces["backend"] = backend
                else:
                    request.setdefault("workspace_id", str(uuid5(
                        NAMESPACE_URL, f"aiive-workspace:{row['id']}:{index}",
                    )))
            if requests:
                brief["workspace_requests"] = requests
            if workspaces:
                state["workspaces"] = workspaces
            _backfill_acceptance(brief)
            conn.execute(tasks.update().where(tasks.c.id == row["id"]).values(task_brief=brief, task_state=state))
            cursor = row["id"]


def downgrade():
    # Keep request IDs and receipt provenance in JSON so a re-upgrade can recover every workspace.
    op.drop_column("agent_actions", "workspace_id")
