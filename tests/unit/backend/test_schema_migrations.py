"""ORM 与 Alembic 最终数据库结构契约测试。"""
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import CheckConstraint, create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from aiive.config import settings
from aiive.db.models import Base, MemoryRecord


_PROJECT_ROOT = Path(__file__).resolve().parents[3]

# V39 知识库维护闭环迁移及其父修订（历史重复分块清理需从父修订造数）
_KNOWLEDGE_REVISION = "c7e3a1f5b9d2"
_KNOWLEDGE_PARENT_REVISION = "b4d7c1e9a2f5"
# 活跃文档 source_path 部分唯一索引迁移（并发导入同路径竞态的 schema 根治）
_ACTIVE_SOURCE_PATH_REVISION = "d1e2f3a4b5c6"


def _upgrade_empty_database(monkeypatch, tmp_path):
    """把独立空 SQLite 数据库升级到当前 Alembic head。"""
    database_url = f"sqlite:///{tmp_path / 'migration.db'}"
    monkeypatch.setattr(settings, "database_url", database_url)
    config = Config(str(_PROJECT_ROOT / "alembic.ini"))
    command.upgrade(config, "head")
    return create_engine(database_url)


def test_empty_database_upgrade_head_matches_core_schema(monkeypatch, tmp_path):
    engine = _upgrade_empty_database(monkeypatch, tmp_path)
    try:
        inspector = inspect(engine)
        columns = {column["name"]: column for column in inspector.get_columns("memory_records")}
        sensitivity = columns["sensitivity"]
        constraints = {
            constraint["name"]: constraint
            for constraint in inspector.get_check_constraints("memory_records")
        }
        orm_column = MemoryRecord.__table__.c.sensitivity
        orm_constraints = {
            constraint.name
            for constraint in MemoryRecord.__table__.constraints
            if isinstance(constraint, CheckConstraint)
        }

        assert sensitivity["nullable"] is orm_column.nullable is False
        assert str(sensitivity["default"]).strip("'\"") == "normal"
        assert "ck_memory_records_sensitivity" in constraints
        assert "ck_memory_records_sensitivity" in orm_constraints

        assert "forget_requests" not in inspect(engine).get_table_names()
        assert "forget_requests" not in Base.metadata.tables

        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert {"desktop_nodes", "thread_desktop_bindings"} <= tables
        node_columns = {column["name"] for column in inspector.get_columns("desktop_nodes")}
        assert {
            "id", "capabilities", "status", "last_seen_at", "lease_expires_at",
        } <= node_columns

        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert {
            "agent_tasks", "agent_runs", "agent_actions", "agent_task_events",
            "agent_task_checkpoints", "task_evidence", "task_artifacts",
            "task_resource_locks", "agent_task_watches", "desktop_action_receipts",
        } <= tables
        approval_columns = {column["name"]: column for column in inspector.get_columns("approval_requests")}
        assert {"task_id", "action_id", "checkpoint_id", "preconditions", "effects", "approval_hash", "expires_at"} <= set(approval_columns)
        assert approval_columns["turn_record_id"]["nullable"] is True
        action_columns = {column["name"] for column in inspector.get_columns("agent_actions")}
        assert {"idempotency_key", "arguments_hash", "preconditions", "effects", "evidence_refs"} <= action_columns
    finally:
        engine.dispose()


