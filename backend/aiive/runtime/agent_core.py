"""Native model/tool/observation cycle shared by chat streams and leased task runs."""
from __future__ import annotations

import sys
from time import perf_counter
from collections.abc import Callable
from typing import Any

from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

from aiive.core.function_calling import normalize_calls
from aiive.tool_discovery.service import get_discovery_service
from sqlalchemy.orm import Session
from aiive.tools.registry import ToolRegistry


# astream_events seeds LangChain's 25-step default before LangGraph sees the request.
# Let the agent's own completion, cancellation and context handling govern the loop.
AGENT_GRAPH_CONFIG: RunnableConfig = {"recursion_limit": sys.maxsize}


def recall_experience(
    db: Session, goal: str, registry: ToolRegistry, *, observations: str = "", **scope: Any,
) -> list[dict[str, Any]]:
    from aiive.experience.families import family_for
    from aiive.experience.retrieval import ExperienceInsightRetriever

    return ExperienceInsightRetriever(db).context(
        f"{goal} {observations}".strip(), family_for(goal), registry, **scope,
    )


def discover_capabilities(
    db: Session, catalog: ToolRegistry, execution: ToolRegistry, query: str, family: str, **options: Any,
) -> dict[str, Any]:
    from aiive.experience.retrieval import ExperienceInsightRetriever

    hints = ExperienceInsightRetriever(db).tool_hints(family, query, execution)
    if execution is not catalog:
        options["executable"] = frozenset(tool.safety.capability_id for tool in execution.registrations())
    return get_discovery_service().search(catalog, query, experience_hints=hints, **options)


def model_decision(bound: Any, messages: list[Any], **options: Any) -> AIMessage:
    started = perf_counter()
    response = bound.invoke(messages, **options)
    elapsed = (perf_counter() - started) * 1000
    result = normalize_calls(response)
    result.response_metadata = {**result.response_metadata, "aiive_latency_ms": elapsed}
    return result


def compile_agent(
    state_schema: Any, *, assistant: Callable[[Any], dict[str, Any]], authorize: Callable[[Any], str], tools: Callable[[Any], dict[str, Any]],
    validate: Callable[[Any], dict[str, Any]], after_validation: Callable[[Any], str],
    confirm: Callable[[Any], dict[str, Any]], abort: Callable[[Any], dict[str, Any]],
    prepare: Callable[[Any], dict[str, Any]] | None = None,
) -> Any:
    """Each observation reaches the next model request through the same graph.

    A durable adapter may already have authorized actions or a suspended run at
    entry. Its prepare node selects replay, inference, or suspension under lease.
    """
    graph = StateGraph(state_schema)
    graph.add_node("assistant", lambda state: assistant(state))
    graph.add_node("tools", lambda state: tools(state))
    graph.add_node("validate_tools", lambda state: validate(state))
    graph.add_node("confirm", lambda state: confirm(state))
    graph.add_node("validation_abort", lambda state: abort(state))
    boundary = "assistant"
    if prepare is not None:
        boundary = "prepare"
        prepare_node = prepare
        graph.add_node(boundary, lambda state: prepare_node(state))
        def route_prepared(state: dict[str, str]) -> str:
            return state["next_node"]

        graph.add_conditional_edges(boundary, route_prepared, {"assistant": "assistant", "tools": "tools", "end": END})
    graph.add_edge(START, boundary)
    graph.add_conditional_edges("assistant", authorize, {
        "continue": "validate_tools", "confirm": "confirm", "finalize": END, "retry": boundary,
    })
    graph.add_conditional_edges("validate_tools", after_validation, {
        "tools": "tools", "assistant": boundary, "validation_abort": "validation_abort",
        "confirm": "confirm", "finalize": END,
    })
    graph.add_edge("tools", boundary)
    graph.add_edge("confirm", END)
    graph.add_edge("validation_abort", END)
    return graph.compile()
