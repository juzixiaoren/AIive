"""Task resource counters and UTC daily windows."""
from datetime import datetime, timezone

from aiive.db.models import AgentTask
from aiive.task_runtime.schemas import TaskBudget

COUNTERS = ("actions", "model_calls", "tool_failures", "prompt_tokens", "completion_tokens")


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


def model_cost(task: AgentTask) -> tuple[float, float]:
    usage = task.usage or {}
    cost = float(usage.get("cost_usd", 0))
    reserved = float(usage.get("cost_reserved_usd", 0))
    # Older Workers included outstanding reservations in cost_usd.
    if usage.get("cost_basis") == "estimated":
        cost = max(0.0, cost - reserved)
    return cost, reserved


def deadline_exceeded(budget: TaskBudget, now: datetime) -> bool:
    if budget.deadline_at is None:
        return False
    try:
        deadline = datetime.fromisoformat(budget.deadline_at.replace("Z", "+00:00"))
    except ValueError:
        return True  # Older stored deadlines were accepted without validation.
    return (deadline if deadline.tzinfo else deadline.replace(tzinfo=timezone.utc)) <= now


def model_budget_issue(task: AgentTask, budget: TaskBudget) -> str | None:
    if budget.max_model_calls is not None and consumed(task, "model_calls") >= budget.max_model_calls:
        return "model_call_budget_exhausted"
    if tokens_remaining(task, budget) == 0:
        return "token_budget_exhausted"
    if budget.max_cost_usd is not None and sum(model_cost(task)) >= budget.max_cost_usd:
        return "cost_budget_exhausted"
    return None


def tokens_remaining(task: AgentTask, budget: TaskBudget) -> int | None:
    if budget.max_total_tokens is None:
        return None
    return max(0, budget.max_total_tokens - consumed(task, "prompt_tokens") - consumed(task, "completion_tokens"))


def change_model_calls(task: AgentTask, delta: int) -> None:
    totals = dict(task.usage or {})
    totals["model_calls"] = int(totals.get("model_calls", 0)) + delta
    task.usage = totals


def record_tokens(task: AgentTask, usage: dict[str, int]) -> None:
    totals = dict(task.usage or {})
    for key in ("prompt_tokens", "completion_tokens", "estimated_token_calls"):
        if key in usage:
            totals[key] = int(totals.get(key, 0)) + usage[key]
    task.usage = totals