def test_knowledge_lifecycle_migration_dedups_and_roundtrips(monkeypatch, tmp_path):
    """V39 迁移：历史重复分块清理 + 生命周期结构 + 降级/再升级往返（SQLite）。"""
    database_url = f"sqlite:///{tmp_path / 'knowledge_migration.db'}"
    monkeypatch.setattr(settings, "database_url", database_url)
    config = Config(str(_PROJECT_ROOT / "alembic.ini"))

    command.upgrade(config, _KNOWLEDGE_PARENT_REVISION)
    engine = create_engine(database_url)
    document_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc)
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO documents (id, source_path, content_hash, object_bucket,"
                " object_key, content_size, mime_type, title, doc_type, status, created_at)"
                " VALUES (:i, :p, :h, NULL, NULL, 10, 'text/plain', 't', 'text',"
                " 'indexed', :c)"
            ), {"i": document_id, "p": "/tmp/kb.md",
                "h": "h" + document_id.replace("-", ""), "c": now})
            # 同一 (document_id, chunk_index) 的历史重复行：字典序最小者应被保留
            for chunk_id in (f"aaa-{document_id}"[:36], f"zzz-{document_id}"[:36]):
                conn.execute(text(
                    "INSERT INTO chunks (id, document_id, content, line_start, line_end,"
                    " chunk_index, token_estimate, created_at)"
                    " VALUES (:i, :d, :c, 0, 1, 0, 1, :t)"
                ), {"i": chunk_id, "d": document_id, "c": chunk_id, "t": now})

        command.upgrade(config, _KNOWLEDGE_REVISION)
        with engine.connect() as conn:
            inspector = inspect(conn)
            chunk_ids = conn.execute(
                text("SELECT id FROM chunks ORDER BY id")
            ).scalars().all()
            assert chunk_ids == [f"aaa-{document_id}"[:36]], (
                f"历史重复分块应只保留最早一条，实际 {chunk_ids}"
            )
            columns = {column["name"] for column in inspector.get_columns("documents")}
            assert {"superseded_by", "deleted_at", "updated_at"} <= columns
            updated_at = next(
                column for column in inspector.get_columns("documents")
                if column["name"] == "updated_at"
            )
            assert updated_at["nullable"] is False
            indexes = {index["name"] for index in inspector.get_indexes("documents")}
            assert "ix_documents_source_path" in indexes
            unique_constraints = {
                item["name"] for item in inspector.get_unique_constraints("chunks")
            }
            assert "uq_chunks_document_chunk_index" in unique_constraints
            check_constraints = {
                item["name"]: item["sqltext"]
                for item in inspector.get_check_constraints("documents")
            }
            assert "superseded" in check_constraints.get("ck_documents_status", "")
            assert conn.execute(text(
                "SELECT COUNT(*) FROM documents WHERE updated_at IS NULL"
            )).scalar() == 0

        command.downgrade(config, "-1")
        with engine.connect() as conn:
            inspector = inspect(conn)
            columns = {column["name"] for column in inspector.get_columns("documents")}
            assert "superseded_by" not in columns
            assert "uq_chunks_document_chunk_index" not in {
                item["name"] for item in inspector.get_unique_constraints("chunks")
            }
            statuses = conn.execute(
                text("SELECT DISTINCT status FROM documents")
            ).scalars().all()
            assert set(statuses) <= {"indexed", "index_failed", "source_unavailable"}

        command.upgrade(config, _KNOWLEDGE_REVISION)
        with engine.connect() as conn:
            assert "uq_chunks_document_chunk_index" in {
                item["name"] for item in inspect(conn).get_unique_constraints("chunks")
            }
    finally:
        engine.dispose()


