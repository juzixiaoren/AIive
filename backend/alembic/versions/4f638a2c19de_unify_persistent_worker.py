"""Move persistent-task classifications to actual workspace and Skill resources.

Revision ID: 4f638a2c19de
Revises: c94b1d6ea753
"""
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "4f638a2c19de"
down_revision = "c94b1d6ea753"
branch_labels = None
depends_on = None

tasks = sa.table(
    "agent_tasks", sa.column("id", sa.String), sa.column("task_type", sa.String),
    sa.column("target_node_id", sa.String), sa.column("task_brief", sa.JSON),
    sa.column("task_state", sa.JSON), sa.column("budgets", sa.JSON),
)


actions = sa.table(
    "agent_actions", sa.column("task_id", sa.String), sa.column("target_node_id", sa.String),
    sa.column("sequence", sa.Integer), sa.column("arguments", sa.JSON),
)


def upgrade():
    from aiive.project_paths import source_root
    from aiive.control.scope import PATH_ARGUMENTS, path_within

    conn = op.get_bind()
    canonical = source_root()
    cursor = ""
    while rows := conn.execute(sa.select(tasks).where(tasks.c.id > cursor).order_by(tasks.c.id).limit(250)).mappings().all():
        for row in rows:
            kind = row["task_type"]
            brief = dict(row["task_brief"] or {})
            state = dict(row["task_state"] or {})
            scope = dict(brief.get("scope") or {})
            initial = dict(brief.get("initial_input") or {})
            budgets = dict(row["budgets"] or {})
            roots = list(scope.get("allowed_roots") or [])
            isolation = scope.pop("isolation_mode", None)
            worktree = state.pop("worktree_path", None)
            source = state.pop("source_repository", None)
            protected_root = initial.pop("selfdev_project_root", None)
            protected = kind in {"selfdev", "self_improvement", "lifecycle"}
            skill = initial.pop("skill_id", None)
            if skill:
                brief["skill_ids"] = list(dict.fromkeys([skill, *(brief.get("skill_ids") or [])]))
            requests = list(brief.get("workspace_requests") or [])
            if worktree or isolation == "git_worktree" or kind in {"coding", "code", "selfdev", "self_improvement", "lifecycle"}:
                source = str(source or protected_root or (roots[0] if roots and not protected else canonical))
                protected = protected or Path(source).expanduser().resolve() == canonical
                scope["allowed_roots"] = list(dict.fromkeys(source if value == worktree else value for value in (roots or [source])))
                requests.append({"resource": "git_repository", "root": source,
                                 "isolation": "git_worktree", "access": "read_write"})
                if worktree:
                    state["workspaces"] = {**(state.get("workspaces") or {}), "backend": {
                        "status": "ready", "path": worktree, "source_repository": source,
                        "isolation": "git_worktree", "protected_source": protected,
                    }}
            target_node = row["target_node_id"]
            remote = conn.execute(sa.select(actions.c.target_node_id, actions.c.arguments).where(
                actions.c.task_id == row["id"], actions.c.target_node_id.is_not(None),
                *([actions.c.target_node_id == target_node] if target_node else []),
            ).order_by(actions.c.sequence.desc()).limit(1)).mappings().first()
            if remote:
                target_node = target_node or remote["target_node_id"]
            if target_node:
                if kind == "desktop_project" or not requests:
                    remote_roots = roots
                else:
                    arguments = (remote["arguments"] or {}) if remote else {}
                    remote_roots = [root for root in roots if any(
                        key in PATH_ARGUMENTS and isinstance(value, str) and path_within(value, root)
                        for key, value in arguments.items()
                    )]
                requests.extend({"resource": "desktop_directory", "root": root,
                                 "isolation": "shared", "access": "read_write"} for root in remote_roots)
            # Older releases materialized these defaults in every row. Distinct configured
            # limits remain in effect. The old storage cannot distinguish an explicit value
            # equal to a materialized default.
            old_failure_default = 16 if kind in {"coding", "code", "desktop_project", "selfdev", "self_improvement", "lifecycle"} or isolation == "git_worktree" else 6
            if budgets.get("max_tool_failures") == old_failure_default:
                budgets.pop("max_tool_failures")
            for key in ("no_progress", "workspace_observations", "action_failure"):
                state.pop(key, None)
            brief.update(scope=scope, initial_input=initial, workspace_requests=requests)
            conn.execute(tasks.update().where(tasks.c.id == row["id"]).values(
                task_brief=brief, task_state=state, budgets=budgets, target_node_id=target_node,
            ))
            cursor = row["id"]
    indexes = sa.inspect(conn).get_indexes("agent_tasks")
    for index in indexes:
        if "task_type" in index["column_names"]:
            op.drop_index(index["name"], table_name="agent_tasks")
    op.drop_column("agent_tasks", "task_type")


def downgrade():
    op.add_column("agent_tasks", sa.Column("task_type", sa.String(64), nullable=False, server_default="general"))
    conn = op.get_bind()
    for row in conn.execute(sa.select(tasks)).mappings():
        brief = dict(row["task_brief"] or {})
        state = dict(row["task_state"] or {})
        scope = dict(brief.get("scope") or {})
        initial = dict(brief.get("initial_input") or {})
        requests = brief.pop("workspace_requests", [])
        workspace = (state.pop("workspaces", None) or {}).get("backend", {})
        kind = "long_term_goal" if isinstance(state.get("goal"), dict) else "general"
        if workspace.get("isolation") == "git_worktree":
            state["worktree_path"] = workspace["path"]
            state["source_repository"] = workspace["source_repository"]
            root = workspace["source_repository"]
            scope["allowed_roots"] = [workspace["path"], *(r for r in scope.get("allowed_roots", []) if r != root)]
        for item in requests:
            if item["resource"] == "desktop_directory" and kind == "general":
                kind = "desktop_project"
            if item.get("isolation") == "git_worktree":
                scope["isolation_mode"] = "git_worktree"
                if kind == "general":
                    kind = "selfdev" if workspace.get("protected_source") else "coding"
                if kind == "selfdev":
                    initial["selfdev_project_root"] = item["root"]
        skill_ids = brief.pop("skill_ids", [])
        if skill_ids:
            initial["skill_id"] = skill_ids[0]
        for key in ("handoff_context", "verification_contract"):
            brief.pop(key, None)
        brief.update(scope=scope, initial_input=initial)
        conn.execute(tasks.update().where(tasks.c.id == row["id"]).values(
            task_type=kind, task_brief=brief, task_state=state,
        ))
