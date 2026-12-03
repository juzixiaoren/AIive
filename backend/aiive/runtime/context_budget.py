"""Global input budget. TokenCounter already includes the safety margin."""
from __future__ import annotations

from dataclasses import dataclass

@dataclass(frozen=True)
class ContextBudget:
    model_context_window: int
    reserved_output_tokens: int

    def __post_init__(self) -> None:
        if not 0 <= self.reserved_output_tokens < self.model_context_window:
            raise ValueError("reserved output must be smaller than the model context window")

    @property
    def hard_input_limit(self) -> int:
        return self.model_context_window - self.reserved_output_tokens

    @classmethod
    def default(cls) -> "ContextBudget":
        """唯一的权威预算入口：全局模型窗口 + 预留输出。"""
        from aiive.config import settings
        return cls(settings.aiive_llm_context_window, settings.aiive_llm_max_output_tokens)
