"""Self-development context uses the current checkout and scoped capabilities."""
import json

from aiive.db.models import Thread
from aiive.task_runtime.context_engine import ContextEngine
from aiive.task_runtime.development_workspace import needs_checkout
from aiive.task_runtime.repository import TaskRepository
from aiive.tools.registry import ToolRegistry, get_tool_registry


def test_checkout_selection_uses_explicit_paths_not_shell_syntax(tmp_path, monkeypatch):
    source = tmp_path / "source"
    monkeypatch.setenv("AIIVE_SOURCE_ROOT", str(source))
    scratch = tmp_path / "scratch"
    shell = get_tool_registry().get("run_shell")
    assert not needs_checkout(shell, {"command": "test -e /tmp/example"}, scratch=scratch)
    assert not needs_checkout(shell, {"command": f"echo 'cd {source} && ls'", "cwd": "."}, scratch=scratch)
    assert needs_checkout(shell, {"command": "ls", "cwd": str(source)}, scratch=scratch)
    assert needs_checkout(shell, {"command": "ls"})  # Persisted tasks retain source-relative semantics.


def create_task(db):
    thread = Thread(title="Worker progress")
    db.add(thread)
    db.flush()
    repo = TaskRepository(db)
    return repo, repo.create_task(thread_id=thread.id, goal="Example", enqueue=False)


def test_development_context_only_shows_current_tools_and_no_secret(db_session, monkeypatch):
    _, task = create_task(db_session)
    monkeypatch.setenv("AIIVE_GITHUB_PUBLISHER_SECRET", "never-include-me")
    monkeypatch.setenv("AIIVE_GITHUB_PUBLISHER_URL", "https://example.invalid")
    execution = get_tool_registry().scoped({"run_selfdev_tests"})
    decision = ContextEngine(db_session).build(task, execution=execution, available=execution)
    messages = decision.request(decision.prefix)
    context = json.loads(messages[-1].content)["current_state"]
    assert context["runtime"]["development_tools"] == ["run_selfdev_tests"]
    assert context["runtime"]["publisher_configured"] is True
    assert "never-include-me" not in str(messages)


def test_development_guidance_is_loaded_on_entry_without_rewriting_the_prefix(db_session, monkeypatch):
    from aiive.selfdev import development

    _, task = create_task(db_session)
    monkeypatch.setattr(development, "development_status", lambda: {"status": "aligned"})
    engine = ContextEngine(db_session)
    registry = ToolRegistry()
    before = engine.build(task, execution=registry, available=registry)
    task.task_state = {**task.task_state, "development_started": True}
    after = engine.build(task, execution=registry, available=registry)
    assert before.prefix == after.prefix
    assert "全仓 basedpyright" in before.prefix[0].content
    assert "runtime.canonical_source_root" not in str(before.suffix)
    assert "runtime.canonical_source_root" in str(after.suffix)
    assert any(ref.startswith("task_runtime.development@") for ref in after.prompt_refs)
    assert not any(ref.startswith("task_runtime.development@") for ref in before.prompt_refs)


def test_all_retrieved_experience_moves_after_history():
    workflow = {"kind": "skill", "id": "stable"}
    episode = {"kind": "episode", "id": "recent"}
    context = {"experience": [workflow, episode]}
    stable, live = ContextEngine.split_context(context)
    assert stable == {}
    assert live == {"experience": [workflow, episode]}
    assert context["experience"] == [workflow, episode]


def test_experience_records_changes_including_clear(db_session):
    from dataclasses import replace
    from aiive.db.models import AgentTaskEvent
    from aiive.task_runtime.runtime import PersistentTaskRuntime
    from tests.support import ScriptedWorkerAgent, worker_call

    _, task = create_task(db_session)
    first = [{"id": "skill", "kind": "skill", "version": 1, "builtin": True}]
    updated = [{**first[0], "version": 2}]
    selections = iter([first, first, updated, [], []])

    class Agent(ScriptedWorkerAgent):
        def decide(self, *args, **kwargs):
            decision = super().decide(*args, **kwargs)
            return replace(decision, input_snapshot={"experience_uses": next(selections)})

    agent = Agent(*(worker_call("update_plan", {"plan": [str(i)]}) for i in range(4)),
                  worker_call("finish", {"summary": "done"}))
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    events = db_session.query(AgentTaskEvent).filter_by(task_id=task.id, event_type="experience_used")
    assert [row.payload["uses"] for row in events.order_by(AgentTaskEvent.sequence)] == [first, updated, []]


def test_retire_only_expired_task_directories_without_live_sessions(db_session, tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from aiive.config import settings
    from aiive.project_paths import scratch_root
    from aiive.task_runtime import development_workspace

    monkeypatch.setattr(settings, "aiive_data_dir", str(tmp_path))
    old, running, recent, live = [create_task(db_session)[1] for _ in range(4)]
    now = datetime.now(UTC)
    for task in (old, running, recent, live):
        (scratch_root() / task.id).mkdir(parents=True)
        if task != running:
            task.status = "succeeded"
            task.completed_at = now - timedelta(days=settings.aiive_coding_workspace_retention_days + 1)
    recent.completed_at = now
    db_session.flush()
    (scratch_root() / "unrelated").mkdir()
    monkeypatch.setattr(development_workspace, "task_has_live_sessions", lambda task_id: task_id == live.id)
    development_workspace.prune_task_directories(db_session)
    assert {p.name for p in scratch_root().iterdir()} == {running.id, recent.id, live.id, "unrelated"}
