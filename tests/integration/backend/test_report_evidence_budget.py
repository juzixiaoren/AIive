"""Measure database transfer, Python peak allocation, and cited evidence at the report boundary."""

import gc
import json
import time
import tracemalloc
from unittest.mock import Mock

from langchain_core.messages import AIMessage
from sqlalchemy import event, insert

from aiive.db.models import TaskEvidence, Event
from aiive.db.forget_models import ContentProvenanceRef
from aiive.runtime.token_models import TokenCount
from aiive.task_runtime.agent_executor import TaskAgentExecutor
from tests.unit.backend.test_agent_runtime_review import _task


def test_long_report_keeps_legacy_progress_draft_citations_without_loading_all_payloads(
    db_session, monkeypatch
):
    from aiive.config import settings

    db = db_session
    task = _task(db)
    # 历史兼容：progress_draft 是旧提案协议字段，新 Worker 不再生产，报告生成仍可读取。
    task.task_state = {
        **task.task_state,
        "progress_draft": "验收引用 ev-0000 和 ev-0320。",
    }
    source = db.query(Event.id).filter_by(thread_id=task.thread_id).scalar()
    refs = []
    records = []
    for i in range(640):
        identity = f"ev-{i:04}"
        long = i % 4 == 0
        records.append(
            dict(
                id=identity,
                task_id=task.id,
                summary=f"fact-{i:04} " + "文" * (26000 if long else 1100),
                content_hash=identity,
                inline_payload=None if long else {"text": "x" * 3600},
            )
        )
        refs.append(
            dict(
                owner_type="task_evidence",
                owner_id=identity,
                source_type="event",
                source_id=source,
            )
        )
    db.execute(insert(TaskEvidence), records)
    db.execute(insert(ContentProvenanceRef), refs)
    db.commit()
    del records, refs
    db.expire_all()
    model = Mock()
    model.invoke.return_value = AIMessage(content="done")
    executor = TaskAgentExecutor(db, chat_model=model)
    monkeypatch.setattr(settings, "aiive_llm_context_window", 32000)
    monkeypatch.setattr(settings, "aiive_llm_max_output_tokens", 4000)
    monkeypatch.setattr(
        executor.counter,
        "count_messages",
        lambda _model, messages, _tools=None: TokenCount(len(messages[0]["content"]), 0),
    )
    conn = db.connection()
    queries = rows = volume = 0

    class Meter:
        def __init__(self, cursor):
            self.cursor = cursor

        def __getattr__(self, name):
            return getattr(self.cursor, name)

        def count(self, batch):
            nonlocal rows, volume
            for row in batch:
                rows += 1
                volume += sum(
                    len(col.encode())
                    if isinstance(col, str)
                    else len(col)
                    if isinstance(col, bytes)
                    else 0
                    for col in row
                )
            return batch

        def fetchone(self):
            row = self.cursor.fetchone()
            if row is not None:
                self.count([row])
            return row

        def fetchall(self):
            return self.count(self.cursor.fetchall())

        def fetchmany(self, *args):
            return self.count(self.cursor.fetchmany(*args))

    def capture(_conn, cursor, sql, _args, context, _many):
        nonlocal queries
        if "FROM task_evidence" in sql:
            queries += 1
            context.cursor = Meter(cursor)

    event.listen(conn, "after_cursor_execute", capture)
    gc.collect()
    tracemalloc.start()
    started = time.perf_counter()
    try:
        report, _, incomplete = executor.generate_report(
            task, {"status": "succeeded"}, renew=lambda: True
        )
        assert report == "done" and not incomplete
        seconds = time.perf_counter() - started
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
        event.remove(conn, "after_cursor_execute", capture)
    content = model.invoke.call_args.args[0][0].content
    snapshot = json.loads(content[content.index("{") :])
    retained = {x["id"] for x in snapshot["evidence"]}
    anchors = {"ev-0000", "ev-0320", "ev-0639"}
    print(
        "REPORT_SAMPLE",
        dict(
            peak=peak,
            seconds=round(seconds, 3),
            evidence_queries=queries,
            evidence_rows=rows,
            returned_text_bytes=volume,
            kept=len(retained),
            anchors_kept=len(anchors & retained),
        ),
    )
    assert anchors <= retained
    assert volume < 2 * 1024 * 1024
    assert len(content) <= 28000


def test_report_windows_expand_in_order_and_skip_unproven_citations(db_session):
    from aiive.task_runtime.read_repository import TaskReadRepository

    task = _task(db_session)
    source = db_session.query(Event.id).filter_by(thread_id=task.thread_id).scalar()
    ids = [f"proof-{i:03}" for i in range(140)]
    db_session.execute(
        insert(TaskEvidence),
        [
            {
                "id": identity,
                "task_id": task.id,
                "content_hash": identity,
                "summary": identity,
            }
            for identity in ids
        ],
    )
    hidden = ids[1]
    db_session.execute(
        insert(ContentProvenanceRef),
        [
            {
                "owner_type": "task_evidence",
                "owner_id": identity,
                "source_type": "event",
                "source_id": source,
            }
            for identity in ids
            if identity != hidden
        ],
    )
    reader = TaskReadRepository(db_session)
    recent = [
        {"id": ids[-1], "summary": "previously assembled page"},
        {"id": hidden, "summary": "stale page"},
    ]
    windows = reader.report_evidence_windows(task.id, recent, f"{ids[0]} {hidden}")
    first = next(windows)
    assert first[0]["id"] == ids[0]
    assert len(first) < len(ids)
    for page in [first, *windows]:
        visible = [item["id"] for item in page]
        assert visible == sorted(set(visible)) and hidden not in visible
        assert page[-1] == recent[0]
    assert visible == [identity for identity in ids if identity != hidden]
