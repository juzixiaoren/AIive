"""确定性 Watcher：观察外部状态、追加事件、唤醒 Task。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from aiive.control.scope import TaskScope
from aiive.core.message_time import as_utc
from aiive.db.models import AgentAction, AgentTask, AgentTaskWatch, DesktopNode, ThreadDesktopBinding
from aiive.task_runtime.repository import TERMINAL_TASK_STATES, TaskRepository, sha256_json, utcnow
from aiive.task_runtime.schemas import TaskStatus
from aiive.task_runtime.watch_contract import WATCH_PROPOSAL, EventWatch, FileWatch, NodeWatch, TimeWatch, parse_instant


if TYPE_CHECKING:
    from aiive.task_runtime.goal_events import GoalEvent


SUPPORTED_WATCHES = frozenset({"time", "file", "node", "promotion"})


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return parse_instant(value, legacy=True)
    except ValueError:
        return None


class WatcherService:
    def __init__(self, db: Session):
        self.db: Session = db
        self.repo: TaskRepository = TaskRepository(db)

    def create_from_proposal(self, task: AgentTask, proposal: dict[str, Any]) -> AgentTaskWatch:
        parsed = WATCH_PROPOSAL.validate_python(proposal, strict=True)
        config = parsed.config.model_dump(exclude_none=True)
        next_check = _parse_time(parsed.next_check_at) or utcnow()
        child_watch = False
        if isinstance(parsed, EventWatch) and parsed.config.task_id:
            if parsed.config.task_id == task.parent_task_id:
                raise ValueError("subagent_cannot_wait_for_parent_completion")
            target = self.repo.get_task(parsed.config.task_id, for_update=True)
            if target is None or target.id == task.id or target.thread_id != task.thread_id:
                raise ValueError("event_watch_target_unavailable")
            if target.parent_task_id and target.parent_task_id != task.id:
                raise ValueError("event_watch_target_unavailable")
            if target.completed_at is not None:
                raise ValueError(f"event_watch_target_already_terminal:{target.status}")
            child_watch = target.parent_task_id == task.id
        if isinstance(parsed, EventWatch) and parsed.config.event_type == "subagent_update":
            if parsed.config.task_id or parsed.config.status:
                raise ValueError("subagent_update_expects_no_filters")
            child_watch = True
        if child_watch:
            watch = self.wait_for_children(task, config)
            if watch is None:
                raise ValueError("no_active_subagents")
            return watch
        if isinstance(parsed, TimeWatch):
            next_check = parse_instant(parsed.config.at)
        if isinstance(parsed, FileWatch):
            config = self._file_config(task, config)
        if isinstance(parsed, NodeWatch):
            node_id = parsed.config.node_id or task.target_node_id
            if not node_id:
                raise ValueError("node_watch_requires_node_id")
            if self.db.get(DesktopNode, node_id) is None:
                raise ValueError("node_watch_unknown_node")
            config["node_id"] = node_id
        watch = AgentTaskWatch(
            task_id=task.id,
            watch_type=parsed.watch_type,
            config=config,
            cursor=self._snapshot(parsed.watch_type, config, task=task),
            status="active",
            next_check_at=None if isinstance(parsed, EventWatch) else next_check,
        )
        self.db.add(watch)
        self.db.flush()
        return watch

    def wait_for_children(self, task: AgentTask, config: dict[str, Any] | None = None) -> AgentTaskWatch | None:
        """Check and subscribe in the same transaction for both explicit waits and finishing parents."""
        from aiive.task_runtime.read_repository import TaskReadRepository
        from aiive.task_runtime.subagents import subagent_progress

        children = subagent_progress(TaskReadRepository(self.db), task, lock=True)
        if any("question_sequence" in child for child in children):
            raise ValueError("subagent_question_pending")
        if all(child["status"] in TERMINAL_TASK_STATES for child in children):
            return None
        watch = AgentTaskWatch(
            task_id=task.id, watch_type="event", config=config or {"event_type": "subagent_update"},
            cursor={"direct_children": True}, status="active", next_check_at=None,
        )
        self.db.add(watch)
        self.db.flush()
        return watch

    def wait_for_promotion(self, task: AgentTask, request_id: str, deadline: datetime) -> None:
        self.db.add(AgentTaskWatch(
            task_id=task.id, watch_type="promotion", status="active",
            config={"request_id": request_id, "deadline": deadline.isoformat()},
            cursor={}, next_check_at=utcnow() + timedelta(seconds=15),
        ))

    def _file_config(self, task: AgentTask, config: dict[str, Any]) -> dict[str, Any]:
        value = str(config.get("path") or "")
        desktop = TaskScope.from_brief(task.task_brief or {})
        capable = desktop.allows_capability("desktop_fs_stat")
        location = config.get("location") or ("desktop" if task.target_node_id else "backend")
        if location == "desktop":
            node_id = task.target_node_id or config.get("node_id")
            if not node_id:
                from aiive.desktop.node_service import desktop_node_service

                binding = self.db.get(ThreadDesktopBinding, task.thread_id)
                node = desktop_node_service.resolve_online_node(self.db, task.thread_id) if not binding else None
                node_id = binding.node_id if binding else node.id if node else None
            if not node_id:
                raise ValueError("desktop_node_or_capability_unavailable")
            if not capable or config.get("node_id", node_id) != node_id:
                raise ValueError("desktop_watch_node_changed")
            return {**config, "location": "desktop", "node_id": node_id}
        path = Path(value).expanduser()
        if not path.is_absolute():
            raise ValueError("watch_path_requires_absolute_backend_path")
        return {**config, "location": "backend", "path": str(path.resolve())}

    def _desktop_snapshot(self, task: AgentTask, config: dict[str, Any]) -> dict[str, Any]:
        import uuid

        from aiive.control.capability_broker import CapabilityBroker
        from aiive.desktop.connection_manager import DesktopDispatchError, desktop_connection_manager
        from aiive.worker.job_source_guard import task_sources_visible

        node_id = config["node_id"]
        if not task_sources_visible(self.db, task.id):
            raise ValueError("watch_source_unavailable")
        if not desktop_connection_manager.is_connected(node_id):
            return {"unavailable": True}
        params = {"path": config["path"]}
        prepared = CapabilityBroker(self.db).prepare(task, "desktop_fs_stat", params)
        if prepared.decision.outcome != "allow" or prepared.registration is None:
            raise ValueError(prepared.decision.reason)
        if prepared.registration.executor_node_id != node_id:
            raise ValueError("desktop_watch_node_changed")
        identity = str(uuid.uuid4())
        try:
            result = desktop_connection_manager.dispatch_action_sync(
                node_id=node_id, task_id=task.id, run_id=task.current_run_id or task.id,
                action_id=identity, idempotency_key=identity, arguments_hash=sha256_json(params),
                capability_id="desktop_fs_stat", params=params, preconditions={},
                scope=TaskScope.from_brief(task.task_brief or {}).as_envelope(), fencing_token=identity, timeout_seconds=8,
            )
        except DesktopDispatchError:
            return {"unavailable": True}
        if not result["ok"]:
            if str(result.get("error", "")).startswith("ENOENT:"):
                return {"exists": False}
            raise ValueError("desktop_watch_stat_failed")
        data = result["result"]
        if data.get("exists") is False:
            return {"exists": False}
        return {"exists": True, "modified_at": data["modified_at"], "size": data["size"],
                **{key: data[key] for key in ("mtime_ns", "file_id") if key in data}}

    def deliver_event(self, event: GoalEvent) -> int:
        from aiive.task_runtime.read_repository import inherit_sources
        from aiive.task_runtime.goal_events import SUBAGENT_QUESTION, TASK_CANCELLED, TASK_COMPLETED
        from aiive.worker.job_source_guard import task_sources_visible

        # A parent waiting for its child's completion also needs to handle questions and cancellation.
        child_update = event.source == "subagent" and event.event_type in {
            SUBAGENT_QUESTION, TASK_CANCELLED, TASK_COMPLETED,
        }
        event_types = {event.event_type, TASK_COMPLETED} if child_update else {event.event_type}
        if child_update:
            event_types.add("subagent_update")
        watches = self.db.query(AgentTaskWatch).join(AgentTask).filter(
            AgentTaskWatch.watch_type == "event",
            or_(AgentTaskWatch.status == "active", (
                (AgentTaskWatch.status == "paused")
                & AgentTaskWatch.cursor["paused_by_input_at"].as_string().is_not(None)
            )),
            AgentTaskWatch.config["event_type"].as_string().in_(event_types),
            AgentTaskWatch.created_at <= event.occurred_at,
        )
        if event.thread_id:
            watches = watches.filter(AgentTask.thread_id == event.thread_id)
        if event.source == "subagent":
            watches = watches.filter(AgentTaskWatch.task_id == event.payload.get("parent_task_id"))
        delivered = 0
        identities = watches.with_entities(AgentTaskWatch.task_id, AgentTaskWatch.id).order_by(AgentTaskWatch.task_id).all()
        for task_id, watch_id in identities:
            task = self.repo.get_task(task_id, for_update=True)
            watch = self.db.query(AgentTaskWatch).filter_by(id=watch_id).populate_existing().with_for_update().one_or_none()
            if watch is None:
                continue
            if watch.status != "active":
                paused_at = _parse_time((watch.cursor or {}).get("paused_by_input_at"))
                if watch.status != "paused" or paused_at is None or as_utc(event.occurred_at) > paused_at:
                    continue
            if task is None or task.status in TERMINAL_TASK_STATES:
                # 任务已终结或来源不可见：监听不再有意义，直接结束，不产生唤醒。
                watch.status = "completed"
                continue
            source = event.payload.get("task_id")
            if child_update:
                # A question from B interrupts a wait for A. Completion of B
                # only satisfies an explicit wait for B or for any child.
                if (watch.config.get("task_id") != source
                        and watch.config.get("event_type") != "subagent_update"
                        and not (event.event_type == SUBAGENT_QUESTION and (watch.cursor or {}).get("direct_children"))):
                    continue
            elif watch.config.get("task_id") and watch.config["task_id"] != source:
                continue
            if not child_update and watch.config.get("status") and watch.config["status"] != event.payload.get("status"):
                continue
            if event.event_type == SUBAGENT_QUESTION:
                from aiive.task_runtime.read_repository import TaskReadRepository
                from aiive.task_runtime.subagents import pending_question

                child = self.repo.get_task(source) if source else None
                if child is None or child.parent_task_id != task.id:
                    continue
                question = pending_question(TaskReadRepository(self.db), child)
                if question is None or question.sequence != event.payload.get("question_sequence"):
                    continue
            parents = []
            if event.event_type in {TASK_CANCELLED, TASK_COMPLETED, SUBAGENT_QUESTION}:
                if not source or source == task.id or not task_sources_visible(self.db, source):
                    continue
                parents = [("agent_task", source), ("goal_plan", source)]
            # Copy only the type and source identity. External event bodies may contain private data.
            inherit_sources(self.db, "agent_task", task.id, parents)
            status = event.payload.get("status")
            # 事件先落库再决定是否唤醒：与并发 send_input / 正在执行的 Run 竞争时唤醒不丢失，
            # 任务回到模型时会读到这条触发记录。
            self.repo.append_event(task.id, "watch_triggered", {
                "watch_id": watch.id, "event_type": event.event_type, "source_task_id": source,
                "source_status": status if status in ("succeeded", "failed", "partial", "cancelled") else None,
                "domain_event_id": event.event_id, "occurred_at": event.occurred_at.isoformat(),
                **({"subagent_id": source, "instruction": "用 task_get_subagent 读取问题或最终结果。"}
                   if child_update else {}),
            })
            watch.status = "completed"
            if task.status in {
                TaskStatus.BLOCKED_USER.value, TaskStatus.BLOCKED_NODE.value,
            }:
                task.wake_at = None
                self.repo.transition_task(task, TaskStatus.QUEUED.value)
                self.repo.enqueue_run(task, trigger="watch_triggered")
                self.repo.checkpoint(task.id, reason="event_received")
            delivered += 1
        return delivered

    def poll_due(self, *, now: datetime | None = None, limit: int = 100) -> int:
        now = now or utcnow()
        watches = self.db.query(AgentTaskWatch.task_id, AgentTaskWatch.id).filter(
            AgentTaskWatch.status == "active",
            AgentTaskWatch.next_check_at <= now,
        ).order_by(AgentTaskWatch.next_check_at.asc()).limit(limit).all()
        triggered = 0
        for task_id, watch_id in sorted(watches):
            owner_task = self.repo.get_task(task_id, for_update=True)
            watch = self.db.query(AgentTaskWatch).filter(
                AgentTaskWatch.id == watch_id, AgentTaskWatch.status == "active", AgentTaskWatch.next_check_at <= now,
            ).with_for_update().one_or_none()
            if watch is None:
                continue
            if owner_task is None:
                watch.status = "completed"
                continue
            watch.last_checked_at = now
            config = watch.config or {}
            try:
                interval = int(config.get("interval_seconds", 30))
                if not 5 <= interval <= 3600:
                    raise ValueError("watch_invalid_interval")
                if watch.watch_type == "time" and _parse_time(config.get("at")) is None:
                    raise ValueError("watch_invalid_at")
                owner = None
                if watch.watch_type == "file":
                    if config.get("condition", "changed") not in {"changed", "exists", "missing"}:
                        raise ValueError("watch_invalid_file_condition")
                    owner = owner_task
                    config = self._file_config(owner, config)
                if watch.watch_type == "node" and config.get("status", "online") not in {"online", "offline"}:
                    raise ValueError("watch_invalid_node_status")
                current = self._snapshot(watch.watch_type, config, task=owner)
                if current.get("unavailable"):
                    watch.next_check_at = now + timedelta(seconds=interval)
                    continue
                if (watch.cursor or {}).get("unavailable") and config.get("condition") == "changed":
                    watch.cursor = current
                    watch.next_check_at = now + timedelta(seconds=interval)
                    continue
                if watch.watch_type not in SUPPORTED_WATCHES or current.get("status") == "missing":
                    raise ValueError("watch_target_unavailable")
            except (ValueError, TypeError, OSError, RuntimeError) as error:
                self._fail(watch, str(error))
                continue
            if self._triggered(watch, current, now):
                watch.status = "completed"
                watch.cursor = current
                task = owner_task
                if task.status not in {
                    TaskStatus.SUCCEEDED.value, TaskStatus.PARTIAL.value,
                    TaskStatus.FAILED.value, TaskStatus.CANCELLED.value,
                }:
                    self.repo.append_event(
                        task.id, "watch_triggered",
                        {"watch_id": watch.id, "watch_type": watch.watch_type, "snapshot": current},
                    )
                    config = watch.config or {}
                    if not config.get("notify_only") and task.status in {
                        TaskStatus.BLOCKED_USER.value, TaskStatus.BLOCKED_NODE.value,
                    }:
                        task.wake_at = None
                        self.repo.transition_task(task, TaskStatus.QUEUED.value)
                        self.repo.enqueue_run(task, trigger="watch_triggered")
                    self.repo.checkpoint(task.id, reason="watch_triggered")
                triggered += 1
            else:
                watch.cursor = current
                watch.next_check_at = now + timedelta(seconds=interval)
        self.db.flush()
        return triggered

    def _fail(self, watch: AgentTaskWatch, reason: str) -> None:
        watch.status = "completed"
        watch.cursor = {"error": reason[:240]}
        task = self.repo.get_task(watch.task_id, for_update=True)
        if task is None or task.status not in {TaskStatus.BLOCKED_USER.value, TaskStatus.BLOCKED_NODE.value}:
            return
        self.repo.append_event(task.id, "watch_failed", {
            "watch_id": watch.id, "watch_type": watch.watch_type, "reason": reason[:240],
        }, visibility="conversation")
        task.wake_at = None
        self.repo.transition_task(task, TaskStatus.QUEUED.value)
        self.repo.enqueue_run(task, trigger="watch_failed")
        self.repo.checkpoint(task.id, reason="watch_failed")

    def wake_node_tasks(self, node_id: str) -> int:
        """NodeOnline 事件直接恢复显式/绑定任务；无需等待 LLM 或轮询。"""
        bound_threads = [row[0] for row in self.db.query(ThreadDesktopBinding.thread_id).filter(
            ThreadDesktopBinding.node_id == node_id,
        ).all()]
        now = utcnow()
        online_count = self.db.query(DesktopNode).filter(
            DesktopNode.status == "online",
            DesktopNode.lease_expires_at.is_not(None),
            DesktopNode.lease_expires_at > now,
        ).count()
        routing = [
            AgentTask.target_node_id == node_id,
            self.db.query(AgentAction.id).filter(
                AgentAction.task_id == AgentTask.id, AgentAction.target_node_id == node_id,
                AgentAction.status == "ready",
            ).exists(),
        ]
        if bound_threads:
            from sqlalchemy import and_
            routing.append(and_(AgentTask.target_node_id.is_(None), AgentTask.thread_id.in_(bound_threads)))
        if online_count == 1:
            routing.append(AgentTask.target_node_id.is_(None))
        tasks = self.db.query(AgentTask).filter(
            AgentTask.status == TaskStatus.BLOCKED_NODE.value,
            or_(*routing),
        ).with_for_update(skip_locked=True).all()
        for task in tasks:
            self.repo.transition_task(task, TaskStatus.QUEUED.value)
            self.repo.append_event(
                task.id, "node_online", {"node_id": node_id}, visibility="conversation",
            )
            self.repo.enqueue_run(task, trigger="node_online")
            self.repo.checkpoint(task.id, reason="node_online")
        return len(tasks)

    def _snapshot(self, watch_type: str, config: dict[str, Any], *, task: AgentTask | None = None) -> dict[str, Any]:
        if watch_type == "time":
            return {"now": utcnow().isoformat(), "at": config.get("at")}
        if watch_type == "file":
            if config.get("location") == "desktop" and task is not None:
                return self._desktop_snapshot(task, config)
            path = Path(str(config.get("path") or "")).expanduser()
            try:
                stat = path.stat()
                return {"exists": True, "mtime_ns": stat.st_mtime_ns, "size": stat.st_size}
            except (FileNotFoundError, NotADirectoryError):
                return {"exists": False}
        if watch_type == "node":
            node = self.db.get(DesktopNode, config.get("node_id"))
            lease = node.lease_expires_at if node else None
            if lease is not None and lease.tzinfo is None:
                lease = lease.replace(tzinfo=timezone.utc)
            status = "online" if node and node.status == "online" and lease is not None and lease > utcnow() else "offline"
            return {
                "status": status if node else "missing",
                "lease_expires_at": node.lease_expires_at.isoformat() if node and node.lease_expires_at else None,
            }
        if watch_type == "promotion":
            from aiive.supervisor.promotion_status import promotion_status

            return {"status": promotion_status(str(config.get("request_id") or ""))}
        return {}

    @staticmethod
    def _triggered(watch: AgentTaskWatch, current: dict[str, Any], now: datetime) -> bool:
        config = watch.config or {}
        if watch.watch_type == "time":
            target = _parse_time(config.get("at"))
            return target is not None and now >= target
        if watch.watch_type == "file":
            condition = str(config.get("condition") or "changed")
            previous = watch.cursor or {}
            if condition == "exists":
                return bool(current.get("exists"))
            if condition == "missing":
                return not bool(current.get("exists"))
            return current != previous
        if watch.watch_type == "node":
            expected = str(config.get("status") or "online")
            return current.get("status") == expected
        if watch.watch_type == "promotion":
            deadline = _parse_time(config.get("deadline"))
            return current.get("status") not in {"requested", "observing"} or deadline is None or now >= deadline
        return False
