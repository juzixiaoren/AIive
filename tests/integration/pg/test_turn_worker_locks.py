"""PostgreSQL regression for a Worker starting while its originating turn completes."""

import pytest
from aiive.db.models import AgentTask, Thread, TurnRecord
from aiive.runtime.turn_execution import _lock_finalize_rows
from sqlalchemy import text
from sqlalchemy.exc import OperationalError


def test_finalize_allows_worker_references_but_serializes_updates(pg_session, pg_sessionmaker):
    thread = Thread()
    pg_session.add(thread)
    pg_session.flush()
    turn = TurnRecord(thread_id=thread.id, turn_id="source", status="running", execution_id="owner")
    pg_session.add(turn)
    pg_session.commit()

    assert _lock_finalize_rows(pg_session, turn, "stale") is None
    pg_session.rollback()
    assert _lock_finalize_rows(pg_session, turn, "owner") is not None
    with pg_sessionmaker() as other:
        other.execute(text("SET LOCAL lock_timeout = '1s'"))
        other.add(AgentTask(thread_id=thread.id, source_turn_record_id=turn.id, title="qa", goal="qa"))
        other.commit()
        for model, identity in ((Thread, thread.id), (TurnRecord, turn.id)):
            with pytest.raises(OperationalError) as exc:
                other.query(model).filter(model.id == identity).with_for_update(nowait=True).one()
            assert exc.value.orig.sqlstate == "55P03"
            other.rollback()
    pg_session.commit()
    with pg_sessionmaker() as other:
        assert other.query(TurnRecord).with_for_update(nowait=True).one().id == turn.id
