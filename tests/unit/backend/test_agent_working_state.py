"""Acceptance scenarios through the durable agent entry point and built-in tools."""
from datetime import timedelta

import pytest
import json
from langchain_core.messages import AIMessage
from unittest.mock import Mock

from aiive.control.tool_trust import ToolTrustPolicy
from aiive.db.models import AgentAction, AgentRun, AgentTaskEvent, Capability, CapabilityVersion
from aiive.task_runtime.agent_executor import TaskAgentExecutor
from aiive.task_runtime.evidence import EvidenceStore
from aiive.task_runtime.read_repository import TaskReadRepository
from aiive.task_runtime.repository import TaskRepository, utcnow
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.task_runtime.tool_injection import worker_tool_name
from aiive.task_runtime.watchers import WatcherService
from tests.support import ScriptedWorkerAgent, worker_call
from tests.unit.backend.test_persistent_task_runtime import _task, _thread


def chat_model(respond):
    model = Mock()

    def bind(definitions, **kwargs):
        del kwargs
        return Mock(invoke=lambda messages, **options: respond(messages, tools=definitions, **options))

    model.bind_tools.side_effect = bind
    model.invoke.side_effect = respond
    return model


def test_agent_changes_optional_plan_and_resumes_after_timed_wait(db_session):
    task = _task(db_session, _thread(db_session))
    due = utcnow() + timedelta(days=90)
    model_calls = iter([
        ("task_update_plan", {"plan": ["draft first approach"]}),
        ("task_update_plan", {"plan": ["revised approach"]}),
        ("task_watch", {"watch": {"watch_type": "time", "config": {"at": due.isoformat()}}}),
        ("task_update_plan", {"plan": []}),
        ("task_finish", {"summary": "done"}),
    ])
    prompts = []

    def respond(messages, **kwargs):
        if kwargs.get("tools") is None:
            return AIMessage(content="Finished.")
        name, args = next(model_calls)
        prompts.append(messages[-1].content)
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])

    engine = TaskAgentExecutor(db_session, chat_model=chat_model(respond))
    assert PersistentTaskRuntime(db_session, agent_executor=engine).run(task.id)["status"] == "blocked_user"
    assert task.task_state["plan"] == ["revised approach"]
    assert "draft first approach" not in prompts[-1]
    assert prompts[-1].count("revised approach") == 1
    db_session.expire_all()
    assert WatcherService(db_session).poll_due(now=due + timedelta(seconds=1)) == 1
    db_session.commit()
    engine = TaskAgentExecutor(db_session, chat_model=chat_model(respond))
    assert PersistentTaskRuntime(db_session, agent_executor=engine).run(task.id)["status"] == "succeeded"
    assert task.task_state["plan"] == []
    assert db_session.query(AgentRun).filter_by(task_id=task.id).count() == 2


def test_failed_task_resume_requires_the_current_version(db_session):
    task = _task(db_session, _thread(db_session))
    model = ScriptedWorkerAgent(worker_call('finish', {'report_status': "failed", 'summary': "attempt failed"}))
    assert PersistentTaskRuntime(db_session, agent_executor=model).run(task.id)["status"] == "failed"

    repo = TaskRepository(db_session)
    with pytest.raises(ValueError, match="task_version_changed"):
        repo.resume(task.id, task.version - 1, [])
    resumed = repo.resume(task.id, task.version, [])
    assert resumed.status == "queued"
    db_session.commit()
    agent = ScriptedWorkerAgent(worker_call("finish", {"summary": "recovered"}))
    assert PersistentTaskRuntime(db_session, agent_executor=agent).run(task.id)["status"] == "succeeded"
    notes = [m.content for m in agent.contexts[0] if m.type == "human" and "【用户已恢复任务】" in m.content]
    assert len(notes) == 1
    assert "attempt failed" in notes[0] and "task_read_history(sequence=" in notes[0]


@pytest.fixture
def database_tools(db_session, monkeypatch):
    from sqlalchemy.orm import sessionmaker

    factory = sessionmaker(bind=db_session.get_bind().engine)
    monkeypatch.setattr("aiive.tools.builtin_tools.SessionLocal", factory)
    monkeypatch.setattr("aiive.db.base.SessionLocal", factory)
    with factory() as db:
        yield db


def test_agent_creates_and_reuses_verified_runtime_capability(database_tools):
    db_session = database_tools
    ToolTrustPolicy.save(db_session, "full_trust", None)
    thread = _thread(db_session)
    creator = _task(db_session, thread, task_brief={})
    arguments = {
        "name": "count_orders",
        "description": "Count orders from a JSON document",
        "expression": "length(orders)",
        "examples": [{"input": {"orders": ["a", "b"]}, "expected": 2}],
    }
    received = []

    def decide(messages, **kwargs):
        if kwargs.get("tools") is None:
            return AIMessage(content="Verified transform.")
        bound = {item["function"]["name"] for item in kwargs["tools"]}
        step = len(received)
        received.append(messages[1].content)
        if step == 0:
            name, args = "task_search_capabilities", {"query": "register_json_transform"}
        elif step == 1:
            # 搜索结果说明如何加载定义，具体名称由模型选择；此处只要求有可操作的回执。
            assert any(type(message).__name__ == "ToolMessage" for message in messages)
            name, args = "task_search_capabilities", {"capability_id": "register_json_transform"}
        elif step == 2:
            schema = next(item["function"]["parameters"] for item in kwargs["tools"]
                          if item["function"]["name"] == "register_json_transform")
            assert "expression" in schema["properties"]
            name, args = "register_json_transform", arguments
        elif step in {3, 6}:
            name, args = "task_search_capabilities", {"query": "count_orders"}
        elif step in {4, 7}:
            loaded = next(json.loads(message.content)["loaded"]
                          for message in reversed(messages)
                          if type(message).__name__ == "ToolMessage" and message.name == "task_search_capabilities")
            identity = next(capability for capability in loaded if "count_orders" in capability)
            name, args = worker_tool_name(identity), {"data": {"orders": [1, 2, 3]}}
        else:
            name, args = "task_finish", {"summary": "verified"}
        assert name in bound
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])

    def run(task):
        executor = TaskAgentExecutor(db_session, chat_model=chat_model(decide))
        return PersistentTaskRuntime(db_session, agent_executor=executor).run(task.id)

    assert run(creator)["status"] == "succeeded"
    identity = db_session.query(Capability.capability_id).one()[0]
    assert db_session.query(CapabilityVersion).one().smoke_result == {"passed": 1}
    db_session.expire_all()
    later = _task(db_session, thread, task_brief={})
    assert run(later)["status"] == "succeeded"
    for task in (creator, later):
        action = db_session.query(AgentAction).filter_by(task_id=task.id, capability_id=identity).one()
        assert action.status == "succeeded" and action.evidence_refs
        evidence = TaskReadRepository(db_session).get_evidence(task.id, action.evidence_refs[0]["evidence_id"])
        data, more = EvidenceStore.read(db_session, evidence, 0, 4096)
        assert not more and json.loads(data)["result"]["value"] == 3
    assert db_session.query(AgentTaskEvent).filter_by(task_id=later.id, event_type="tool_search").count() == 1
