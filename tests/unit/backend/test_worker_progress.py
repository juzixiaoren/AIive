"""Regression tests for self-development tasks stuck inspecting a checkout."""
import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from aiive.db.models import Thread
from aiive.runtime.context_budget import ContextBudget
from aiive.runtime.token_models import TokenCount
from aiive.task_runtime.compaction import fit_conversation
from aiive.task_runtime.context_engine import ContextEngine
from aiive.task_runtime.conversation import ConversationStore
from aiive.task_runtime.inspection import enters_source_root, inspection_review
from aiive.task_runtime.repository import TaskRepository
from aiive.tools.registry import get_tool_registry
from aiive.tools.shell_policy import classify_shell_command

TOOLS = [{"function": {"name": "edit_file"}}]
COMMAND = "cd /source && sed -n '1,12p' example.py"


def batch(start, n=1, name="run_shell", command=COMMAND):
    ids = [str(i) for i in range(start, start + n)]
    return [
        AIMessage(content="", tool_calls=[{"id": i, "name": name, "args": {"command": command}} for i in ids]),
        *(ToolMessage(tool_call_id=i, name=name, status="error" if i == "3" else "success",
                      content=json.dumps({"truncated": i == "2"})) for i in ids),
    ]


def review(messages):
    return inspection_review(messages, TOOLS, read_only=False)


def test_inspection_checkpoints_follow_batches_without_authorizing_shell():
    assert not classify_shell_command(COMMAND).read_only
    history = batch(0, 7)
    assert review(history) is None
    history += batch(7, 2)
    assert review(history) == {"reads": 9, "errors": 1, "truncated": 1}
    assert inspection_review(history, TOOLS, read_only=True) is None
    assert inspection_review(history, [{"function": {"name": "read_file"}}], read_only=False) is None
    assert review(history[:-1]) is None
    history += batch(9, name="read_task_artifact")
    assert review(history) is None
    history += batch(10, 6, "search_files")
    assert review(history) is None
    assert review(history + batch(16, name="read_file"))["reads"] == 16


@pytest.mark.parametrize("change", [
    batch(8, name="write_file"), batch(8, name="task_update_plan"),
    batch(8, command="cd /source && python -m pytest"),
    batch(8, command="cd /source && sed -i 's/foo/bar/' example.py"),
    [HumanMessage(content="New instructions")],
])
def test_work_or_new_input_resets_inspection(change):
    assert review(batch(0, 7) + change + batch(9)) is None


def test_source_navigation_only_accepts_literal_checkout():
    assert enters_source_root(COMMAND, "/source")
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


def test_reminder_is_budgeted_once_without_changing_persistent_history(db_session):
    repo, task = create_task(db_session)
    store = ConversationStore(repo, task)
    store.note("Goal")
    for message in batch(0, 8):
        store.append(message)
    events = store.events()
    raw = store.load(events)
    checkpoint = review(raw)
    assert checkpoint

    def count(messages, with_tools):
        assert with_tools
        assert isinstance(messages[0], SystemMessage)
        assert str(messages).count("运行时进度检查") == 1
        assert messages[1:] == raw
        return TokenCount(100, 0)

    for _ in range(2):
        projected, _, _ = fit_conversation(
            store, [], events, budget=ContextBudget(2000, 300), revision=0,
            count=count, summarize=lambda *_: pytest.fail("unexpected compaction"),
            model_id="test", review=checkpoint,
        )
        assert "连续 8 次" in projected[0].content
        assert store.load() == raw