def test_active_source_path_unique_migration_dedups_and_roundtrips(monkeypatch, tmp_path):
    """部分唯一索引迁移：历史重复活跃文档去重 + 索引生效 + 降级移除（SQLite）。"""
    database_url = f"sqlite:///{tmp_path / 'active_source_path.db'}"
    monkeypatch.setattr(settings, "database_url", database_url)
    config = Config(str(_PROJECT_ROOT / "alembic.ini"))

    command.upgrade(config, _KNOWLEDGE_REVISION)  # 新迁移的父修订
    engine = create_engine(database_url)
    now = datetime.now(timezone.utc)
    old_id, new_id = str(uuid.uuid4()), str(uuid.uuid4())
    try:
        with engine.begin() as conn:
            # V39 之前"同路径改内容不替换"的历史形态：同一 source_path 两条活跃文档
            for doc_id, created, title in (
                (old_id, now - timedelta(days=2), "旧版"),
                (new_id, now, "新版"),
            ):
                conn.execute(text(
                    "INSERT INTO documents (id, source_path, content_hash, object_bucket,"
                    " object_key, content_size, mime_type, title, doc_type, status,"
                    " created_at, updated_at) VALUES (:i, :p, :h, NULL, NULL, 10,"
                    " 'text/plain', :t, 'text', 'indexed', :c, :c)"
                ), {"i": doc_id, "p": "/tmp/dup-active.md",
                    "h": "h" + doc_id.replace("-", ""), "t": title, "c": created})
                conn.execute(text(
                    "INSERT INTO chunks (id, document_id, content, line_start, line_end,"
                    " chunk_index, token_estimate, created_at)"
                    " VALUES (:i, :d, :c, 0, 1, 0, 1, :t)"
                ), {"i": doc_id + "-chunk", "d": doc_id, "c": "内容", "t": created})

        command.upgrade(config, _ACTIVE_SOURCE_PATH_REVISION)
        with engine.begin() as conn:
            statuses = dict(
                conn.execute(text("SELECT id, status FROM documents")).all()
            )
            assert statuses[old_id] == "superseded", statuses
            assert statuses[new_id] == "indexed", statuses
            # 旧版分块被清（失效文档分块必须为空），新版分块保留
            chunk_owners = conn.execute(
                text("SELECT document_id FROM chunks")
            ).scalars().all()
            assert chunk_owners == [new_id], chunk_owners
            index_sql = conn.execute(text(
                "SELECT sql FROM sqlite_master WHERE type = 'index'"
                " AND name = 'ix_documents_active_source_path'"
            )).scalar()
            assert index_sql and "UNIQUE" in index_sql.upper(), index_sql
            assert "WHERE" in index_sql.upper(), index_sql
            predicate = index_sql.upper().split("WHERE")[-1]
            for active_status in ("INDEXED", "INDEX_FAILED", "SOURCE_UNAVAILABLE"):
                assert active_status in predicate, (active_status, index_sql)
            assert "SUPERSEDED" not in predicate, index_sql
            # 唯一性已生效：再插一条同路径活跃文档必须失败
            with pytest.raises(IntegrityError):
                conn.execute(text(
                    "INSERT INTO documents (id, source_path, content_hash, object_bucket,"
                    " object_key, content_size, mime_type, title, doc_type, status,"
                    " created_at, updated_at) VALUES (:i, :p, :h, NULL, NULL, 10,"
                    " 'text/plain', '冲突', 'text', 'indexed', :c, :c)"
                ), {"i": str(uuid.uuid4()), "p": "/tmp/dup-active.md",
                    "h": "h" + uuid.uuid4().hex, "c": now})

        command.downgrade(config, "-1")
        with engine.connect() as conn:
            index_sql = conn.execute(text(
                "SELECT sql FROM sqlite_master WHERE type = 'index'"
                " AND name = 'ix_documents_active_source_path'"
            )).scalar()
            assert index_sql is None
    finally:
        engine.dispose()


def test_experience_schema_round_trip(monkeypatch, tmp_path):
    database_url = f"sqlite:///{tmp_path / 'experience-migration.db'}"
    monkeypatch.setattr(settings, "database_url", database_url)
    config = Config(str(_PROJECT_ROOT / "alembic.ini"))
    command.upgrade(config, "head")
    engine = create_engine(database_url)
    try:
        table_names = {"experience_episodes", "experience_signals", "experience_insights"}
        assert table_names <= set(inspect(engine).get_table_names())
        assert inspect(engine).get_unique_constraints("experience_episodes")[0]["column_names"] == ["kind", "source_id"]
        assert inspect(engine).get_unique_constraints("experience_insights")[0]["column_names"] == ["insight_id", "version"]
        command.downgrade(config, "b6f801d924ac")
        assert not table_names.intersection(inspect(engine).get_table_names())
        command.upgrade(config, "head")
        assert table_names <= set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_failed_reminder_backfill_is_scoped_and_preserves_payload(monkeypatch, tmp_path):
    from sqlalchemy.orm import Session
    from aiive.db.models import Event, Task, Thread

    url = f"sqlite:///{tmp_path / 'reminder_migration.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    config = Config(str(_PROJECT_ROOT / "alembic.ini"))
    command.upgrade(config, "6d9e20b18c4a")
    engine = create_engine(url)
    try:
        with Session(engine) as db:
            db.add_all([Thread(id="a"), Thread(id="b")])
            db.add(Task(id="old", task_type="reminder", status="failed", thread_id="a", title="old"))
            db.flush()
            samples = [
                ("current", "a", "reminder_created", {"task_id": "old", "content": "hi"}),
                ("legacy", "a", "reminder_created", {}),
                ("dismissed", "a", "reminder_created", {"dismissed": True}),
                ("confirmed", "a", "reminder_created", {"status": "confirmed"}),
                ("other-thread", "b", "reminder_created", {}),
                ("other-kind", "a", "notification_created", {}),
                ("other-task", "a", "reminder_created", {"task_id": "unrelated"}),
            ]
            for key, thread, kind, extra in samples:
                db.add(Event(id=key, thread_id=thread, trace_id="old", event_type=kind,
                             payload={"status": "pending", **extra}))
            db.commit()
        command.upgrade(config, "c94b1d6ea753")
        with Session(engine) as db:
            for key, _, _, extra in samples:
                expected = {"status": "pending", **extra}
                if key in ("legacy", "current"):
                    expected["status"] = "failed"
                assert db.get(Event, key).payload == expected
    finally:
        engine.dispose()



