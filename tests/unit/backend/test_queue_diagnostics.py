from datetime import UTC, datetime, timedelta

from aiive.api.routes_inspector import inspector_queues
from aiive.db.models import OutboxJob


def test_queue_summary_excludes_backoff_and_live_leases(db_session):
    now = datetime.now(UTC)
    past, future = now - timedelta(hours=1), now + timedelta(hours=1)
    for key, values in [
        ("due", {"available_at": past}),
        ("retry", {"available_at": future}),
        ("leased", {"status": "running", "lease_expires_at": future}),
        ("expired", {"status": "running", "lease_expires_at": past, "created_at": past}),
        ("dead", {"status": "deadletter", "terminal_at": past}),
        ("done", {"status": "completed", "terminal_at": past}),
    ]:
        db_session.add(OutboxJob(operation_id=key, job_type="tool_operation", **values))
    db_session.add(OutboxJob(operation_id="other", job_type="agent_task_run"))
    db_session.flush()
    stats = inspector_queues(db_session)
    assert stats["main"]["ready"] == 1
    assert stats["tools"]["ready"] == 2
    assert stats["tools"]["dead"] == 1
    assert stats["tools"]["oldest"].replace(tzinfo=UTC) == past
    assert stats["tools"]["latest"].replace(tzinfo=UTC) == past
