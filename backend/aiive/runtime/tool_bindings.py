"""Shared capacity policy for already-authorized tools. Scope and persistence belong to the caller."""
from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, Literal

from aiive.config import settings
from aiive.core.function_calling import function_definition, model_function_name
from aiive.runtime.token_counter import LiteLLMTokenCounter
from aiive.tools.base import BaseTool


def wire_definition(tool: BaseTool) -> dict[str, Any]:
    return {"type": "function", "function": {
        **function_definition(tool), "name": model_function_name(tool.safety.capability_id),
    }}


def search_bindings(ranked: list[str], visible: Collection[str]) -> list[str]:
    """Offer the best hit immediately. Repeating a search never loads its runners-up."""
    return [key for index, key in enumerate(ranked) if index == 0 or key in visible]


def _schema_tokens(tool: BaseTool) -> int:
    # The full model request gets one safety margin, not a minimum margin per tool.
    return LiteLLMTokenCounter.count_text(json.dumps(wire_definition(tool), ensure_ascii=False), padded=False)


@dataclass
class BindingChanges:
    loaded: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)
    released: list[str] = field(default_factory=list)


@dataclass
class DynamicTools:
    """Ordered definitions live for a chat turn or a persistent task, independent of search history."""

    fixed_count: int
    input_limit: int
    active: dict[str, BaseTool] = field(default_factory=dict)
    used: list[str] = field(default_factory=list)

    def touch(self, key: str) -> None:
        if key in self.active:
            self.used = [k for k in self.used if k != key] + [key]

    def activate(
        self, candidates: dict[str, BaseTool], *, mode: Literal["search", "describe", "call"] = "search",
    ) -> BindingChanges:
        """Only an explicit request for one definition may replace others, and must report them."""
        changes = BindingChanges()
        slots = settings.aiive_llm_max_tools - self.fixed_count
        budget = int(self.input_limit * settings.aiive_tool_budget_ratio)
        sizes: dict[str, int] | None = None
        for key, tool in candidates.items():
            if key not in self.active:
                if sizes is None:
                    sizes = {k: _schema_tokens(t) for k, t in self.active.items()}
                size = _schema_tokens(tool)
                if slots <= 0 or size >= self.input_limit:
                    changes.deferred.append(key)
                    continue
                if mode == "describe":
                    # One explicit schema may exceed the soft limit. The full request still has to fit.
                    victims = [k for k in self.active if k not in self.used] + self.used
                    for victim in victims:
                        if len(self.active) < slots and sum(sizes.values()) + size <= budget:
                            break
                        del self.active[victim], sizes[victim]
                        if victim in self.used:
                            self.used.remove(victim)
                        changes.released.append(victim)
                elif len(self.active) >= slots or sum(sizes.values()) + size > budget:
                    changes.deferred.append(key)
                    continue
                sizes[key] = size
                self.active[key] = tool
            if mode != "search":
                self.touch(key)
            changes.loaded.append(key)
        return changes