def test_worker_migration_preserves_active_resources_and_historical_event(monkeypatch, tmp_path):
    from sqlalchemy import MetaData, Table, select

    database_url = f"sqlite:///{tmp_path / 'live-worker.db'}"
    monkeypatch.setattr(settings, "database_url", database_url)
    config = Config(str(_PROJECT_ROOT / "alembic.ini"))
    command.upgrade(config, "c94b1d6ea753")
    engine = create_engine(database_url)
    source = str(tmp_path / "source")
    workspace = str(tmp_path / "data" / "task-worktrees" / "repair")
    plan = {"status": "active", "current_step_id": "first", "steps": [{"id": "first"}]}
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        metadata = MetaData()
        threads = Table("threads", metadata, autoload_with=conn)
        tasks = Table("agent_tasks", metadata, autoload_with=conn)
        events = Table("agent_task_events", metadata, autoload_with=conn)
        conn.execute(threads.insert().values(id="thread", title="Worker migration", created_at=now, updated_at=now))
        for identity, kind, status, target, brief, state in (
            ("repair", "selfdev", "running", None, {"goal": "repair",
             "acceptance_criteria": ["Repair is usable", "Read the result"],
             "verification_contract": {"criteria": [{"id": "read", "description": "Read the result",
                 "verification": "tool_result", "capability_id": "read_file"}]},
             "scope": {
                "allowed_roots": [workspace], "isolation_mode": "git_worktree", "allow_network": True,
            }, "initial_input": {"skill_id": "mcp_management", "selfdev_project_root": source}},
             {"worktree_path": workspace, "source_repository": source, "no_progress": ["historic"]}),
            ("desktop", "desktop_project", "blocked_node", "node", {"goal": "desktop",
             "scope": {"allowed_roots": [r"C:\Projects\Demo"], "allow_secrets": False}}, {}),
            ("goal", "long_term_goal", "queued", None, {"goal": "goal"}, {"goal": plan}),
        ):
            conn.execute(tasks.insert().values(
                id=identity, thread_id="thread", task_type=kind, title=identity, goal=identity, status=status,
                target_node_id=target, executor_type="agent", priority=50, version=1,
                task_brief=brief, task_state=state, budgets={"max_actions": 48, "max_tool_failures": 16 if target else 9},
                usage={}, created_at=now, updated_at=now,
            ))
        conn.execute(events.insert().values(id="historic", task_id="repair", sequence=1, event_type="task_created",
                                           visibility="task", payload={"task_type": "selfdev"}, created_at=now))
    command.upgrade(config, "head")
    with engine.connect() as conn:
        metadata = MetaData()
        tasks = Table("agent_tasks", metadata, autoload_with=conn)
        events = Table("agent_task_events", metadata, autoload_with=conn)
        rows = {row["id"]: row for row in conn.execute(select(tasks)).mappings()}
        assert "task_type" not in tasks.c and "task_type" not in Base.metadata.tables["agent_tasks"].c
        assert rows["repair"]["status"] == "running"
        recovery = rows["repair"]["task_state"]["workspaces"]["backend"]
        assert recovery["path"] == workspace and recovery["source_repository"] == source
        assert recovery["protected_source"] and recovery["workspace_id"] == "backend"
        assert rows["repair"]["task_brief"]["workspace_requests"][0]["workspace_id"] == "backend"
        assert [(item["id"], item["acceptance_index"], item["verification"])
                for item in rows["repair"]["task_brief"]["verification_contract"]["criteria"]] == [
            ("read", 2, "tool_result"), ("acceptance-1", 1, "agent_judgment"),
        ]
        assert "workspace_id" in Base.metadata.tables["agent_actions"].c
        assert rows["repair"]["task_brief"]["scope"] == {"allowed_roots": [source], "allow_network": True}
        assert rows["repair"]["task_brief"]["skill_ids"] == ["mcp_management"]
        assert "budgets" not in rows["repair"] and "budgets" not in rows["desktop"]
        assert rows["desktop"]["target_node_id"] == "node" and rows["desktop"]["status"] == "blocked_node"
        desktop_request = rows["desktop"]["task_brief"]["workspace_requests"][0]
        assert desktop_request["resource"] == "desktop_directory" and desktop_request["workspace_id"] != "backend"
        assert "goal" not in rows["goal"]["task_state"]
        assert rows["goal"]["task_state"]["imported_goal"]["steps"] == plan["steps"]
        assert "budgets" not in rows["goal"]
        assert conn.execute(select(events.c.payload)).scalar_one() == {"task_type": "selfdev"}
    engine.dispose()


