from datetime import UTC, datetime

from aiive.api.routes_memories import list_memories
from aiive.db.models import MemoryRecord
from tests.support import attach_memory_event_source


def test_visible_memory_pages_break_timestamp_ties_and_keep_legacy_response(db_session):
    stamp = datetime.now(UTC)
    sources = {}
    for key in ("a", "b", "c", "d"):
        record = MemoryRecord(
            source_event_id="source-" + key,
            id=key, content="cursor-example", memory_type="fact", updated_at=stamp,
            lifecycle_state="forgotten" if key == "b" else "active",
        )
        db_session.add(record)
        sources[key] = attach_memory_event_source(db_session, record).trace_id
    db_session.flush()
    assert isinstance(list_memories(db_session), list)
    first = list_memories(db_session, q="cursor-example", page_size=2)
    assert isinstance(first, dict) and first["has_more"]
    assert [item["id"] for item in first["items"]] == ["a", "c"]
    assert first["items"][0]["source_trace_id"] == sources["a"]
    last = list_memories(db_session, q="cursor-example", page_size=2, before_time=stamp, after_id="c")
    assert isinstance(last, dict) and not last["has_more"]
    assert [item["id"] for item in last["items"]] == ["d"]
