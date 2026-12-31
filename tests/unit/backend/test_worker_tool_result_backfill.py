"""后台任务工具结果回填：完整证据只保存一次，超大结果按证据 ID 续读（离线）。"""
from __future__ import annotations

from tests.tool_helpers import invoke_test_tool, tool_method

import json

import pytest

from aiive.config import settings
from aiive.db.models import Thread
from aiive.runtime.tool_output_guard import guard_tool_output
from aiive.task_runtime.evidence import EvidenceStore, model_observation
from aiive.task_runtime.repository import TaskRepository
from aiive.tools.builtin_files import ReadTextFileTool as handle_read_text_file


@pytest.fixture()
def output_dir(tmp_path, monkeypatch):
    target = tmp_path / "tool_outputs"
    target.mkdir()
    monkeypatch.setattr(settings, "tool_output_dir", str(target))
    return target


def _action(db_session, capability_id: str = "run_shell"):
    thread = Thread(title="backfill")
    db_session.add(thread)
    db_session.flush()
    repo = TaskRepository(db_session)
    task = repo.create_task(
        thread_id=thread.id, goal="回填工具结果", task_brief={"goal": "回填工具结果"}, enqueue=False,
    )
    _, run = repo.start_run(task.id, trigger="dispatch")
    action = repo.create_action(
        task=task, run=run, capability_id=capability_id, arguments={},
        descriptor_hash="descriptor", risk_level="low", requires_approval=False,
    )
    return task, run, action


def _shell_result(lines: int) -> dict:
    return {
        "ok": True,
        "exit_code": 0,
        "stdout": "\n".join(f"line-{index:05d}" for index in range(lines)),
        "stderr": "",
        "timed_out": False,
    }


def test_desktop_delivery_returns_persisted_artifact_id_to_worker(db_session, tmp_path, monkeypatch):
    from aiive.db.models import TaskArtifact
    from aiive.task_runtime.runtime import PersistentTaskRuntime
    from aiive.task_runtime.conversation import ConversationStore
    from aiive.db.models import AgentTaskEvent

    monkeypatch.setenv("AIIVE_DATA_DIR", str(tmp_path))
    task, run, action = _action(db_session, "desktop_fs_deliver")
    action.tool_call_id = "deliver"
    action.status = "succeeded"
    EvidenceStore().capture_result(db_session, task_id=task.id, run_id=run.id, action=action,
        result={"ok": True, "result": {"artifacts": [{"name": "note.txt", "content": "hello"}]}})
    db_session.refresh(action)
    PersistentTaskRuntime(db_session)._record_tool_result(task, action)
    event = db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="tool_message").one()
    payload = json.loads(ConversationStore.decode(event).content)
    artifact = db_session.query(TaskArtifact).filter_by(action_id=action.id).one()
    assert payload["artifacts"] == [{"artifact_id": artifact.id, "name": "note.txt", "size": 5}]


def test_oversized_legacy_shell_reuses_evidence_without_extra_log(db_session, output_dir) -> None:
    task, run, action = _action(db_session)
    original = _shell_result(3000)
    evidence = EvidenceStore().capture_result(
        db_session, task_id=task.id, run_id=run.id, action=action, result=original,
    )
    summary = json.loads(evidence.summary)
    assert summary["ok"] and summary["truncated"] and summary["exit_code"] == 0
    assert "read_task_evidence" in summary["instruction"]
    assert "log_path" not in summary and not list(output_dir.iterdir())
    raw, more = EvidenceStore.read(db_session, evidence, 0, evidence.content_size)
    assert not more and json.loads(raw) == original


# 2. 小结果：摘要保持原样，不产生日志文件
def test_small_result_summary_is_unchanged(db_session, output_dir) -> None:
    task, run, action = _action(db_session)
    payload = {"ok": True, "stdout": "hi\n", "stderr": "", "exit_code": 0}
    evidence = EvidenceStore().capture_result(
        db_session, task_id=task.id, run_id=run.id, action=action, result=payload,
    )
    assert evidence.summary == json.dumps(payload, ensure_ascii=False, default=str)
    assert list(output_dir.iterdir()) == []