def test_legacy_goal_migration_preserves_explicit_holds(monkeypatch, tmp_path):
    from sqlalchemy import MetaData, Table
    from sqlalchemy.orm import Session
    from aiive.db.models import AgentTask, AgentTaskWatch
    from aiive.task_runtime.repository import TaskRepository

    url = f"sqlite:///{tmp_path / 'goal-migration.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    config = Config(str(_PROJECT_ROOT / "alembic.ini"))
    command.upgrade(config, "21c785dab4e9")
    engine = create_engine(url)
    now = datetime.now(timezone.utc)
    state = {
        "goal": {"status": "paused", "revision": 1, "steps": [
            {"id": "done", "title": "Done", "status": "done", "evidence_refs": ["historic"]},
            {"id": "waiting", "title": "Publish", "status": "waiting_user", "kind": "approval_required"},
            {"id": "running", "title": "Draft", "status": "running"},
        ]},
        "progress_draft": "Preserved",
    }
    try:
        with engine.begin() as conn:
            metadata = MetaData()
            threads = Table("threads", metadata, autoload_with=conn)
            tasks = Table("agent_tasks", metadata, autoload_with=conn)
            watches = Table("agent_task_watches", metadata, autoload_with=conn)
            conn.execute(threads.insert().values(id="thread", title="legacy", created_at=now, updated_at=now))
            conn.execute(tasks.insert().values(
                id="legacy", thread_id="thread", goal="Continue recurring work", title="legacy",
                status="blocked_user", executor_type="agent", priority=50, version=1,
                task_brief={}, budgets={"max_runs": 4}, usage={"runs": 29}, task_state=state,
                created_at=now, updated_at=now,
            ))
            conn.execute(tasks.insert().values(
                id="budget-paused", thread_id="thread", goal="Continue after upgrade", title="budget-paused",
                status="blocked_user", executor_type="agent", priority=50, version=1, task_brief={},
                budgets={"max_runs": 1}, usage={"runs": 1}, task_state={"budget_pause": {"reason": "run_limit"}},
                wake_at=now, created_at=now, updated_at=now,
            ))
            conn.execute(watches.insert().values(
                id="watch", task_id="legacy", watch_type="time", status="active",
                config={"goal_step_id": "waiting"}, cursor={}, created_at=now, updated_at=now,
            ))

        command.upgrade(config, "head")
        with Session(engine) as db:
            task = db.get(AgentTask, "legacy")
            assert task.task_state["imported_goal"]["steps"][0]["evidence_refs"] == ["historic"]
            assert task.task_state["imported_goal"]["steps"][2]["status"] == "running"
            assert task.task_state["interrupted_goal_steps"] == ["running"]
            assert all(isinstance(note, str) for note in task.task_state["plan"])
            assert task.task_state["progress_draft"] == "Preserved"
            assert "quota_window" not in task.task_state and task.usage["runs"] == 29
            budget_paused = db.get(AgentTask, "budget-paused")
            assert budget_paused.status == "queued" and budget_paused.version == 2 and budget_paused.wake_at is None
            assert "budget_pause" not in budget_paused.task_state and budget_paused.usage["runs"] == 1
            assert db.query(AgentTaskWatch).one().status == "paused"
            repo = TaskRepository(db)
            with pytest.raises(ValueError, match="migration_confirmations_required"):
                repo.resume(task.id, task.version, [])
            assert repo.resume(task.id, task.version, ["goal:paused", "approval:waiting"]).status == "queued"
    finally:
        engine.dispose()

