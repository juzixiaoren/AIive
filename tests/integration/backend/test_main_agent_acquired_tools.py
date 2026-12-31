"""A capability built by the durable Agent is callable in an ordinary Turn."""
import json

from langchain_core.messages import AIMessage

from aiive.control.tool_trust import ToolTrustPolicy
from aiive.task_runtime.agent_executor import TaskAgentExecutor
from aiive.task_runtime.runtime import PersistentTaskRuntime
from tests.unit.backend.test_agent_working_state import chat_model
from tests.unit.backend.test_persistent_task_runtime import _task, _thread


def test_main_dynamically_binds_transform_on_the_same_turn(db, monkeypatch):
    from tests.support import FakeLLMClient
    from aiive.runtime.agent_graph import AgentGraph
    from aiive.runtime import turn_execution
    from langchain_core.messages import ToolMessage

    ToolTrustPolicy.save(db, "full_trust", None)
    thread = _thread(db)
    task = _task(db, thread, task_brief={})
    arguments = {"name": "sum_rows", "description": "Add row values", "expression": "sum(rows)",
                 "examples": [{"input": {"rows": [4, 5]}, "expected": 9}]}
    calls = iter([
        ("task_describe_capability", {"capability_id": "register_json_transform"}),
        ("register_json_transform", arguments),
        ("task_finish", {"summary": "Registered sum_rows"}),
    ])

    def worker(messages, tools=None, **kwargs):
        if tools is None:
            return AIMessage(content="Registered sum_rows")
        name, args = next(calls)
        return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])

    assert PersistentTaskRuntime(db, agent_executor=TaskAgentExecutor(db, chat_model=chat_model(worker))).run(task.id)["status"] == "succeeded"

    class MainModel:
        def bind_tools(self, tools):
            self.names = {tool.name for tool in tools}
            return self

        def invoke(self, messages):
            results = [m for m in messages if isinstance(m, ToolMessage)]
            if len(results) > 1:
                assert json.loads(str(results[-1].content).split("\n")[-1])["value"] == 15
                return AIMessage(content="The row total is 15.")
            if results:
                assert "sum_rows" in results[-1].content
                name = next(name for name in self.names if name.startswith("transform_"))
                args = {"data": {"rows": [7, 8]}}
            else:
                assert not any(name.startswith("transform_") for name in self.names)
                name, args = "search_worker_capabilities", {"query": "sum_rows"}
            return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])

    monkeypatch.setattr(AgentGraph, "_build_langchain_llm", lambda self: MainModel())
    result = turn_execution.TurnExecutionService(FakeLLMClient()).execute_turn(
        "Add row values using sum_rows", thread_id=thread.id,
    )
    assert "The row total is 15." in str(result)
    from aiive.db.models import AgentTask
    assert db.query(AgentTask).count() == 1


def test_main_retains_first_transform_after_discovering_five_more(db, monkeypatch):
    from langchain_core.messages import ToolMessage

    from aiive.db.models import Capability, Event
    from aiive.forget.durable_sources import persist_sources
    from aiive.runtime.agent_graph import AgentGraph
    from aiive.runtime.turn_execution import TurnExecutionService
    from aiive.tools.registry import compute_descriptor_hash
    from tests.support import FakeLLMClient

    ToolTrustPolicy.save(db, "full_trust", None)
    thread = _thread(db)
    event = Event(thread_id=thread.id, trace_id=thread.id, event_type="user_message", payload={"content": "sum"})
    db.add(event)
    keys = []
    for i in range(6):
        definition = {"description": f"Sum rows {i}", "expression": "sum(rows)", "language": "jmespath"}
        digest = compute_descriptor_hash(definition)
        key = f"json_transform:sum_rows_{i}:{digest}"
        capability = Capability(capability_id=key, name=f"sum_rows_{i}", definition=definition,
                                state="active", descriptor_hash=digest)
        db.add(capability)
        db.flush()
        persist_sources(db, "capability", capability.id, {"source_event_id": event.id})
        keys.append(key)
    db.commit()

    def search(db, catalog, execution, query, family, **options):
        hits = keys[:1] if query == "first" else keys[1:]
        return {"tools": [{"capability_id": key} for key in [*hits, "run_shell"]]}

    class Model:
        def bind_tools(self, tools):
            self.names = {tool.name for tool in tools}
            return self

        def invoke(self, messages):
            results = [m for m in messages if isinstance(m, ToolMessage)]
            aliases = {name for name in self.names if name.startswith("transform_")}
            assert "run_shell" not in self.names
            if not results:
                assert not aliases
                name, args = "search_worker_capabilities", {"query": "first"}
            elif len(results) == 1:
                assert len(aliases) == 1
                self.first = next(iter(aliases))
                name, args = "search_worker_capabilities", {"query": "more"}
            elif len(results) == 2:
                assert len(aliases) == 2 and self.first in aliases
                receipt = json.loads(str(results[-1].content).split("\n")[-1])
                assert list(receipt["bound_tools"]) == keys[1:2]
                assert [item["capability_id"] for item in receipt["tools"]] == [*keys[1:], "run_shell"]
                name, args = "search_worker_capabilities", {"capability_id": keys[-1]}
            elif len(results) == 3:
                receipt = json.loads(str(results[-1].content).split("\n")[-1])
                assert len(aliases) == 3 and receipt["bound_tools"][keys[-1]] in aliases
                assert "definition" not in receipt
                name, args = self.first, {"data": {"rows": [7, 8]}}
            else:
                assert json.loads(str(results[-1].content).split("\n")[-1])["value"] == 15
                return AIMessage(content="Sum is 15.")
            return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"call_{len(results)}"}])

    monkeypatch.setattr("aiive.runtime.agent_core.discover_capabilities", search)
    monkeypatch.setattr(AgentGraph, "_build_langchain_llm", lambda self: Model())
    result = TurnExecutionService(FakeLLMClient()).execute_turn("Sum rows with the first transform", thread_id=thread.id)
    assert "Sum is 15." in str(result)
