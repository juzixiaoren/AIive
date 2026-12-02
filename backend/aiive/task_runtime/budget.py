"""UTC accounting windows over the durable, monotonically increasing usage counters."""
from datetime import datetime, timezone

from aiive.db.models import AgentTask

COUNTERS = ("runs", "actions", "model_calls", "tool_failures", "prompt_tokens", "completion_tokens")


def open_window(task: AgentTask, now: datetime) -> None:
    if (task.budgets or {}).get("period") != "day":
        return
    day = now.astimezone(timezone.utc).date().isoformat()
    state = dict(task.task_state or {})
    old = state.get("quota_window") or {}
    if old.get("day") != day:
        usage = task.usage or {}
        baseline = {key: int(usage.get(key, 0)) for key in COUNTERS} if old else {}
        state["quota_window"] = {"day": day, "baseline": baseline}
        task.task_state = state


def consumed(task: AgentTask, counter: str) -> int:
    total = int((task.usage or {}).get(counter, 0))
    baseline = ((task.task_state or {}).get("quota_window") or {}).get("baseline") or {}
    return max(0, total - int(baseline.get(counter, 0))) if (task.budgets or {}).get("period") == "day" else total
