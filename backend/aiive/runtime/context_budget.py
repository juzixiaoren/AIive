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

    @property
    def worker_compaction_trigger(self) -> int:
        from aiive.config import settings

        return int(self.hard_input_limit * settings.aiive_worker_compaction_ratio)

    @property
    def segment_seal_threshold(self) -> int:
        from aiive.config import settings

        return min(self.hard_input_limit, settings.aiive_segment_seal_token_threshold)

    @classmethod
    def worker(cls) -> "ContextBudget":
        from aiive.config import settings

        return cls(settings.aiive_llm_context_window,
                   settings.aiive_worker_max_output_tokens or settings.aiive_llm_max_output_tokens)

    @classmethod
    def default(cls) -> "ContextBudget":
        """使用全局模型窗口和默认预留输出。"""
        from aiive.config import settings
        return cls(settings.aiive_llm_context_window, settings.aiive_llm_max_output_tokens)