@pytest.mark.parametrize("read_only", [True, False])
def test_tool_trace_migration_requeues_historical_turn_receipts(monkeypatch, tmp_path, read_only):
    from datetime import UTC, datetime
    from sqlalchemy.orm import Session
    from aiive.db.models import Event, ExperienceEpisode, OutboxJob, Thread, TurnRecord
    from aiive.experience.capture import build_episode
    from aiive.experience.families import stable_id

    url = f"sqlite:///{tmp_path / 'tool-trace-migration.db'}"
    monkeypatch.setattr(settings, "database_url", url)
    config = Config(str(_PROJECT_ROOT / "alembic.ini"))
    command.upgrade(config, "c21ad63984b1")
    engine = create_engine(url)
    now = datetime.now(UTC)
    key = stable_id("turn", "history-turn")
    try:
        with Session(engine) as db:
            db.add(Thread(id="history-thread"))
            db.flush()
            db.add(TurnRecord(id="history-turn", turn_id="logical-turn", thread_id="history-thread",
                              turn_sequence=1, status="completed", request_event_id="request",
                              response_payload={"event_id": "answer"}, created_at=now, updated_at=now))
            db.flush()
            events = [("request", "user_message", {"content": "Check a catalog"})]
            for batch, status in enumerate(("failed", "completed")):
                args = {"name": "catalog", "tool_call_id": f"call-{batch}", "batch_index": batch}
                events.extend([
                    (f"call-{batch}", "tool_call", {**args, "params": {"query": "catalog"}, "read_only": read_only}),
                    (f"result-{batch}", "tool_result", {**args, "status": status,
                      "result": {"ok": False, "error": "Catalog temporarily unavailable", "error_type": "catalog_busy"}
                      if status == "failed" else {"result_count": 2}}),
                ])
            events.append(("answer", "llm_response", {"content": "Catalog checked"}))
            for position, (identity, kind, payload) in enumerate(events):
                db.add(Event(id=identity, thread_id="history-thread", trace_id="trace", turn_id="logical-turn",
                             turn_event_index=position, event_type=kind, payload=payload, created_at=now))
            db.add(ExperienceEpisode(id=key, kind="turn", source_id="history-turn", thread_id="history-thread",
                                     task_type="chat", family="general", outcome="unknown", completed_at=now,
                                     refs={"event_ids": [e[0] for e in events], "request_event_id": "request",
                                           "assistant_event_id": "answer"}, trajectory={"attempts": []}))
            db.commit()
        command.upgrade(config, "head")
        with Session(engine) as db:
            job = db.query(OutboxJob).filter_by(operation_id="experience_reindex_tool_trace:" + key).one()
            assert job.status == "pending"
            row = build_episode(db, job.payload)
            assert row.id == key and row.outcome == "unknown"
            failure, recovery = row.trajectory["attempts"]
            assert failure["error"] == "Catalog temporarily unavailable"
            if read_only:
                assert recovery["recovery_method"] == "retry" and recovery["recovered_from"] == "result-0"
            else:
                assert "recovered_from" not in recovery
    finally:
        engine.dispose()
