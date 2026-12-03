"""Acceptance scenarios through the durable agent entry point and built-in tools."""
from datetime import timedelta

import pytest
import json
from langchain_core.messages import AIMessage
from unittest.mock import Mock

from aiive.control.tool_trust import ToolTrustPolicy
from aiive.db.models import AgentAction, AgentRun, AgentTaskEvent, Capability, CapabilityVersion
from aiive.task_runtime.agent_executor import TaskAgentExecutor
from aiive.task_runtime.context_assembler import TaskContextAssembler
from aiive.task_runtime.evidence import EvidenceStore
from aiive.task_runtime.read_repository import TaskReadRepository
from aiive.task_runtime.function_decisions import proposal_function_name
from aiive.task_runtime.repository import TaskRepository, utcnow
from aiive.task_runtime.runtime import PersistentTaskRuntime
from aiive.task_runtime.schemas import ActionProposal
from aiive.task_runtime.watchers import WatcherService
from tests.unit.backend.test_persistent_task_runtime import SequenceAgent, _task, _thread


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
        prompts.append(messages[1].content)
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])

    engine = TaskAgentExecutor(db_session, chat_model=chat_model(respond))
    assert PersistentTaskRuntime(db_session, agent_executor=engine).run(task.id)["status"] == "blocked_user"
    assert task.task_state["plan"] == ["revised approach"]
    assert "draft first approach" not in prompts[-1]
    assert prompts[-1].count("revised approach") == 1
    assert "checkpoint" not in TaskContextAssembler(db_session).snapshot(task, [])
    db_session.expire_all()
    assert WatcherService(db_session).poll_due(now=due + timedelta(seconds=1)) == 1
    db_session.commit()
    engine = TaskAgentExecutor(db_session, chat_model=chat_model(respond))
    assert PersistentTaskRuntime(db_session, agent_executor=engine).run(task.id)["status"] == "succeeded"
    assert task.task_state["plan"] == []
    assert db_session.query(AgentRun).filter_by(task_id=task.id).count() == 2


def test_periodic_quota_rollover_and_failed_task_can_resume(db_session, monkeypatch):
    now = utcnow()
    task = _task(db_session, _thread(db_session), budgets={"max_model_calls": 1, "period": "day"})
    task.usage = {**task.usage, "model_calls": 1}
    runtime = PersistentTaskRuntime(db_session, agent_executor=SequenceAgent())
    assert runtime.run(task.id)["reason"] == "model_call_budget_exhausted"
    wake = now + timedelta(days=1)
    monkeypatch.setattr("aiive.task_runtime.runtime.utcnow", lambda: wake)
    monkeypatch.setattr("aiive.task_runtime.repository.utcnow", lambda: wake)
    assert WatcherService(db_session).poll_due(now=wake) == 1
    model = SequenceAgent(ActionProposal(decision="finish", report_status="failed", summary="attempt failed"))
    assert PersistentTaskRuntime(db_session, agent_executor=model).run(task.id)["status"] == "failed"
    assert task.usage["model_calls"] == 2
    repo = TaskRepository(db_session)
    with pytest.raises(ValueError, match="task_version_changed"):
        repo.resume(task.id, task.version - 1, [])
    repo.resume(task.id, task.version, [], {"max_model_calls": 3})
    model = SequenceAgent(ActionProposal(decision="finish", summary="second attempt worked"))
    assert PersistentTaskRuntime(db_session, agent_executor=model).run(task.id)["status"] == "succeeded"
    assert task.usage["model_calls"] == 3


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
        view = json.loads(messages[1].content)
        if step == 0:
            name, args = "task_search_capabilities", {"query": "register_json_transform"}
        elif step == 1:
            assert "register_json_transform" in messages[1].content
            name, args = "task_describe_capability", {"capability_id": "register_json_transform"}
        elif step == 2:
            schema = next(item["function"]["parameters"] for item in kwargs["tools"]
                          if item["function"]["name"] == proposal_function_name("register_json_transform"))
            assert "expression" in schema["properties"]["arguments"]["properties"]
            name, args = proposal_function_name("register_json_transform"), {"arguments": arguments}
        elif step in {3, 6}:
            name, args = "task_search_capabilities", {"query": "count_orders"}
        elif step in {4, 7}:
            identity = next(tool["capability_id"] for tool in view["tools"]["loaded"]
                            if "count_orders" in tool["capability_id"])
            name, args = proposal_function_name(identity), {"arguments": {"data": {"orders": [1, 2, 3]}}}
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
