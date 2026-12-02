"""Persist and invoke tested, side-effect-free JSON transforms."""
from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, ClassVar, override

import jmespath
from jmespath.exceptions import JMESPathError
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from aiive.context.run_context import RunContext
from aiive.db.models import Capability, CapabilityVersion
from aiive.forget.durable_sources import sources_visible
from aiive.task_runtime.read_repository import inherit_sources
from aiive.tools.base import BaseTool, DatabaseTool
from aiive.tools.registry import CapabilitySafetySchema, ToolDefinition, ToolRegistry, compute_descriptor_hash

if TYPE_CHECKING:
    from aiive.forget.content_scope import ContentScope

PREFIX = "json_transform:"


def bounded_json(value: Any, *, limit: int) -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError("invalid_json_value") from error
    if len(encoded) > limit:
        raise ValueError("json_transform_size_exceeded")
    return encoded


def evaluate(expression: str, data: Any) -> Any:
    bounded_json(data, limit=64_000)
    try:
        result = jmespath.search(expression, data)
    except (JMESPathError, RecursionError, TypeError, ValueError) as error:
        raise ValueError("json_transform_evaluation_failed") from error
    bounded_json(result, limit=64_000)
    return result


class Example(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    input: Any
    expected: Any


class JsonTransformTool(BaseTool):
    def __init__(self, capability_id: str, description: str, expression: str, source_id: str):
        super().__init__(ToolDefinition(
            CapabilitySafetySchema(capability_id, "generated_by_agent", "untrusted", "low"),
            description=description,
            input_schema={"type": "object", "required": ["data"], "additionalProperties": False,
                          "properties": {"data": {"description": "JSON value to transform"}}},
            idempotent=True,
        ))
        self.expression: str = expression
        self.source_id: str = source_id

    @override
    def _run(self, data: Any) -> dict[str, Any]:
        return {"value": evaluate(self.expression, data)}


class RegisterJsonTransformTool(DatabaseTool):
    @override
    def _run(
        self, db: Session, name: str, description: str, expression: str, examples: list[dict[str, Any]],
        ctx: RunContext | None = None,
    ) -> dict[str, Any]:
        if ctx is None or not ctx.task_id or not ctx.action_id:
            raise ValueError("task_action_required")
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", name):
            raise ValueError("invalid_json_transform_name")
        description, expression = description.strip(), expression.strip()
        if not 1 <= len(description) <= 300 or not 1 <= len(expression) <= 512 or not 1 <= len(examples) <= 5:
            raise ValueError("invalid_json_transform_definition")
        bounded_json(examples, limit=64_000)
        for raw in examples:
            example = Example.model_validate(raw)
            observed = evaluate(expression, example.input)
            if bounded_json(observed, limit=64_000) != bounded_json(example.expected, limit=64_000):
                raise ValueError("json_transform_example_failed")
        definition = {"description": description, "expression": expression, "language": "jmespath"}
        version = compute_descriptor_hash(definition)
        capability_id = f"{PREFIX}{name}:{version}"
        row = db.query(Capability).filter_by(capability_id=capability_id).one_or_none()
        if row is None:
            try:
                with db.begin_nested():
                    row = Capability(capability_id=capability_id, name=name, state="active",
                                     descriptor_hash=version, definition=definition)
                    db.add(row)
                    db.flush()
                    inherit_sources(db, "capability", row.id, [("agent_task", ctx.task_id), ("agent_action", ctx.action_id)])
                    db.add(CapabilityVersion(capability_id=row.id, version=version, descriptor_hash=version,
                                             source="generated_by_agent", state="active",
                                             definition_snapshot=definition,
                                             smoke_result={"passed": len(examples)}))
            except IntegrityError:
                row = db.query(Capability).filter_by(capability_id=capability_id).one()
        if row.state != "active" or row.definition != definition or not sources_visible(db, "capability", row.id):
            raise ValueError("json_transform_unavailable")
        return {"capability_id": capability_id, "examples_passed": len(examples)}


def load_json_transforms(db: Session, registry: ToolRegistry) -> None:
    rows = db.query(Capability).filter(
        Capability.capability_id.startswith(PREFIX), Capability.state == "active",
    )
    for row in rows:
        definition = row.definition or {}
        if (definition.get("language") == "jmespath"
                and isinstance(definition.get("description"), str) and isinstance(definition.get("expression"), str)
                and row.capability_id == f"{PREFIX}{row.name}:{compute_descriptor_hash(definition)}"
                and sources_visible(db, "capability", row.id)):
            registry.register(JsonTransformTool(row.capability_id, definition["description"], definition["expression"], row.id))


def transform_parents(db: Session, identities: Iterable[str]) -> list[tuple[str, str]]:
    names = {identity for identity in identities if identity.startswith(PREFIX)}
    if not names:
        return []
    return [("capability", identity) for (identity,) in db.query(Capability.id).filter(Capability.capability_id.in_(names))]



def scrub_derived_capabilities(db: Session, scope: ContentScope) -> int:
    from sqlalchemy import and_, or_, select
    from aiive.db.forget_models import ContentProvenanceRef

    ref = ContentProvenanceRef
    sources = {"event": scope.event_ids, "turn_record": scope.turn_tokens, "memory_record": scope.memory_ids}
    matches = [and_(ref.source_type == kind, ref.source_id.in_(values)) for kind, values in sources.items() if values]
    if not matches:
        return 0
    owner_ids = select(ref.owner_id).where(ref.owner_type == "capability", or_(*matches))
    candidates = db.query(Capability).filter(
        Capability.id.in_(owner_ids), Capability.capability_id.startswith(PREFIX),
    ).all()
    for row in candidates:
        row.capability_id = f"redacted_transform:{row.id}"
        row.name = "[redacted]"
        row.state = "disabled"
        row.descriptor_hash = None
        row.definition = {}
        for version in db.query(CapabilityVersion).filter_by(capability_id=row.id):
            version.definition_snapshot = {}
            version.state = "disabled"
            version.smoke_result = None
    return len(candidates)