# 3. 失败结果：错误字段与退出码在摘要里必须保留
def test_error_fields_survive_summary(db_session, output_dir) -> None:
    task, run, action = _action(db_session)
    payload = {
        "ok": False,
        "exit_code": 2,
        "error_type": "nonzero_exit",
        "error": "command failed",
        "stdout": "x" * 8000,
        "stderr": "boom\n" * 500,
    }
    evidence = EvidenceStore().capture_result(
        db_session, task_id=task.id, run_id=run.id, action=action, result=payload,
    )
    summary = json.loads(evidence.summary)
    assert summary["ok"] is False
    assert summary["exit_code"] == 2
    assert summary["error_type"] == "nonzero_exit"
    assert summary["error"] == "command failed"
    assert summary == payload
    assert not list(output_dir.iterdir())


# 4. 完整结果仍然进入对象存储：摘要变短不影响按范围读取
def test_full_payload_still_available_for_range_reads(db_session, output_dir) -> None:
    task, run, action = _action(db_session)
    payload = _shell_result(2000)
    evidence = EvidenceStore().capture_result(
        db_session, task_id=task.id, run_id=run.id, action=action, result=payload,
    )
    expected = len(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8"))
    assert evidence.content_size == expected
    assert evidence.inline_payload is None
    assert evidence.object_key
    chunk, truncated = EvidenceStore.read(db_session, evidence, 0, 128)
    assert chunk and truncated is True


def test_failure_beyond_budget_keeps_diagnostics_and_evidence(db_session, output_dir):
    task, run, action = _action(db_session)
    payload = {**_shell_result(3000), "ok": False, "exit_code": 2, "stderr": "compiler: invalid type"}
    evidence = EvidenceStore().capture_result(
        db_session, task_id=task.id, run_id=run.id, action=action, result=payload,
    )
    action.status = "failed"
    view = model_observation(action)
    assert view["evidence_id"] == evidence.id and view["truncated"]
    assert view["diagnostics"]["stderr"] == payload["stderr"] and view["exit_code"] == 2
    assert not list(output_dir.iterdir())


# 6. 分页读取结果不被后台预算收口：页内容原样保留
def test_paged_read_result_is_not_trimmed(db_session, output_dir) -> None:
    # 日志就在工具输出目录里，正好覆盖「后台任务分页读取自己的日志」这条链路。
    source = output_dir / "page.txt"
    source.write_text("\n".join(f"row-{index:05d}" for index in range(500)), encoding="utf-8")
    page = invoke_test_tool(handle_read_text_file, str(source), offset=0, limit=50, max_chars=1000)
    assert page["ok"] is True
    guarded = guard_tool_output("read_text_file", page)
    payload = json.loads(guarded.content)
    assert payload["content"] == page["content"]
    assert "inline_trimmed" not in payload


def test_generic_evidence_only_offloads_beyond_observation_and_reuses_storage(db_session, output_dir):
    from aiive.tools.page_limits import OBSERVATION_CHARS

    task, run, action = _action(db_session, "http_request")
    for size in (5000, OBSERVATION_CHARS + 1):
        payload = {"ok": True, "result": {"body": "中" * size}}
        evidence = EvidenceStore().capture_result(
            db_session, task_id=task.id, run_id=run.id, action=action, result=payload,
        )
        summary = json.loads(evidence.summary)
        if size < OBSERVATION_CHARS:
            assert summary == payload
        else:
            assert summary["truncated"] and "log_path" not in summary
            raw, more = EvidenceStore.read(db_session, evidence, 0, evidence.content_size)
            assert not more and json.loads(raw) == payload
    assert not list(output_dir.glob("*.log"))
