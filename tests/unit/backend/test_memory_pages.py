from datetime import UTC, datetime

from aiive.api.routes_memories import list_memories
from aiive.db.models import MemoryRecord


def test_visible_memory_pages_break_timestamp_ties_and_keep_legacy_response(db_session):
    stamp = datetime.now(UTC)
    for key in ("a", "b", "c", "d"):
        db_session.add(MemoryRecord(
            id=key, content="cursor-example", memory_type="fact", updated_at=stamp,
            lifecycle_state="forgotten" if key == "b" else "active",
        ))
    db_session.flush()
    assert isinstance(list_memories(db_session), list)
    first = list_memories(db_session, q="cursor-example", page_size=2)
    assert isinstance(first, dict) and first["has_more"]
    assert [item["id"] for item in first["items"]] == ["a", "c"]
    last = list_memories(db_session, q="cursor-example", page_size=2, before_time=stamp, after_id="c")
    assert isinstance(last, dict) and not last["has_more"]
    assert [item["id"] for item in last["items"]] == ["d"]
