"""Worker-only Function Calling definitions. Never dispatch or invoke a handler."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import re
from typing import Any

from aiive.core.function_calling import function_definition
from aiive.task_runtime.schemas import ActionProposal, FilePreconditions
from aiive.task_runtime.watch_contract import WATCH_PROPOSAL
from aiive.tools.registry import CapabilitySafetySchema
from aiive.core.function_spec import FunctionSpec, FunctionSpecs


CONTROLS = {
    "task_finish": ("finish", ("summary", "report_status", "risks", "unresolved", "verification_claims")),
    "task_ask_user": ("ask_user", ("question",)),
    "task_watch": ("watch", ("watch",)),
    "task_search_capabilities": ("search_capabilities", ("query", "namespace_ids", "limit")),
    "task_describe_capability": ("describe_capability", ("capability_id",)),
    "task_search_skills": ("search_skills", ("query", "limit")),
    "task_load_skill": ("load_skill", ("skill_id",)),
    "task_unload_skill": ("unload_skill", ("skill_id",)),
    "task_update_plan": ("update_plan", ("plan",)),
    "task_update_handoff": ("update_handoff", ("handoff_update",)),
    "task_request_workspace": ("request_workspace", ("workspace_request", "replace_workspace_id")),
    "task_find_sources": ("find_sources", ("source_kind", "query", "offset")),
    "task_read_history": ("read_history", ("after_sequence",)),
    "task_read_handoff_message": ("read_handoff_message", ("reference_id", "offset")),
}


def proposal_function_name(capability_id: str) -> str:
    # Prefix separates domain controls and capabilities, including MCP long names.
    digest = hashlib.sha256(capability_id.encode()).hexdigest()[:12]
    slug = re.sub(r"[^a-zA-Z0-9_-]", "_", capability_id)[:36]
    return f"propose_{slug}_{digest}"


class WorkerFunctions:
    def __init__(self, tool_view: dict[str, Any]):
        self.registry: FunctionSpecs = FunctionSpecs()
        self.capabilities: dict[str, str] = {}
        self.descriptor_hashes: dict[str, str] = {}
        proposal_schema = ActionProposal.model_json_schema()
        fields = proposal_schema["properties"]

        def referenced_definitions(value: Any) -> dict[str, Any]:
            if isinstance(value, list):
                return {key: definition for item in value for key, definition in referenced_definitions(item).items()}
            if not isinstance(value, dict):
                return {}
            if "$ref" in value:
                key = value["$ref"].rsplit("/", 1)[-1]
                definition = proposal_schema["$defs"][key]
                return {key: definition, **referenced_definitions(definition)}
            return {key: definition for item in value.values() for key, definition in referenced_definitions(item).items()}
        for name, (_, keys) in CONTROLS.items():
            properties = {key: deepcopy(fields[key]) for key in keys}
            required = [key for key in keys if key not in {"report_status", "risks", "unresolved", "namespace_ids", "limit", "verification_claims", "offset", "replace_workspace_id", "after_sequence"}]
            definitions = referenced_definitions(properties)
            description = f"Task control: {CONTROLS[name][0]}. Produce a decision only."
            for key in ("question", "query", "capability_id", "skill_id"):
                if key in properties:
                    properties[key]["minLength"] = 1
            if name == "task_find_sources":
                required = []
                properties["query"].pop("minLength", None)
                description = "Discover visible messages or earlier tasks in the source conversation. Search by keyword or browse by offset. Use the returned IDs with task_read_handoff_message or list_task_files."
            elif name == "task_watch":
                properties["watch"] = WATCH_PROPOSAL.json_schema()
                definitions = properties["watch"].pop("$defs", {})
                description = "Wait for one match, then resume this task. A file watch observes its resolved workspace."
            elif name == "task_search_capabilities":
                description = "Search by goal or exact name and load authorized schemas. Omit namespace_ids to search globally."
            elif name == "task_describe_capability":
                description = "Load or refresh the schema for one authorized capability by its exact ID."
            elif name == "task_search_skills":
                description = "Search available Skills by topic or ID. Returns summaries."
            elif name in {"task_load_skill", "task_unload_skill"}:
                description = "Start or stop including a Skill by ID. Skills provide instructions and recommendations."
            elif name == "task_update_plan":
                description = "Replace the optional working plan with a list of notes, or clear it with an empty list."
            elif name == "task_update_handoff":
                description = "Replace Worker notes with bounded decisions and facts, citing visible source IDs."
            elif name == "task_read_history":
                description = "Read up to six visible events in task history after the given sequence, starting at zero."
            elif name == "task_read_handoff_message":
                description = "Read a visible source conversation or declared handoff message by ID and optional offset."
            elif name == "task_request_workspace":
                description = "Request an authorized workspace. Supply replace_workspace_id to replace a failed unused backend workspace."
            elif name == "task_finish":
                description = "Submit a completed, partial or failed result with Evidence or Artifact IDs for objective criteria or a rationale for agent_judgment criteria."
            schema = {"type": "object", "properties": properties, "required": required, "additionalProperties": False}
            if definitions:
                schema["$defs"] = definitions
            self._register(name, description, schema)
        selected = {}
        for group in ("resident", "available", "loaded"):
            for definition in tool_view.get(group, []):
                if (definition.get("in_scope") is True and definition.get("input_schema") is not None
                        and definition.get("status", "ready") == "ready"):
                    selected[definition["capability_id"]] = definition
        for capability_id, definition in selected.items():
            name = proposal_function_name(capability_id)
            if name in self.capabilities and self.capabilities[name] != capability_id:
                raise RuntimeError("proposal_function_name_collision")
            self.capabilities[name] = capability_id
            self.descriptor_hashes[name] = definition["descriptor_hash"]
            arguments = deepcopy(definition["input_schema"])
            definitions = arguments.pop("$defs", {})
            properties = {"arguments": arguments, **{
                key: deepcopy(fields[key]) for key in ("effects", "summary", "progress_draft", "workspace_id")
            }}
            if (definition.get("writes_external_world") and capability_id not in {"edit_file", "write_file"}
                    and {"path", "source", "file_path"}.intersection(arguments.get("properties", {}))):
                properties["preconditions"] = FilePreconditions.model_json_schema()
            schema = {"type": "object", "additionalProperties": False, "required": ["arguments"],
                      "properties": properties}
            if definitions:
                schema["$defs"] = definitions
            self._register(name, f"Propose {capability_id}: {definition.get('description', '')}. Does not execute the tool.", schema)

    def _register(self, name: str, description: str, schema: dict[str, Any]) -> None:
        self.registry.register(FunctionSpec(
            CapabilitySafetySchema(name, "local_builtin", "trusted", "low"),
            description=description, input_schema=schema,
        ))

    def definitions(self) -> list[dict[str, Any]]:
        definitions = []
        for item in self.registry.catalog():
            registration = self.registry.get(item["capability_id"])
            assert registration is not None
            definitions.append({"type": "function", "function": function_definition(registration)})
        return definitions

    def proposal(self, name: str, arguments: dict[str, Any]) -> ActionProposal:
        if name in self.capabilities:
            return ActionProposal.model_validate({
                **arguments, "decision": "action", "capability_id": self.capabilities[name],
                "descriptor_hash": self.descriptor_hashes[name],
            }, strict=True)
        return ActionProposal.model_validate({"decision": CONTROLS[name][0], **arguments}, strict=True)
