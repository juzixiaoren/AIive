"""Direct delivery of long reports, selected citations and frozen file artifacts."""


from sqlalchemy import insert

from aiive.db.models import TaskEvidence, Event
from aiive.db.forget_models import ContentProvenanceRef
from tests.unit.backend.test_agent_runtime_review import _task


def test_long_delivery_keeps_only_selected_citations(db_session):
    db = db_session
    task = _task(db)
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
    from aiive.task_runtime.runtime import PersistentTaskRuntime
    from tests.support import ScriptedWorkerAgent, worker_call

    body = "原文" * 20000
    chosen = ["ev-0000", "ev-0320", "ev-0639"]
    agent = ScriptedWorkerAgent(worker_call("finish", {"summary": body, "evidence_refs": chosen}))
    result = PersistentTaskRuntime(db, agent_executor=agent).run(task.id)
    assert result["report"]["summary"] == body
    assert result["report"]["evidence_refs"] == chosen
    assert task.usage["model_calls"] == 1


def test_worker_saves_and_delivers_immutable_file(db, tmp_path, monkeypatch):
    from aiive.db.models import TaskArtifact
    from aiive.task_runtime.evidence import ArtifactStore
    from aiive.task_runtime.runtime import PersistentTaskRuntime
    from tests.support import ScriptedWorkerAgent, isolate_object_store, worker_call

    isolate_object_store(monkeypatch, tmp_path / "objects")
    path = tmp_path / "report.md"
    content = "# Findings\n" + "结论" * 25000
    path.write_bytes(content.encode())
    task = _task(db)

    class DeliveryAgent(ScriptedWorkerAgent):
        def decide(self, current, *args, **kwargs):
            if self.steps[0]["name"] == "task_finish":
                item = db.query(TaskArtifact).filter_by(task_id=task.id).one()
                self.steps[0]["args"]["artifact_refs"] = [item.id]
                self.steps[0]["args"]["verification_claims"] = [{"criterion_id": "file", "refs": [item.id]}]
            return super().decide(current, *args, **kwargs)

    task.task_brief = {**task.task_brief, "verification_contract": {"criteria": [
        {"id": "file", "description": "Deliver a file", "verification": "artifact", "capability_id": "save_task_artifact"}
    ]}}
    agent = DeliveryAgent(worker_call("save_task_artifact", {"path": str(path)}),
                          worker_call("finish", {"summary": "See report.md"}))
    result = PersistentTaskRuntime(db, agent_executor=agent).run(task.id)
    assert result["status"] == "succeeded"
    path.unlink()
    artifact = db.get(TaskArtifact, result["report"]["artifact_refs"][0])
    assert artifact.name == "report.md" and artifact.mime_type == "text/markdown"
    assert ArtifactStore.read(db, artifact, 0, 200000) == (content.encode(), False)
    from aiive.task_runtime.verification import verify_finish

    artifact.object_key = "missing-file"
    assert verify_finish(db, task, [], succeeded=False, artifact_refs=[artifact.id]) == [
        f"unavailable_artifact_ref:{artifact.id}"
    ]
