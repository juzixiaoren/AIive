"""共享 Function Calling 契约、修复配对与原生控制调用校验。"""

from unittest.mock import Mock

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage

from aiive.tools.base import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool

from aiive.core.function_calling import (
    build_chat_model, correction_allowed, function_definition, invoke_model, normalize_calls, response_usage, validate_calls,
)
from aiive.core.llm_client import LLMClientError
from tests.support import FakeLLMClient
from aiive.task_runtime.control_tools import CONTROL_NAMES, ControlRegistry
from aiive.tools.registry import ToolDefinition, CapabilitySafetySchema, ToolRegistry
from aiive.tools.langchain_adapter import build_langchain_tools


def registry(handler=None):
    result = ToolRegistry()
    class FakeTool9(BaseTool):

        def _run(self, **arguments):
            return (handler or Mock())(**arguments)
    result.register(FakeTool9(ToolDefinition(CapabilitySafetySchema('probe', 'local_builtin', 'trusted', 'low'), input_schema={'type': 'object', 'additionalProperties': False, '$defs': {'Row': {'type': 'object', 'additionalProperties': False, 'required': ['count'], 'properties': {'count': {'type': 'integer', 'minimum': 1}}}}, 'properties': {'rows': {'type': 'array', 'items': {'$ref': '#/$defs/Row'}}}, 'required': ['rows']})))
    return result


def message(*calls, **kwargs):
    return AIMessage(content="", tool_calls=[{"id": f"call_{index}", "name": name, "args": args}
        for index, (name, args) in enumerate(calls)], **kwargs)


def test_model_factory_explicitly_disables_hidden_infrastructure_retries():
    model = build_chat_model(FakeLLMClient())
    assert model.max_retries == 0
    assert not model.streaming
    assert build_chat_model(FakeLLMClient(), streaming=True).streaming


@pytest.mark.parametrize("partial", [False, True])
def test_stream_eof_discards_entire_turn_without_finish_reason(partial):
    bound = Mock()
    bound.stream.return_value = [AIMessageChunk(content="", tool_call_chunks=[
        {"id": "first", "index": 0, "name": "probe", "args": "{}"},
        {"id": "second", "index": 1, "name": "probe", "args": '{"id":42' if partial else '{"id":42}'},
    ])]
    with pytest.raises(LLMClientError) as error:
        invoke_model(bound, [], streaming=True)
    assert error.value.code == "llm_stream_incomplete" and error.value.retryable
    bound.invoke.assert_not_called()


@pytest.mark.parametrize(("finish", "issue"), [
    ("tool_calls", "invalid_tool_arguments"), ("length", "output_truncated"),
])
def test_stream_never_executes_auto_completed_json(finish, issue):
    bound = Mock()
    bound.stream.return_value = [
        AIMessageChunk(content="", tool_call_chunks=[
            {"id": "first", "index": 0, "name": "probe", "args": '{"id":'},
            {"id": "second", "index": 1, "name": "probe", "args": '{"secret":'},
        ]),
        AIMessageChunk(content="", tool_call_chunks=[
            {"index": 0, "args": "42}"}, {"index": 1, "args": '"private"'},
        ]),
        AIMessageChunk(content="", response_metadata={"finish_reason": finish}),
        AIMessageChunk(content="", usage_metadata={
            "input_tokens": 8, "output_tokens": 2, "total_tokens": 10, "input_token_details": {"cache_read": 5},
        }),
    ]
    result = normalize_calls(invoke_model(bound, [], streaming=True))
    assert [call["args"] for call in result.tool_calls] == [{"id": 42}, {}]
    assert result.additional_kwargs["aiive_call_errors"]["second"]["issues"][0]["code"] == issue
    assert "private" not in str(result)
    assert response_usage(result)["cache_read_tokens"] == 5


def test_main_and_worker_share_one_native_contract_without_execution():
    handler = Mock()
    registered = registry(handler)
    capability = registered.get("probe")
    canonical = function_definition(capability)["parameters"]
    assert build_langchain_tools(registered)[0].args_schema == canonical
    assert "arguments" not in canonical["properties"] and "$defs" in canonical
    assert "capability_id" not in canonical["properties"] and "descriptor_hash" not in canonical["properties"]
    call = message(("probe", {"rows": [{"count": 2}]}))
    assert validate_calls(call, registered).ok
    handler.assert_not_called()


def test_nested_error_reports_safe_paths_and_actual_type():
    call = message(("probe", {"rows": [{"count": "SECRET"}]}))
    result = validate_calls(call, registry())
    issue = result.errors["call_0"]["issues"][0]
    assert issue["path"] == "rows.0.count"
    assert issue["expected"] == "integer" and issue["received"] == "str"
    assert "SECRET" not in str(result.errors)


def test_terminal_controls_validate_strict_arguments():
    controls = ControlRegistry()
    assert "task_finish" in CONTROL_NAMES and "task_ask_user" in CONTROL_NAMES
    assert controls.validate("task_finish", {"summary": "one"}).ok
    assert not controls.validate("task_finish", {"unexpected": 1}).ok
    assert not controls.validate("task_ask_user", {}).ok


