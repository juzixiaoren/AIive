"""Self-development context uses the current checkout and scoped capabilities."""
from aiive.db.models import Thread
from aiive.task_runtime.context_engine import ContextEngine
from aiive.task_runtime.project_guidance import enters_source_root
from aiive.task_runtime.repository import TaskRepository
from aiive.tools.registry import get_tool_registry


def test_source_navigation_only_accepts_literal_checkout():
    assert enters_source_root("cd /source && ls", "/source")
    assert enters_source_root("cd -- '/source/' && ls", "/source")
    for other in ("cd /source2 && ls", "echo 'cd /source && ls'", "cd $TARGET && ls", "cd /tmp && ls"):
        assert not enters_source_root(other, "/source")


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
    messages, _, context = ContextEngine(db_session).prefix(task, execution=execution)
    assert context["runtime"]["development_tools"] == ["run_selfdev_tests"]
    assert context["runtime"]["publisher_configured"] is True
    assert "never-include-me" not in str(messages)
