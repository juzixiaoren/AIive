"""Native model/tool/observation cycle shared by chat streams and leased task runs."""
from __future__ import annotations

from time import perf_counter
from typing import Any

from langchain_core.messages import AIMessage

from aiive.core.function_calling import invoke_model, normalize_calls
from aiive.tool_discovery.service import get_discovery_service
from sqlalchemy.orm import Session
from aiive.tools.registry import ToolRegistry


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
    response = invoke_model(bound, messages, **options)
    elapsed = (perf_counter() - started) * 1000
    result = normalize_calls(response)
    result.response_metadata = {**result.response_metadata, "aiive_latency_ms": elapsed}
    return result