def test_main_may_reply_with_text_and_validate_batch_atomically():
    registered = registry()
    assert validate_calls(AIMessage(content="answer"), registered).ok
    calls = message(("probe", {"rows": [{"count": "bad"}]}), ("probe", {"rows": [{"count": 2}]}))
    result = validate_calls(calls, registered)
    assert len(result.errors) == 2
    assert result.errors["call_1"]["error_type"] == "batch_aborted_due_to_invalid_arguments"


def test_invalid_json_arguments_never_repaired_or_executed():
    malformed = AIMessage(content="", invalid_tool_calls=[{"id": "bad", "name": "probe", "args": '{"secret":', "error": "parser"}])
    normalized = normalize_calls(malformed)
    assert normalized.invalid_tool_calls == []
    assert normalized.tool_calls[0]["args"] == {}
    result = validate_calls(normalized, registry())
    assert result.errors["bad"]["issues"][0]["code"] == "invalid_tool_arguments"
    assert "secret" not in str(result.retry_turn(normalized))


def test_length_stop_does_not_execute_auto_closed_streaming_arguments():
    original = message(("probe", {"rows": []}), ("probe", {"rows": [{"count": 2}]}),
                       response_metadata={"finish_reason": "length"})
    normalized = normalize_calls(original)
    assert normalized.tool_calls[0]["args"] == {"rows": []}
    assert normalized.tool_calls[1]["args"] == {}
    assert set(normalized.additional_kwargs["aiive_call_errors"]) == {"call_1"}
    assert validate_calls(normalized, registry()).errors["call_1"]["error_type"] == "output_truncated"


def test_duplicate_ids_rejected_and_repair_pairing_is_unambiguous():
    original = message(("probe", {"rows": []}), ("probe", {"rows": []}))
    original.tool_calls[1]["id"] = "call_0"
    normalized = normalize_calls(original)
    assert len({c["id"] for c in normalized.tool_calls}) == 2
    assert not validate_calls(normalized, registry()).ok


@pytest.mark.parametrize("name,args,decision", [
    ("task_finish", {"summary": "done", "report_status": "partial"}, "finish"),
    ("task_ask_user", {"question": "what?"}, "ask_user"),
    ("task_watch", {"watch": {"watch_type": "time", "config": {"at": "2026-11-17T00:00:00Z"}}}, "watch"),
    ("task_search_capabilities", {"query": "file"}, "search_capabilities"),
    ("task_search_capabilities", {"query": "file", "namespace_ids": ["builtin:utilities"], "limit": 8}, "search_capabilities"),
    ("task_search_capabilities", {"capability_id": "probe"}, "describe_capability"),
    ("task_describe_capability", {"capability_id": "probe"}, "describe_capability"),  # 历史会话
])
def test_controls_map_to_internal_dto(name, args, decision):
    controls = ControlRegistry()
    assert controls.validate(name, args).ok
    assert controls.proposal(name, args).decision == decision


