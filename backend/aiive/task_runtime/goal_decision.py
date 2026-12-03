"""Historical identifier for deduplicating deliveries across upgrades."""
import uuid


def decision_id_for(task_id: str, step_id: str, trigger_key: str) -> str:
    """稳定决策标识：task_id + step_id + trigger_key 的确定性派生。"""
    return str(uuid.uuid5(
        uuid.NAMESPACE_URL, f"goal_decision:{task_id}:{step_id}:{trigger_key}",
    ))
