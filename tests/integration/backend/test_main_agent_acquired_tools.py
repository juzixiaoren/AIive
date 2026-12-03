"""A capability built by the durable Agent is callable in an ordinary Turn."""
import json

from langchain_core.messages import AIMessage

from aiive.control.tool_trust import ToolTrustPolicy
from aiive.task_runtime.agent_executor import TaskAgentExecutor
from aiive.task_runtime.function_decisions import proposal_function_name
from aiive.task_runtime.runtime import PersistentTaskRuntime
from tests.unit.backend.test_agent_working_state import chat_model
from tests.unit.backend.test_persistent_task_runtime import _task, _thread


def test_main_dynamically_binds_transform_on_the_same_turn(db, monkeypatch):
    from aiive.core.llm_client import FakeLLMClient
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
        (proposal_function_name("register_json_transform"), {"arguments": arguments}),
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