def test_same_correction_limit_and_usage_for_both_hosts():
    assert correction_allowed(1) and correction_allowed(2) and not correction_allowed(3)
    assert response_usage(AIMessage(content="", usage_metadata={"input_tokens": 5, "output_tokens": 3, "total_tokens": 8})) == {
        "prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}
    assert response_usage(AIMessage(content="", response_metadata={"token_usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}}))["total_tokens"] == 8


def test_main_native_invalid_call_repairs_before_handler(db_session):
    from langchain_core.messages import HumanMessage
    from aiive.runtime.agent_graph import AgentGraph
    calls = []
    registered = registry(lambda rows: calls.append(rows) or {"count": len(rows)})
    class Assistant:
        count = 0
        def invoke(self, messages):
            self.count += 1
            if self.count == 1:
                return AIMessage(content="", invalid_tool_calls=[{"id": "broken", "name": "probe", "args": '{"rows":', "error": "parse"}])
            if self.count == 2:
                assert isinstance(messages[-1], ToolMessage)
                assert messages[-1].tool_call_id == "broken"
                return message(("probe", {"rows": [{"count": 1}]}))
            return AIMessage(content="done")
    assistant = Assistant()
    compiled, _, _ = AgentGraph(FakeLLMClient(), db_session)._build_graph(assistant, build_langchain_tools(registered), registered)
    compiled.invoke({"messages": [HumanMessage(content="probe")], "tool_records": []})
    assert calls == [[{"count": 1}]] and assistant.count == 3


def test_main_invalid_high_risk_arguments_repair_before_approval(db_session):
    from dataclasses import replace
    from langchain_core.messages import HumanMessage
    from aiive.runtime.agent_graph import AgentGraph
    handler = Mock()
    registered = registry(handler)
    original = registered.get("probe")
    registered.register(original.with_definition(replace(original.definition, safety=replace(original.safety, risk_level='high', requires_confirmation=True))))
    class Assistant:
        count = 0
        def invoke(self, messages):
            self.count += 1
            return message(("probe", {"rows": [{"count": "invalid"}]}))
    assistant = Assistant()
    compiled, _, approvals = AgentGraph(FakeLLMClient(), db_session)._build_graph(assistant, build_langchain_tools(registered), registered)
    compiled.invoke({"messages": [HumanMessage(content="probe")], "tool_records": []})
    assert assistant.count == 3 and approvals == []
    handler.assert_not_called()


@pytest.mark.parametrize("risk", ["high", "critical"])
def test_context_function_and_langchain_export_identical_safety_contract(db_session, monkeypatch, risk):
    from dataclasses import replace
    from aiive.db.models import Thread
    from aiive.runtime.context_assembler import ContextAssembler
    from tests.unit.backend.test_context_assembler import _FakeTokenCounter

    registered = registry()
    original = registered.get('probe').with_definition(replace(registered.get('probe').definition, input_schema={'type': 'object', 'properties': {'count': {'type': 'integer', 'minimum': 1}}, 'required': ['count'], 'additionalProperties': False}))
    registered.register(original.with_definition(replace(original.definition, description='Probe rows', safety=replace(original.safety, risk_level=risk, writes_external_world=True))))
    monkeypatch.setattr("aiive.runtime.turn_tool_surface.build_turn_tool_registry", lambda _: registered)
    thread = Thread(id="safety-description-thread", title="contract")
    db_session.add(thread)
    db_session.flush()
    context = ContextAssembler(_FakeTokenCounter()).assemble(db_session, "probe", thread)
    definition = function_definition(registered.get("probe"))
    bound = convert_to_openai_tool(build_langchain_tools(registered)[0])["function"]
    exported = context.tools_schema[0]["function"]
    assert exported == definition == bound
    assert definition["description"] == f"Probe rows (side_effect: true) (risk: {risk})"
    assert definition["parameters"] == original.input_schema


def test_all_registered_model_schemas_cover_required_handler_arguments():
    import inspect

    from jsonschema import Draft202012Validator
    from aiive.runtime.turn_tool_surface import build_turn_tool_registry
    from aiive.tools.registry import get_tool_registry

    main = build_turn_tool_registry([object()])
    exported = {tool.name: convert_to_openai_tool(tool)["function"]["parameters"]
                for tool in build_langchain_tools(main)}
    for catalog in (main, get_tool_registry()):
        for tool in catalog.registrations():
            key = tool.safety.capability_id
            schema = function_definition(tool)["parameters"]
            Draft202012Validator.check_schema(schema)
            properties = set(schema.get("properties", {}))
            required = set(schema.get("required", []))
            params = inspect.signature(tool._run).parameters
            injected = {"db", "ctx", "_execution", "tool_call_id"}
            mandatory = {name for name, param in params.items()
                         if param.default is inspect.Parameter.empty
                         and param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)}
            assert mandatory - injected <= required, key
            if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                assert properties <= params.keys(), key
            if catalog is main:
                assert set(exported[key].get("required", [])) == required, key
                assert set(exported[key].get("properties", {})) == properties, key
    for tool in ControlRegistry().definitions():
        Draft202012Validator.check_schema(tool["function"]["parameters"])


def test_memory_cleanup_can_continue_the_same_turn(db_session):
    from langchain_core.messages import HumanMessage
    from aiive.forget.concurrency import forget_revision
    from aiive.forget.phase_a_shield import execute_phase_a_shield
    from aiive.memory.memory_store import MemoryStore
    from aiive.runtime.agent_graph import AgentGraph
    from tests.integration.backend.test_forget_v6261 import memory, source

    _, _, event = source(db_session)
    records = [memory(db_session, event) for _ in range(4)]
    prior = forget_revision(db_session)

    def cleanup(rows):
        receipt = execute_phase_a_shield(db_session, mode="memory_only", memory_ids=[r.id for r in records])
        db_session.commit()
        return {"removed": receipt["target_count"]}

    class Assistant:
        def invoke(self, messages):
            if isinstance(messages[-1], HumanMessage):
                return message(("probe", {"rows": [{"count": 4}]}))
            assert isinstance(messages[-1], ToolMessage)
            assert "removed" in messages[-1].content
            return AIMessage(content="cleanup complete")

    graph = AgentGraph(FakeLLMClient(), db_session)
    registered = registry(cleanup)
    compiled, _, _ = graph._build_graph(
        Assistant(), build_langchain_tools(registered), registered, context_forget_revision=prior,
    )
    result = compiled.invoke({"messages": [HumanMessage(content="clean up")], "tool_records": []})
    assert result["messages"][-1].content == "cleanup complete"
    assert forget_revision(db_session) == prior
    assert not MemoryStore(db_session).list_all()
    signal = graph._memory_signal_for_turn("forget", "done", "trace", "user", [{"name": "forget"}])
    assert signal.action == "skip"
