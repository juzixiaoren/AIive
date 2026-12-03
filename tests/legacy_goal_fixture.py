"""Seed the persisted message and question left by a pre-upgrade goal task."""
from aiive.runtime.proactive_message import ProactiveMessageService
from aiive.task_runtime.goal_decision import decision_id_for
from aiive.task_runtime.goal_questions import record_question
from aiive.task_runtime.goal_service import GoalService
from aiive.task_runtime.repository import TaskRepository


def seed_question(db, task_id, step_id, question, trigger_key):
    task = TaskRepository(db).get_task(task_id)
    identity = decision_id_for(task_id, step_id, trigger_key)
    message = ProactiveMessageService(db).post(thread_id=task.thread_id, content=question,
                                               trace_id=identity, dedupe_key=identity)
    GoalService(db).mark_step_waiting_user(task_id, step_id, question)
    qid = record_question(db, task_id=task_id, step_id=step_id, question=question, trigger_key=trigger_key,
                          decision_id=identity, message_event_id=message["event_id"])
    db.commit()
    return {"question_id": qid, "status": "applied"}
