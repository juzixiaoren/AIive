"""Persistent Task Runtime：每次 wake 创建 AgentRun，并推进“模型对话 + 工具执行”循环。

模型以原生工具调用工作：稳定前缀 + 持久化对话 + 本轮绑定的工具定义。每次响应先和
对应的 AgentAction 在同一事务落库，提交后才开始执行；工具结果作为 Tool 消息回到对话。
"""
from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from langchain_core.messages import ToolMessage
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from aiive.control.approval_service import TaskApprovalService
from aiive.control.capability_broker import CapabilityBroker, PreparedCapability
from aiive.control.task_policy import ActionPolicyDecision
from aiive.control.tool_trust import ToolTrustPolicy
from aiive.core.function_calling import correction_allowed, function_name_hint, output_truncated
from aiive.core.llm_client import LLMClientError
from aiive.core.message_time import as_utc
from aiive.db.models import (
    AgentAction, AgentRun, AgentTask, AgentTaskEvent, AgentTaskWatch, TaskArtifact, TaskEvidence,
)
from aiive.runtime.agent_core import AGENT_GRAPH_CONFIG, compile_agent
from aiive.task_runtime.agent_executor import AgentDecision, DurableCycleState, TaskAgentExecutor
from aiive.task_runtime.context_engine import bounded_value
from aiive.selfdev import development as dev_checkout
from aiive.project_paths import task_checkout
from aiive.task_runtime import development_workspace as workspaces
from aiive.tools.page_limits import (
    HANDOFF_MESSAGE_PAGE_CHARS, HISTORY_PREVIEW_CHARS, WORKER_CONTEXT_PAGE_CHARS, WORKER_EVENT_CHARS,
)
from aiive.task_runtime.conversation import (
    ConversationStore,
    pending_calls,
    tool_error,
    tool_result,
    unique_call_ids,
)
from aiive.task_runtime.control_failures import control_error, exception_receipt
from aiive.task_runtime.control_tools import CONTROL_NAMES, TERMINAL_CONTROLS, ControlRegistry
from aiive.task_runtime.errors import ContextCapacityError, TaskNotRunnableError
from aiive.task_runtime.evidence import EvidenceStore, model_observation
from aiive.task_runtime.repository import TaskRepository, sha256_json, utcnow
from aiive.task_runtime.schemas import ControlDecision, ActionStatus, RunStatus, TaskReport, TaskStatus
from aiive.runtime.tool_bindings import search_bindings, wire_definition
from aiive.task_runtime.tool_injection import (
    activate_tools, bound_capabilities, discovery_state, merge_state, normalize_query, record_search,
    worker_tool_name,
)
from aiive.task_runtime.usage import record_control_call, record_control_rejection, record_tokens
from aiive.tools.base import outcome_is_unknown
from aiive.tools.registry import ToolRegistry
from aiive.tools.tool_validation import validate_tool_params

logger = logging.getLogger(__name__)

SETTLED_ACTION_STATES = frozenset({
    ActionStatus.SUCCEEDED.value, ActionStatus.FAILED.value,
    ActionStatus.CANCELLED.value, ActionStatus.INVALIDATED.value,
})
# 需要进入对话的外部信号：用户补充、监听触发、审批被拒、恢复等。
INSTRUCTION_EVENTS = ("user_input_received", "parent_input_received")
SIGNAL_EVENT_TYPES = (
    *INSTRUCTION_EVENTS, "watch_triggered", "watch_failed", "approval_denied",
    "task_recovered", "task_resumed", "action_invalidated", "legacy_trigger_received",
)
SIGNAL_CURSOR_KEY = "delivered_signal_sequence"
NO_TOOL_CALL_NOTE = (
    "你没有调用任何工具。请通过工具继续推进任务：读取或修改文件、执行命令，"
    "或用 task_finish 提交结果 / task_ask_user 向用户提问 / task_watch 等待事件。"
)
# 单个 Run 内的模型轮数上限；用完后 checkpoint 并以新 Run 继续。
MAX_RUN_WORK_CYCLES = 8


def derived_preconditions(arguments: dict[str, Any], *, local: bool, destructive: bool) -> dict[str, Any]:
    """为审批中的本地破坏性文件操作冻结 TOCTOU 前置条件（远程节点由 Node 侧重验）。

    原生工具调用不向模型暴露 preconditions；服务端按工具类型推导，避免审批后目标被调包。
    """
    if not local or not destructive:
        return {}
    from pathlib import Path

    path = next((arguments[key] for key in ("path", "target", "source")
                 if isinstance(arguments.get(key), str) and arguments[key]), None)
    if path is None:
        return {}
    target = Path(path).expanduser()
    try:
        if not target.exists():
            return {"exists": False}
        info = target.stat()
        preconditions: dict[str, Any] = {"exists": True, "mtime_ns": info.st_mtime_ns, "size": info.st_size}
        if target.is_file():
            preconditions["sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
        return preconditions
    except OSError:
        return {}


def action_outcome(result: dict[str, Any]) -> str:
    """把工具执行 payload 映射为 Action 终态语义。

    成功 / 确定性失败 / 已确认取消 / 外部副作用未知必须互斥，未确认的结果
    一律优先判为 unknown，不能被降级成成功或普通失败。
    """
    if outcome_is_unknown(result):
        return "unknown"
    if result.get("ok"):
        return "succeeded"
    error_type = str(result.get("error_type") or "")
    if error_type == "cancelled":
        return "cancelled"
    if error_type.startswith("precondition_"):
        return "invalidated"
    return "failed"


class PersistentTaskRuntime:
    def __init__(
        self,
        db: Session,
        *,
        agent_executor: TaskAgentExecutor | None = None,
        evidence_store: EvidenceStore | None = None,
    ) -> None:
        self.db: Session = db
        self.repo: TaskRepository = TaskRepository(db)
        self.agent: TaskAgentExecutor = agent_executor or TaskAgentExecutor(db)
        self.evidence: EvidenceStore = evidence_store or EvidenceStore()
        self.controls: ControlRegistry = ControlRegistry()
        self.active_run_id: str | None = None
        self.writer: workspaces.DevelopmentRun = workspaces.DevelopmentRun()

    # ------------------------------------------------------------------ 入口
    def run(self, task_id: str, *, trigger: str = "dispatch") -> dict[str, Any]:
        try:
            return self._run(task_id, trigger)
        finally:
            self.writer.close()

    def _open_checkout(self, task: AgentTask, run: AgentRun) -> dict[str, Any] | None:
        try:
            self.writer.open(task)
            if "development_wait" in (task.task_state or {}):
                task.task_state = {k: v for k, v in task.task_state.items() if k != "development_wait"}
        except workspaces.CheckoutUnavailable as error:
            if not error.retry:
                return self._pause(task, run, str(error))
            from aiive.task_runtime.worktree import GIT_TIMEOUT_SECONDS

            retry_at = utcnow() + timedelta(seconds=GIT_TIMEOUT_SECONDS)
            task.task_state = {**(task.task_state or {}), "development_wait": str(error)}
            self.repo.finish_run(run, summary={"waiting": str(error)}, token_usage=run.token_usage, model=run.model)
            self.repo.transition_task(task, TaskStatus.QUEUED.value, event_type="development_workspace_wait",
                                      event_payload={"reason": str(error), "retry_at": retry_at.isoformat()})
            self.repo.enqueue_run(task, trigger="development_workspace", available_at=retry_at)
            self.repo.checkpoint(task.id, reason="development_workspace_wait")
            self.db.commit()
            return {"status": task.status, "task_id": task.id, "waiting": str(error)}
        return None

    def _run(self, task_id: str, trigger: str) -> dict[str, Any]:
        candidate = self.repo.get_task(task_id, for_update=True)
        pending_report = ((candidate.task_state or {}).get("pending_report")
                          if candidate is not None else None)
        task, run = self.repo.start_run(task_id, trigger="report" if pending_report else trigger)
        self.active_run_id = run.id
        self.db.commit()
        unknown = self.db.query(AgentAction.id).filter_by(task_id=task.id, status=ActionStatus.UNKNOWN.value).first()
        if unknown:
            self.repo.transition_task(task, TaskStatus.RECONCILING.value, event_type="task_reconciling",
                                      event_payload={"action_id": unknown[0]}, visibility="conversation")
            self.repo.finish_run(run, summary={"blocked": "reconciliation", "action_id": unknown[0]})
            self.repo.checkpoint(task.id, reason="execution_unknown", pending_action_refs=[unknown[0]])
            self.db.commit()
            return {"status": task.status, "task_id": task.id, "action_id": unknown[0]}
        if (task.task_state or {}).get("resume_requirements"):
            self.repo.transition_task(task, TaskStatus.BLOCKED_USER.value, event_type="migration_confirmation_required")
            self.repo.finish_run(run, summary={"blocked": "migration_confirmation_required"})
            self.repo.checkpoint(task.id, reason="migration_confirmation_required")
            self.db.commit()
            return {"task_id": task.id, "status": task.status}
        from aiive.worker.outbox_execution_auth import require_execution_authorization
        from aiive.worker.job_source_guard import task_sources_visible

        require_execution_authorization()
        if not task_sources_visible(self.db, task.id):
            return self._complete(task, run, status="partial", summary="任务来源已被遗忘，停止执行。",
                                  unresolved=["forget_source_blocked"])
        if (task.task_state or {}).get("execution_pause"):
            task.task_state = {k: v for k, v in task.task_state.items() if k != "execution_pause"}
            task.wake_at = None
        locked = self.repo.get_task(task.id, for_update=True)
        if locked is None or locked.current_run_id != run.id or locked.status != TaskStatus.RUNNING.value:
            raise TaskNotRunnableError("run_owner_changed")
        self.db.commit()

        initial = (task.task_brief or {}).get("initial_input") or {}
        declared = (initial.get("selfdev") or initial.get("publish_pr_requested")) and not (
            (task.task_brief or {}).get("scope") or {}
        ).get("read_only")
        if task_checkout(task) or (workspaces.managed(task) and (declared or (task.task_state or {}).get("checkout_requested"))):
            if wait := self._open_checkout(task, run):
                return wait
            self.db.commit()
        if pending_report is not None:
            return self._finish_report(task, run, pending_report, recovering=True)

        correction_failures = int((task.task_state or {}).get("validation_failures", 0))
        cycles = 0
        last_model: str | None = None
        run_tokens: dict[str, int] = {}

        def cancelled() -> dict[str, Any] | None:
            self.db.refresh(task)
            if task.status != TaskStatus.CANCELLED.value:
                return None
            self.repo.finish_run(run, status=RunStatus.INTERRUPTED.value, error="task_cancelled",
                                 token_usage=run.token_usage, model=run.model)
            self.db.commit()
            return {"status": task.status, "task_id": task.id}

        def source_lost() -> dict[str, Any] | None:
            require_execution_authorization()
            if task_sources_visible(self.db, task.id):
                return None
            return self._complete(task, run, status="partial", summary="任务来源已被遗忘，停止执行。",
                                  unresolved=["forget_source_blocked"])

        def prepare(state: DurableCycleState) -> dict[str, Any]:
            nonlocal ready
            # tools 节点固定回到 prepare；已产生的终态直接结束，不能在已结束的 Run 上再调用模型。
            if state.get("outcome") is not None:
                return {"next_node": "end"}
            if (outcome := source_lost()) is not None:
                return {"next_node": "end", "outcome": outcome}
            if (outcome := cancelled()) is not None:
                return {"next_node": "end", "outcome": outcome}
            ready = self.repo.ready_action(task.id)
            if cycles >= MAX_RUN_WORK_CYCLES:
                return {"next_node": "end"}
            return {"next_node": "tools" if ready is not None else "assistant"}

        def assistant(_: DurableCycleState) -> dict[str, Any]:
            nonlocal decision, last_model, run_tokens, correction_failures, cycles
            self.repo.renew_run(run, lease_seconds=180)
            self.db.commit()
            ready_for_model = self._sync_conversation(task)
            if not ready_for_model:
                # 对话里还有未结算的工具调用：先回到执行节点，不调用模型。
                return {"next_node": "continue"}
            state = task.task_state or {}
            if not state.get("development_started"):
                from aiive.project_paths import source_root

                initial = (task.task_brief or {}).get("initial_input") or {}
                paths = state.get("project_guidance_paths") or []
                development = any(initial.get(key) for key in (
                    "selfdev", "publish_pr_requested", "promote_requested", "rollback_requested",
                ))
                workspace = task_checkout(task)
                if workspace or development or str(source_root() / "AGENTS.md") in paths:
                    from aiive.task_runtime.project_guidance import remember_project_paths

                    if "development_baseline" not in state:
                        task.task_state = {**state, "development_baseline": dev_checkout.development_baseline()}
                    dev_checkout.refresh_main()
                    remember_project_paths(task, [workspace.get("path") or str(source_root())])
                    task.task_state = {**(task.task_state or {}), "development_started": True}
            _broker, available, execution = self._registries(task)
            definitions = self._definitions(task, execution)
            descriptors = {tool.safety.capability_id: tool.safety.descriptor_hash for tool in execution.registrations()}
            names = {worker_tool_name(capability_id): capability_id for capability_id in descriptors}
            try:
                decision = self.agent.decide(task, definitions, execution=execution, available=available)
            except ContextCapacityError as error:
                return {"next_node": "end", "outcome": self._context_capacity_end(task, run, str(error))}
            except LLMClientError as error:
                if error.code == "llm_context_window_exceeded":
                    return {"next_node": "end", "outcome": self._context_capacity_end(task, run, error.code)}
                if error.code not in {"llm_rate_limited", "llm_quota_exhausted"}:
                    raise
                wake = (utcnow() + timedelta(seconds=error.retry_after_seconds)
                        if error.retry_after_seconds is not None else None)
                return {"next_node": "end", "outcome": self._pause(task, run, error.code, wake=wake)}
            self.repo.renew_run(run, lease_seconds=180)
            last_model = decision.model
            run_tokens = self._merge_usage(run_tokens, decision.token_usage)
            record_tokens(task, decision.token_usage)
            run.token_usage = run_tokens
            run.model = last_model
            cycles += 1
            self.db.commit()
            if (outcome := source_lost()) is not None:
                return {"next_node": "end", "outcome": outcome}
            if (outcome := cancelled()) is not None:
                return {"next_node": "end", "outcome": outcome}
            # Each run starts a fresh record. Later decisions inherit the last
            # selection until it changes, including a transition to no experience.
            uses = decision.input_snapshot.get("experience_uses", [])
            if uses != run.input_snapshot.get("experience_uses", []):
                self.repo.append_event(task.id, "experience_used", {"uses": uses},
                                       run_id=run.id, visibility="internal")
            recovery = {k: run.input_snapshot[k] for k in ("checkpoint_id", "after_event_sequence") if k in run.input_snapshot}
            run.input_snapshot = {**recovery, **decision.input_snapshot, "prompt_refs": decision.prompt_refs}
            self.db.commit()
            bound_names = [item["function"]["name"] for item in definitions]
            # Keep namespaced aliases ahead of familiar controls in bounded retry hints.
            bound_names.sort(key=lambda name: names.get(name, name) == name)
            outcome = self._apply_decision(task, run, decision, correction_failures, descriptors, names, bound_names)
            if isinstance(outcome, int):
                correction_failures = outcome
                return {"next_node": "continue"}
            if outcome is not None:
                return {"next_node": "end", "outcome": outcome}
            return {"next_node": "continue"}

        def validate(_: DurableCycleState) -> dict[str, Any]:
            nonlocal ready
            ready = self.repo.ready_action(task.id)
            if ready is None and pending_calls(ConversationStore(self.repo, task).load()):
                # 有调用没有结果也没有可执行的 Action：交给恢复流程收敛。
                raise TaskNotRunnableError("tool_calls_pending_without_action")
            return {"next_node": "tools" if ready is not None else "assistant"}

        def dispatch(_: DurableCycleState) -> dict[str, Any]:
            if ready is None:
                return {"next_node": "prepare"}
            outcome = self._dispatch_ready(task, run, ready, token_usage=run_tokens, model=last_model)
            if isinstance(outcome, dict):
                return {"next_node": "end", "outcome": outcome}
            if outcome in {"blocked", "terminal"}:
                return {"next_node": "end", "outcome": {"status": task.status, "task_id": task.id, "action_id": ready.id}}
            return {"next_node": "prepare"}

        ready: AgentAction | None = None
        decision: AgentDecision

        graph = compile_agent(
            DurableCycleState, prepare=prepare, assistant=assistant,
            authorize=lambda state: "finalize" if state["next_node"] == "end" else state["next_node"],
            validate=validate, after_validation=lambda state: {
                "assistant": "assistant", "end": "validation_abort", "tools": "tools",
            }[state["next_node"]], tools=dispatch, abort=lambda _: {}, confirm=lambda _: {},
        )
        result = graph.invoke({"next_node": "prepare"}, config=AGENT_GRAPH_CONFIG)
        if result.get("outcome") is not None:
            return result["outcome"]

        # 单 Run 的推理/执行步数用完，checkpoint 后以新 Run 继续；对话原样延续。
        self.db.refresh(task)
        if task.status == TaskStatus.CANCELLED.value:
            # 已取消的任务不回到 QUEUED，也不再创建新 Run。
            self.repo.finish_run(run, status=RunStatus.INTERRUPTED.value, error="task_cancelled",
                                 token_usage=run.token_usage, model=run.model)
            self.db.commit()
            return {"status": task.status, "task_id": task.id}
        self.repo.finish_run(run, summary={"continued": True}, token_usage=run.token_usage, model=run.model)
        self.repo.transition_task(task, TaskStatus.QUEUED.value)
        self.repo.checkpoint(task.id, reason="run_work_cycle_limit")
        self.repo.enqueue_run(task, trigger="continue")
        self.db.commit()
        return {"status": task.status, "task_id": task.id, "continued": True}

    # ------------------------------------------------------------------ 绑定与同步
    def _registries(self, task: AgentTask) -> tuple[CapabilityBroker, ToolRegistry, ToolRegistry]:
        broker = CapabilityBroker(self.db)
        available = broker.available_registry(task).snapshot()
        return broker, available, broker.registry_for(task, available=available)

    def _definitions(self, task: AgentTask, execution: ToolRegistry) -> list[dict[str, Any]]:
        """本轮绑定给模型的工具：控制调用 + 常驻能力 + 已加载定义（原生 Schema）。"""
        return [
            *self.controls.definitions(),
            *(wire_definition(tool) for tool in bound_capabilities(execution, discovery_state(task.task_state))),
        ]

    def _sync_conversation(self, task: AgentTask) -> bool:
        """让对话与权威状态对齐。返回 False 表示还有待执行的工具调用，暂不调用模型。"""
        store = ConversationStore(self.repo, task)
        rows = store.events()
        if not rows:
            self._bootstrap(task, store)
        # Bootstrapping adds only human messages. Reuse the visible rows instead
        # of loading the entire active conversation twice to pair tool calls.
        pending = pending_calls(store.load(rows))
        identities = [str(call["id"]) for call in pending]
        actions = {action.tool_call_id: action for action in self.db.query(AgentAction).filter(
            AgentAction.task_id == task.id, AgentAction.tool_call_id.in_(identities),
        ).all()} if identities else {}
        executable = False
        for call in pending:
            identity = str(call["id"])
            action = actions.get(identity)
            if action is None:
                name = str(call["name"])
                if name in CONTROL_NAMES:
                    store.append(tool_error(call, control_error(
                        "control_outcome_unknown", "interrupted",
                        "上次运行中断，缺少此调用的回执。请先核对任务或目标对象的当前状态。",
                        state_changed=None, outcome_known=False,
                    )))
                else:
                    store.append(tool_error(call, {"ok": False, "error": "interrupted",
                                                 "instruction": "这次调用没有被记录，未执行任何操作，请重新调用。"}))
            elif action.status in SETTLED_ACTION_STATES:
                self._record_tool_result(task, action)
            elif action.status == ActionStatus.READY.value:
                executable = True
            else:
                raise TaskNotRunnableError(f"tool_call_pending:{action.status}")
        if not executable:
            self._deliver_signals(task, store)
        self.db.commit()
        return not executable

    def _bootstrap(self, task: AgentTask, store: ConversationStore) -> None:
        """任务的初始对话：来源会话的用户原话 + 任务指令；旧任务附当前状态摘要。"""
        from aiive.config import settings
        from aiive.task_runtime.handoff import conversation_origin, source_attachments, source_history

        history = source_history(
            self.db, task, max_chars=settings.aiive_worker_handoff_chars,
            max_messages=settings.aiive_worker_handoff_messages,
        )
        # The actual delegation belongs to the durable assignment. Move it,
        # preserving the original handoff budget and its attachment references.
        user_event_ids = [item["id"] for item in history if item["role"] == "user"]
        origin = history.pop() if history and history[-1]["id"] == conversation_origin(task) else None
        if history:
            lines = []
            for item in history:
                who = "用户" if item["role"] == "user" else "主 Agent"
                suffix = "（过长，已截断；其余部分可用 task_read_handoff_message 读取）" if item.get("truncated") else ""
                lines.append(f"[{who} | message_id={item['id']}] {item['content']}{suffix}")
            store.note(
                "【来源会话记录】以下是委派消息之前的对话（按时间先后，仅供理解背景，以任务与后续补充为准）：\n\n"
                + "\n\n".join(lines),
                kind="source_history", dedupe_key="bootstrap:history",
                meta={"source_event_ids": [item["id"] for item in history]},
            )
        brief = dict(task.task_brief or {})
        initial = brief.get("initial_input") or {}
        initial = initial if isinstance(initial, dict) else {}
        lines = [f"【任务】{task.goal}"]
        if task.parent_task_id and initial.get("expected_result"):
            lines.append(f"【子任务预期结果】{initial['expected_result']}")
        if brief.get("constraints"):
            lines.append("【约束】\n" + "\n".join(f"- {item}" for item in brief["constraints"]))
        if brief.get("acceptance_criteria"):
            lines.append("【验收条件】\n" + "\n".join(f"- {item}" for item in brief["acceptance_criteria"]))
        delivery = [name for key, name in (
            ("publish_pr_requested", "发布 Pull Request"), ("promote_requested", "部署并切换版本"),
            ("rollback_requested", "回滚"),
        ) if initial.get(key)]
        if (brief.get("scope") or {}).get("read_only"):
            delivery.insert(0, "只读：不得修改任何文件或外部状态")
        if delivery:
            lines.append("【交付要求】" + "；".join(delivery))
        if origin:
            content = origin["content"]
            if content == task.goal:
                lines.append(f"【用户原话 message_id={origin['id']}】同上方任务目标。")
            else:
                lines.append(f"【用户原话 message_id={origin['id']}】{content}")
            if origin.get("truncated"):
                lines.append(f"原文未完，用 task_read_handoff_message(reference_id={origin['id']}, offset={len(content)}) 续读。")
        if user_event_ids and (attachments := source_attachments(self.db, task, user_event_ids)):
            lines.append("【用户提供的附件】\n" + "\n".join(
                f"- id={row['id']} {row['name']} ({row['mime']}, {row['size']} 字节，message_id={row['message_id']})"
                for row in attachments
            ))
            lines.append("可用 list_thread_attachments 发现更多附件，再用 read_attachment 分段读取。")
        store.note("\n\n".join(lines), kind="task_instruction", dedupe_key="bootstrap:instruction",
                   meta={"source_event_ids": [origin["id"]]} if origin else None)
        self._legacy_summary(task, store)
        self.db.commit()

    def _legacy_summary(self, task: AgentTask, store: ConversationStore) -> None:
        """旧架构任务：把已有的 Action / Evidence 作为“历史状态摘要”带入对话。"""
        from aiive.task_runtime.read_repository import TaskReadRepository

        reader = TaskReadRepository(self.db)
        actions = reader.actions(task.id, limit=40)
        if not actions:
            return
        evidence = reader.recent_evidence(task.id, 20)
        by_action: dict[str, list[str]] = {}
        for item in evidence:
            by_action.setdefault(item.action_id or "", []).append(f"{item.id}（{item.summary[:200]}）")
        lines = ["【旧任务状态摘要】以下为本任务此前已发生的动作，仅作历史参考，不是新的指令："]
        for action in reversed(actions):
            result = action.result_summary if isinstance(action.result_summary, dict) else {}
            detail = result.get("summary") or action.error_message or ""
            from aiive.web.credentials import public_tool_arguments

            safe_arguments = public_tool_arguments(action.capability_id, action.arguments or {})
            lines.append(
                "- #" + f"{action.sequence} {action.capability_id} [{action.status}] "
                + f"arguments={json.dumps(bounded_value(safe_arguments, 600), ensure_ascii=False, default=str)} "
                + f"result={str(detail)[:600]}"
            )
            for ref in by_action.get(action.id, []):
                lines.append(f"  - evidence: {ref}")
        pending = [item for item in actions if item.status not in SETTLED_ACTION_STATES]
        if pending:
            lines.append("其中尚未结束的动作：" + "、".join(f"#{item.sequence} {item.capability_id}（{item.status}）" for item in pending))
        store.note("\n".join(lines), kind="legacy_summary", dedupe_key="bootstrap:legacy")

    def _deliver_signals(self, task: AgentTask, store: ConversationStore) -> None:
        """把外部信号按时间顺序写入对话（幂等），模型在下一轮直接看到。"""
        state = dict(task.task_state or {})
        cursor = int(state.get(SIGNAL_CURSOR_KEY) or 0)
        rows = self.db.query(AgentTaskEvent).filter(
            AgentTaskEvent.task_id == task.id,
            AgentTaskEvent.event_type.in_(SIGNAL_EVENT_TYPES),
            AgentTaskEvent.sequence > cursor,
        ).order_by(AgentTaskEvent.sequence.asc()).all()
        from aiive.task_runtime.read_repository import TaskReadRepository, inherit_sources

        reader = TaskReadRepository(self.db)
        for row in reader.filter_children("agent_task_event", rows):
            payload = row.payload or {}
            sources = [("agent_task_event", row.id)]
            if row.event_type == "action_invalidated" and payload.get("reason") == "superseded_by_input":
                continue  # The paired tool receipt already explains the skipped action.
            if row.event_type == "user_input_received":
                text = f"【用户补充】{payload.get('content', '')}"
            elif row.event_type == "parent_input_received":
                text = f"【父任务答复】{payload.get('content', '')}"
            elif row.event_type == "watch_triggered":
                text = "【监听已触发】" + json.dumps(bounded_value(payload, WORKER_EVENT_CHARS), ensure_ascii=False, default=str)
            elif row.event_type == "watch_failed":
                text = f"【监听失败】{payload.get('reason', '')}"
            elif row.event_type == "approval_denied":
                text = ("【用户拒绝了操作】该动作不会执行，没有产生任何效果。"
                        + json.dumps(bounded_value(payload, WORKER_EVENT_CHARS), ensure_ascii=False, default=str)
                        + " 请不要再尝试同样的操作，除非用户明确同意。")
            elif row.event_type == "task_resumed":
                text = "【用户已恢复任务】请在已有工作基础上继续。"
                if payload.get("previous_status") in {"partial", "failed"}:
                    previous = self.db.query(AgentTaskEvent).filter(
                        AgentTaskEvent.task_id == task.id, AgentTaskEvent.event_type == "task_completed",
                        AgentTaskEvent.sequence < row.sequence,
                    ).order_by(AgentTaskEvent.sequence.desc()).first()
                    if previous is not None and reader.visible_child("agent_task_event", previous):
                        report = previous.payload or {}
                        overview = {key: report.get(key) for key in ("status", "stop_reason", "unresolved", "risks")}
                        summary = str(report.get("summary") or "")
                        overview["summary"] = summary[:WORKER_CONTEXT_PAGE_CHARS]
                        if len(summary) > WORKER_CONTEXT_PAGE_CHARS:
                            overview["summary_chars"] = len(summary)
                        text += (f"上次报告原文可用 task_read_history(sequence={previous.sequence}) 读取。\n"
                                 + json.dumps(overview, ensure_ascii=False))
                        sources.append(("agent_task_event", previous.id))
            elif row.event_type == "task_recovered":
                text = f"【运行中断后已恢复】{payload.get('reason', '')}。此前的工具结果以对话中的实际记录为准。"
            else:
                text = f"【{row.event_type}】" + json.dumps(bounded_value(payload, WORKER_EVENT_CHARS), ensure_ascii=False, default=str)
            # 任务事件与会话 Event 的 ID 属于不同的表。沿用信号本身的来源，
            # 把任务事件 ID 当作 source_event_id 会让整条消息在装载时被隐藏。
            note = store.note(text, kind="signal", dedupe_key=f"signal:{row.id}",
                              meta={"source_task_event_id": row.id, "event_type": row.event_type})
            inherit_sources(self.db, "agent_task_event", note.id, sources)
        if rows:
            latest = self.repo.get_task(task.id, for_update=True)
            if latest is not None:
                latest.task_state = {**(latest.task_state or {}), SIGNAL_CURSOR_KEY: rows[-1].sequence}

    # ------------------------------------------------------------------ 处理一次模型响应
    def _apply_decision(
        self, task: AgentTask, run: AgentRun, decision: AgentDecision, correction_failures: int,
        descriptors: dict[str, str], names: dict[str, str], bound_names: list[str],
    ) -> dict[str, Any] | int | None:
        """持久化 Assistant 消息、逐个校验调用、创建 Action、处理控制调用。

        返回终态结果 dict（结束当前 Run）、新的纠错计数（int），或 None（继续循环）。
        """
        locked = self.repo.get_task(task.id, for_update=True)
        if locked is None or locked.status != TaskStatus.RUNNING.value or locked.current_run_id != run.id:
            self.db.rollback()
            raise TaskNotRunnableError("action_batch_owner_changed")
        # The model ran outside the task lock. Its usage is real, but a decision
        # made before an incoming instruction must never create actions or controls.
        if self._has_new_input(locked, instructions_only=True):
            self.db.commit()
            return 0
        task = locked
        store = ConversationStore(self.repo, task)
        message = unique_call_ids(decision.message)
        broker, available, execution = self._registries(task)
        # Allocate before persisting any part of the batch. A read and write in
        # the same decision must resolve against the same checkout.
        if workspaces.managed(task) and not task_checkout(task) and any(
            workspaces.needs_checkout(execution.get(names.get(call["name"], call["name"])), call["args"])
            for call in message.tool_calls if call["name"] not in CONTROL_NAMES
        ):
            task.task_state = {**(task.task_state or {}), "checkout_requested": True}
            if wait := self._open_checkout(task, run):
                return wait
        audit = [{"id": str(call["id"]), "name": str(call["name"])} for call in message.tool_calls]
        # Assistant 消息与其调用先落库；之后每个调用的结果各自追加一条 Tool 消息。
        assistant_event = store.append(message, meta={"tool_calls": audit})
        # 绑定只决定模型本轮看得到哪些定义；调用是否受理取决于授权执行视图，策略仍由 Broker 判定。
        trust = ToolTrustPolicy.load(self.db)
        rejected: list[ToolMessage] = []
        valid_calls = 0
        terminal: dict[str, Any] | None = None
        first_error: dict[str, Any] | None = None
        seen: set[str] = set()
        requested: set[str] = set()
        call_errors = message.additional_kwargs.get("aiive_call_errors", {})
        for call in message.tool_calls:
            name = str(call["name"])
            arguments = dict(call.get("args") or {})
            if name in CONTROL_NAMES:
                record_control_call(task)
                error = call_errors.get(call["id"]) or None
                if not error and name in TERMINAL_CONTROLS and len(message.tool_calls) > 1:
                    error = control_error("control_must_be_alone", name, f"{name} 必须单独调用。")
                validation = self.controls.validate(name, arguments) if error is None else None
                if validation is None or not validation.ok:
                    feedback = validation.error_payload(name) if validation is not None else (error or {})
                    receipt = {"retryable": False, **feedback, "ok": False, "state_changed": False}
                    self._record_control_result(task, run, store, call, receipt)
                    if first_error is None:
                        first_error = receipt
                    continue
                valid_calls += 1
                arguments = validation.validated_params
                proposal = self.controls.proposal(name, arguments)
                receipt, terminal = self._control_call(task, run, call, proposal)
                if proposal.decision == "search_capabilities":
                    requested.update(receipt.get("loaded", []))
                    requested.update(receipt.get("deferred", []))
                elif proposal.decision == "describe_capability" and receipt.get("loaded"):
                    requested.add(proposal.capability_id.strip())
                self._record_control_result(task, run, store, call, receipt)
                continue
            if error := call_errors.get(call["id"]):
                if any(issue.get("code") == "invalid_function_name" for issue in error.get("issues", [])):
                    error = {**error, "available_functions": function_name_hint(bound_names)}
                rejected.append(tool_error(call, error))
                continue
            capability_id = names.get(name, name)
            registration = available.get(capability_id)
            if registration is None:
                rejected.append(tool_error(call, {
                    "ok": False, "error_type": "unknown_tool", "error": f"{name} is not available",
                    "available_functions": function_name_hint(bound_names),
                    "instruction": "用本轮绑定的 function_name 重试。未列出时用 task_search_capabilities 查找能力。",
                }))
                continue
            if execution.get(capability_id) is None:
                # A scope denial is not a malformed function call.
                valid_calls += 1
                rejected.append(tool_error(call, {
                    "ok": False, "error_type": "policy_denied", "error": "capability_out_of_scope",
                    "instruction": "该工具不在本任务授权范围内，未执行任何操作。请改用已授权的能力。",
                }))
                continue
            # 宽松接口可能按历史名称调用。先校验范围，再让下一轮看到当前契约（含参数纠错）。
            discovery = discovery_state(task.task_state)
            changes = activate_tools(execution, discovery, [capability_id], mode="call")
            requested.update(changes.loaded)
            requested.update(changes.deferred)
            task.task_state = merge_state(task.task_state, discovery)
            validation = validate_tool_params(registration, arguments)
            if not validation.ok:
                rejected.append(tool_error(call, validation.error_payload(name)))
                continue
            action = self._plan_action(task, run, capability_id, str(call["id"]), validation.validated_params,
                                       broker, available, trust, seen, descriptors.get(capability_id))
            valid_calls += 1
            if action.status not in {ActionStatus.READY.value, ActionStatus.AWAITING_APPROVAL.value}:
                self._record_tool_result(task, action)
        for item in rejected:
            store.append(item)
            if first_error is None:
                first_error = json.loads(str(item.content))
        state = dict(task.task_state or {})
        state["last_decision"] = audit
        state.pop("binding_update", None)
        if requested:
            visible = {tool.safety.capability_id for tool in bound_capabilities(execution, discovery_state(state))}
            if requested - visible:
                state["binding_update"] = {
                    "available": sorted(requested & visible), "deferred": sorted(requested - visible),
                    "instruction": "本批操作后的最终工具清单以当前定义为准。需要 deferred 中的工具时用 task_describe_capability 加载。",
                }
        if valid_calls == 0:
            correction_failures += 1
            if not message.tool_calls:
                truncated = output_truncated(message)
                note = ("输出达到上限，没有收到工具调用。请缩短输出，直接提交一个完整的小步骤。"
                        if truncated else NO_TOOL_CALL_NOTE)
                store.note(note, kind="runtime_note", dedupe_key=f"no_tool_call:{assistant_event.id}")
                first_error = {"issues": [{"code": "output_truncated" if truncated else "tool_call_count"}]}
            state["validation_failures"] = correction_failures
            state["validation_feedback"] = first_error or {"issues": [{"code": "tool_call_count"}]}
        else:
            correction_failures = 0
            for key in ("validation_failures", "validation_feedback"):
                state.pop(key, None)
        task.task_state = state
        self.repo.append_event(task.id, "agent_decision", {"tool_calls": audit},
                               visibility="internal", run_id=run.id)
        if terminal is not None:
            return self._terminal(task, run, terminal)
        self.db.commit()
        if valid_calls == 0 and not correction_allowed(correction_failures):
            return self._validation_failed(task, run)
        return correction_failures

    def _terminal(self, task: AgentTask, run: AgentRun, outcome: dict[str, Any]) -> dict[str, Any]:
        kind = outcome["kind"]
        if kind == "finish":
            return self._finish_report(task, run, outcome["report"])
        if kind == "ask_user":
            self.repo.transition_task(
                task, TaskStatus.BLOCKED_USER.value, event_type="task_blocked_user",
                event_payload={"question": outcome["question"]}, visibility="conversation",
            )
            if task.parent_task_id:
                from aiive.task_runtime.goal_events import SUBAGENT_QUESTION, publish_goal_event
                from aiive.task_runtime.read_repository import TaskReadRepository
                from aiive.task_runtime.subagents import pending_question

                question = pending_question(TaskReadRepository(self.db), task)
                if question:
                    publish_goal_event(
                        self.db, event_type=SUBAGENT_QUESTION, event_id=question.id, source="subagent",
                        thread_id=task.thread_id, require_subscribers=False,
                        payload={"task_id": task.id, "parent_task_id": task.parent_task_id,
                                 "question_sequence": question.sequence},
                    )
            self.repo.finish_run(run, summary={"blocked": "user", "question": outcome["question"]})
            self.repo.checkpoint(task.id, reason="blocked_user")
            self.db.commit()
            return {"status": task.status, "task_id": task.id, "question": outcome["question"]}
        if kind == "watch":
            self.repo.transition_task(
                task, TaskStatus.BLOCKED_USER.value, event_type="task_watching",
                event_payload={"watch": outcome["watch"], "watch_id": outcome.get("watch_id")}, visibility="conversation",
            )
            self.repo.finish_run(run, summary={"watching": outcome["watch"]})
            self.repo.checkpoint(task.id, reason="watching")
            self.db.commit()
            return {"status": task.status, "task_id": task.id}
        raise RuntimeError(f"unknown_terminal:{kind}")

    def _record_control_result(
        self, task: AgentTask, run: AgentRun, store: ConversationStore, call: Mapping[str, Any],
        receipt: dict[str, Any],
    ) -> None:
        if not receipt["ok"]:
            record_control_rejection(task)
        store.append(tool_result(call, json.dumps(receipt, ensure_ascii=False, default=str),
                                 status="success" if receipt["ok"] else "error"))
        self.repo.append_event(task.id, "worker_context", {
            **receipt, "control": call["name"], "tool_call_id": call["id"],
        }, visibility="internal", run_id=run.id)

    @staticmethod
    def _watch_receipt(
        task: AgentTask, watch: AgentTaskWatch, proposal: dict[str, Any], instruction: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        task.wake_at = watch.next_check_at if watch.watch_type == "time" else None
        return ({"ok": True, "watch_id": watch.id, "watch_type": watch.watch_type, "instruction": instruction},
                {"kind": "watch", "watch": proposal, "watch_id": watch.id})

    def _control_call(
        self, task: AgentTask, run: AgentRun, call: Mapping[str, Any], proposal: ControlDecision,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Return an operation receipt and, on success, any terminal transition."""
        from aiive.task_runtime.verification import verify_finish

        name = str(call["name"])
        if name in TERMINAL_CONTROLS and self._has_new_input(task):
            return control_error("task_signal_arrived", "task_signal_arrived",
                                 "已有新的用户补充或监听结果。先读取新消息，再决定下一步。"), None
        payload: dict[str, Any]
        try:
            if proposal.decision == "finish":
                claims = [item.model_dump(mode="json") for item in proposal.verification_claims]
                issues = verify_finish(self.db, task, proposal.verification_claims,
                                       succeeded=proposal.report_status == "succeeded",
                                       evidence_refs=proposal.evidence_refs, artifact_refs=proposal.artifact_refs)
                if issues:
                    # 复核不通过：拒绝这次提交并说明原因，任务继续，模型据此补充。
                    self.repo.append_event(task.id, "verification_rejected", {"issues": issues},
                                           visibility="internal", run_id=run.id)
                    return control_error(
                        "verification_rejected", "verification_rejected",
                        "请按 issues 补充证据或修正声明后重新调用 task_finish。"
                        + "确实无法满足的项请用 partial 或 failed 并写入 unresolved。",
                        issues=issues,
                    ), None
                if proposal.report_status == "succeeded" and (task.task_state or {}).get("has_subagents"):
                    from aiive.task_runtime.watchers import WatcherService

                    watch = WatcherService(self.db).wait_for_children(task)
                    if watch is not None:
                        return self._watch_receipt(task, watch, {"watch_type": "event", "config": watch.config},
                                                   "尚有子任务在执行，已自动等待。本次报告未提交。唤醒后先读取子任务结果或问题。")
                # A passing check is useful evidence even when the overall goal remains unverified.
                from aiive.task_runtime.verification import verification_report

                steps = [item["method"] for item in verification_report(task, proposal.verification_claims)
                         if item.get("refs")]
                if proposal.report_status == "succeeded" and (
                    (task.task_brief or {}).get("initial_input") or {}
                ).get("publish_pr_requested"):
                    steps.append("published_pr_ci_passed")
                self.repo.append_event(task.id, "verification_submitted", {
                    "claims": claims, "status": proposal.report_status, "verified_steps": steps,
                }, visibility="internal", run_id=run.id)
                return {
                    "ok": True, "status": proposal.report_status,
                    **({"stop_reason": proposal.stop_reason} if proposal.stop_reason else {}),
                }, {"kind": "finish", "report": {
                    "status": proposal.report_status,
                    "summary": proposal.summary,
                    "artifact_refs": proposal.artifact_refs,
                    "evidence_refs": proposal.evidence_refs,
                    "risks": proposal.risks,
                    "unresolved": proposal.unresolved,
                    "verification_claims": claims,
                    **({"stop_reason": proposal.stop_reason} if proposal.stop_reason else {}),
                }}
            if proposal.decision == "ask_user":
                return {
                    "ok": True, "blocked": "user",
                    "instruction": "问题已提交父任务，等待答复。" if task.parent_task_id else "问题已发给用户，任务暂停等待回答。",
                }, {"kind": "ask_user", "question": proposal.question}
            if proposal.decision == "watch":
                from aiive.task_runtime.watchers import WatcherService

                watch = WatcherService(self.db).create_from_proposal(task, proposal.watch)
                return self._watch_receipt(task, watch, proposal.watch, "任务开始等待，条件成立后会自动恢复。")
            if proposal.decision in {"search_capabilities", "describe_capability"}:
                broker, catalog, _ = self._registries(task)
                payload = self._record_discovery(task, run, proposal, broker, catalog)
            elif proposal.decision in {"spawn_subagent", "get_subagent", "answer_subagent", "list_subagents"}:
                from aiive.task_runtime.read_repository import TaskReadRepository
                from aiive.task_runtime.subagents import answer_subagent, list_subagents, spawn_subagent, subagent_result

                if proposal.decision == "spawn_subagent":
                    payload = spawn_subagent(
                        self.repo, task, delegation_id=str(call["id"]), goal=proposal.goal,
                        expected_result=proposal.expected_result, context_refs=proposal.context_refs,
                        read_only=proposal.read_only,
                    )
                    payload["state_changed"] = True
                elif proposal.decision == "get_subagent":
                    payload = subagent_result(self.repo, task, proposal.subagent_id, proposal.cursor)
                elif proposal.decision == "answer_subagent":
                    payload = answer_subagent(self.repo, task, proposal.subagent_id,
                                              proposal.question_sequence, proposal.answer)
                else:
                    payload = {"ok": True, "subagents": list_subagents(TaskReadRepository(self.db), task)}
            else:
                payload = self._context_decision(task, run, proposal)
        except TaskNotRunnableError:
            raise
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
            payload = exception_receipt(error)
            if payload["state_changed"] is None and proposal.decision in {"watch", "spawn_subagent"}:
                payload = control_error(
                    "control_outcome_unknown", payload["error"], "请先核对此调用涉及的监听或子任务状态。",
                    state_changed=None, outcome_known=False,
                )
        return payload, None

    def _plan_action(
        self, task: AgentTask, run: AgentRun, capability_id: str, tool_call_id: str, arguments: dict[str, Any],
        broker: CapabilityBroker, available: ToolRegistry, trust: ToolTrustPolicy, seen: set[str],
        descriptor_at_decision: str | None,
    ) -> AgentAction:
        """为一个合法的工具调用创建 Action 并完成授权；返回的 Action 可能已处于失败终态。"""
        from aiive.tools.derived_capabilities import JsonTransformTool

        # 在任何工具运行或审批请求之前冻结这次调用的意图。
        tool = available.get(capability_id)
        current_descriptor = tool.safety.descriptor_hash if tool is not None else "unavailable"
        descriptor = descriptor_at_decision or current_descriptor
        stale = descriptor != current_descriptor
        if stale:
            prepared = PreparedCapability(tool, ActionPolicyDecision("block", "descriptor_changed"))
        else:
            try:
                prepared = broker.prepare(task, capability_id, arguments, available=available, trust=trust)
            except (ValueError, OSError, RuntimeError) as error:
                prepared = PreparedCapability(tool, ActionPolicyDecision("block", str(error)[:200]))
        registration = prepared.registration
        block_reason = prepared.decision.reason if prepared.decision.outcome == "block" else None
        node = registration.executor_node_id if registration and registration.executor_kind == "desktop_node" else None
        precondition_arguments = prepared.workspace_arguments or arguments
        from aiive.tools.builtin_files import SafeDeleteTool

        preconditions = derived_preconditions(
            precondition_arguments, local=node is None, destructive=isinstance(registration, SafeDeleteTool),
        )
        key = sha256_json([capability_id, arguments, descriptor, preconditions, node])
        path_parameters = registration.definition.path_parameters if registration else ()
        if block_reason is None and node is None and prepared.workspace_arguments:
            from aiive.project_paths import source_root
            from aiive.task_runtime.project_guidance import enters_source_root, remember_project_paths

            paths = [value for key, value in prepared.workspace_arguments.items()
                     if key in path_parameters and isinstance(value, str)]
            root = source_root()
            if capability_id == "run_shell" and enters_source_root(str(arguments.get("command") or ""), str(root)):
                paths.append(str(root))
            remember_project_paths(task, paths)
            # A generic task may discover the checkout and edit it in the very first batch.
            state = task.task_state or {}
            if (not state.get("development_started") and "development_baseline" not in state
                    and str(root / "AGENTS.md") in state.get("project_guidance_paths", [])):
                task.task_state = {**state, "development_baseline": dev_checkout.development_baseline()}
        # A user denial is authoritative. Ordinary errors are observations, not policy.
        if prepared.decision.outcome == "approval" and self.db.query(AgentAction.id).filter_by(
            task_id=task.id, capability_id=capability_id, target_node_id=node,
            descriptor_hash=descriptor, arguments_hash=sha256_json(arguments),
            status=ActionStatus.CANCELLED.value, error_message="user_denied",
        ).first():
            block_reason = "user_denied"
        duplicate = key in seen
        seen.add(key)
        action = self.repo.create_action(
            task=task, run=run, capability_id=capability_id, arguments=arguments,
            descriptor_hash=descriptor, risk_level=registration.safety.risk_level if registration else "critical",
            requires_approval=not duplicate and block_reason is None and prepared.decision.outcome == "approval",
            target_node_id=node, tool_call_id=tool_call_id,
            preconditions=preconditions,
        )
        if isinstance(registration, JsonTransformTool):
            from aiive.task_runtime.read_repository import inherit_sources

            inherit_sources(self.db, "agent_action", action.id, [("capability", registration.source_id)])
        self.repo.transition_action(action, ActionStatus.VALIDATED.value)
        if duplicate:
            reason = "duplicate_action_in_batch"
            self.repo.transition_action(action, ActionStatus.FAILED.value, error=reason,
                                        payload={"reason": reason, "outcome": reason})
        elif block_reason is not None:
            outcome = (
                "definition_changed" if registration is None or registration.safety.descriptor_hash != descriptor else
                "execution_resource_missing" if prepared.decision.error_code == "execution_resource_missing" else
                "capability_unavailable" if block_reason in {"unknown_capability", "capability_disabled"} else
                "invalid_tool_arguments" if block_reason == "invalid_tool_arguments" else "policy_denied"
            )
            self.repo.transition_action(
                action, ActionStatus.FAILED.value, error=block_reason,
                payload={"reason": block_reason, "outcome": outcome, "error_type": outcome,
                         "error_code": prepared.decision.error_code or block_reason.partition(":")[0]},
            )
        else:
            self.repo.transition_action(action, ActionStatus.READY.value)
        return action

    def _record_tool_result(self, task: AgentTask, action: AgentAction) -> None:
        """把 Action 的终态作为 Tool 消息写回对话（幂等）。

        结果由 Evidence 层投影为可直接使用的观察（带 evidence_id 可续读）；没有 Evidence 的失败
        用状态与错误说明。动作没有 tool_call_id（旧协议）时不写入对话。
        """
        if not action.tool_call_id:
            return
        payload = model_observation(action)
        message = ToolMessage(
            content=json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":")),
            tool_call_id=action.tool_call_id, name=worker_tool_name(action.capability_id),
            status="success" if action.status == ActionStatus.SUCCEEDED.value else "error",
        )
        ConversationStore(self.repo, task).append(
            message, action_id=action.id,
        )

    def _context_capacity_end(self, task: AgentTask, run: AgentRun | None, reason: str) -> dict[str, Any]:
        succeeded = self.db.query(AgentAction.id).filter(
            AgentAction.task_id == task.id, AgentAction.status == ActionStatus.SUCCEEDED.value,
        ).first()
        evidence = self.db.query(TaskEvidence.id).filter(TaskEvidence.task_id == task.id).first()
        status = "partial" if succeeded is not None or evidence is not None else "failed"
        return self._complete(
            task, run, status=status,
            summary="模型上下文容量不可恢复，已保留现有工作记录。",
            unresolved=[reason], stop_reason=reason,
            model=run.model if run is not None else None,
            token_usage=run.token_usage if run is not None else None,
            failed_run=True,
        )

    def _pause(self, task: AgentTask, run: AgentRun | None, reason: str, *, wake: datetime | None = None) -> dict[str, Any]:
        from aiive.task_runtime.watchers import WatcherService

        if wake:
            WatcherService(self.db).create_from_proposal(task, {"watch_type": "time", "config": {"at": wake.isoformat()}})
        payload = {"reason": reason, "wake_at": wake.isoformat() if wake else None}
        task.wake_at = wake
        task.task_state = {**(task.task_state or {}), "execution_pause": payload}
        self.repo.transition_task(task, TaskStatus.BLOCKED_USER.value, event_type="task_execution_paused",
                                  event_payload=payload, visibility="conversation")
        if run is not None:
            self.repo.finish_run(run, summary=payload, token_usage=run.token_usage, model=run.model)
        self.repo.checkpoint(task.id, reason=reason)
        self.db.commit()
        return {"task_id": task.id, "status": task.status, **payload}

    def _context_decision(self, task: AgentTask, run: AgentRun, proposal: ControlDecision) -> dict[str, Any]:
        del run  # control decisions no longer bind execution resources
        from aiive.skills.catalog import SkillService, selected_skill_ids
        from aiive.task_runtime.handoff import bind_references, conversation_origin, declared_reference, find_sources, visible_message
        from aiive.task_runtime.schemas import HandoffReference

        state = dict(task.task_state or {})
        payload: dict[str, Any] = {}
        if proposal.decision == "update_plan":
            task.task_state = {**state, "plan": proposal.plan}
            payload = {"ok": True, "step_count": len(proposal.plan)}
        elif proposal.decision == "search_skills":
            payload = {"ok": True, "results": [skill.as_dict() for skill in SkillService(self.db).search(proposal.query, proposal.limit)]}
        elif proposal.decision in {"load_skill", "unload_skill"}:
            ids = selected_skill_ids(task)
            if proposal.decision == "load_skill":
                skill = SkillService(self.db).get(proposal.skill_id)
                if skill is None:
                    raise ValueError("skill_not_found")
                ids = list(dict.fromkeys([*ids, skill.skill_id]))
                if len(ids) > 6:
                    raise ValueError("loaded_skill_limit")
                # Initial load is rendered by ContextEngine.skill_messages. Only
                # explicit continuation requests need another copy of the text.
                payload = {"ok": True, "skill_id": skill.skill_id, "version": skill.version}
                if proposal.offset:
                    end = proposal.offset + WORKER_CONTEXT_PAGE_CHARS
                    payload.update(skill={"instructions": skill.instructions[proposal.offset:end]},
                                   offset=proposal.offset, next_offset=end if end < len(skill.instructions) else None)
            else:
                ids = [key for key in ids if key != proposal.skill_id]
                payload = {"ok": True}
            task.task_state = {**state, "loaded_skill_ids": ids}
        elif proposal.decision == "read_input":
            initial = (task.task_brief or {}).get("initial_input") or {}
            if proposal.input_key not in initial:
                return control_error("missing_task_input", "missing_task_input", "使用 task.inputs 中列出的字段名。")
            raw = json.dumps(initial[proposal.input_key], ensure_ascii=False, sort_keys=True, default=str)
            end = proposal.offset + WORKER_CONTEXT_PAGE_CHARS
            payload = {"ok": True, "input_key": proposal.input_key, "content": raw[proposal.offset:end],
                       "next_offset": end if end < len(raw) else None}
        elif proposal.decision == "read_history":
            from aiive.task_runtime.read_repository import TaskReadRepository, inherit_sources

            if proposal.offset and not proposal.sequence:
                return control_error("invalid_control_arguments", "missing_sequence",
                                     "续读原文时同时传 sequence 和 offset。浏览下一页事件使用 after_sequence。")
            rows = TaskReadRepository(self.db).events(task.id, proposal.after_sequence, limit=7,
                                                      inputs_only=proposal.inputs_only, sequence=proposal.sequence)
            page = rows[:6]
            inherit_sources(self.db, "agent_task", task.id, [("agent_task_event", row.id) for row in page])
            if proposal.sequence is not None:
                if not page:
                    return control_error("history_event_unavailable", "history_event_unavailable",
                                         "省略 sequence 和 offset 查找当前可见的事件序号。")
                row = page[0]
                raw = json.dumps(row.payload or {}, ensure_ascii=False, sort_keys=True, default=str)
                end = proposal.offset + WORKER_CONTEXT_PAGE_CHARS
                return {"ok": True, "sequence": row.sequence, "event_type": row.event_type, "offset": proposal.offset,
                        "content": raw[proposal.offset:end], "next_offset": end if end < len(raw) else None}
            payload = {"ok": True, "events": [
                {"sequence": row.sequence, "event_type": row.event_type,
                 "preview": json.dumps(row.payload or {}, ensure_ascii=False, sort_keys=True, default=str)[:HISTORY_PREVIEW_CHARS]}
                for row in page
            ], "next_sequence": page[-1].sequence if len(rows) > len(page) else None}
        elif proposal.decision == "find_sources":
            payload = {"ok": True, **find_sources(self.db, task, kind=proposal.source_kind, query=proposal.query, offset=proposal.offset)}
        elif proposal.decision == "read_handoff_message":
            from aiive.forget.concurrency import acquire_forget_shared_lock
            from aiive.forget.durable_sources import persist_sources

            acquire_forget_shared_lock(self.db)
            reference = HandoffReference(kind="message", id=proposal.reference_id)
            authorized = conversation_origin(task) or declared_reference(task, "message", reference.id)
            event = visible_message(self.db, task, reference) if authorized else None
            if event is None:
                raise ValueError("handoff_message_unavailable")
            persist_sources(self.db, "agent_task", task.id, {"event_ids": [event.id]})
            content = str(event.payload.get("content") or "")
            end = proposal.offset + HANDOFF_MESSAGE_PAGE_CHARS
            payload = {"ok": True, "reference_id": reference.id, "content": content[proposal.offset:end],
                       "next_offset": end if end < len(content) else None}
        elif proposal.decision == "update_handoff" and proposal.handoff_update:
            bind_references(self.db, task, proposal.handoff_update)
            task.task_state = {**state, "worker_handoff": proposal.handoff_update.model_dump(mode="json")}
            payload = {"ok": True}
        else:
            raise ValueError("unsupported_control_decision")
        return payload

    def _record_discovery(
        self, task: AgentTask, run: AgentRun, proposal: ControlDecision, broker: CapabilityBroker, available: ToolRegistry,
    ) -> dict[str, Any]:
        """只读的能力发现：不创建 Action、不调用任何工具 handler，结果直接返回给模型。"""
        state = dict(task.task_state or {})
        discovery = discovery_state(state)
        usage = dict(task.usage or {})
        execution = broker.registry_for(task, available=available)
        payload: dict[str, Any]
        event_type = "tool_search"
        if proposal.decision == "search_capabilities":
            namespace_ids = sorted(set(proposal.namespace_ids))
            query = normalize_query(proposal.query)
            fingerprint = hashlib.sha256(json.dumps(
                sorted((item["capability_id"], item["descriptor_hash"], execution.get(item["capability_id"]) is not None)
                       for item in available.catalog()),
                ensure_ascii=False,
            ).encode()).hexdigest()
            cached = next((item for item in reversed(discovery["queries"])
                           if item.get("query") == query and item.get("namespace_ids") == namespace_ids
                           and item.get("catalog_hash") == fingerprint and item.get("limit") == proposal.limit), None)
            payload = {"ok": True, "query": query, "namespace_ids": namespace_ids}
            if cached is not None:
                payload.update(cached["receipt"])
                payload["reason"] = "duplicate_query"
            else:
                search = broker.search_capabilities(task, query, namespace_ids=namespace_ids, limit=proposal.limit, available=available)
                usage["discovery_queries"] = int(usage.get("discovery_queries", 0)) + 1
                matched = [item["capability_id"] for item in search["tools"]]
                namespaces = [item["namespace_id"] for item in search["namespaces"]]
                discovery = record_search(
                    state, query, matched, namespace_ids=namespace_ids, matched_namespace_ids=namespaces,
                )
                payload.update(
                    matched=matched,
                    matched_tools=[{
                        "capability_id": item["capability_id"], "in_scope": item["in_scope"],
                        "function_name": worker_tool_name(item["capability_id"]),
                        "description": str(item.get("description", ""))[:300],
                    } for item in search["tools"]],
                    matched_namespace_ids=namespaces, mode=search["mode"], status=search["status"],
                    any_in_scope=any(item["in_scope"] for item in search["tools"]),
                )
                if search.get("blocked_exact_match"):
                    payload["blocked_exact_match"] = search["blocked_exact_match"]
                if search.get("experience_uses"):
                    payload["uses"] = search["experience_uses"]
                if not matched:
                    payload["instruction"] = "没有匹配的工具。换一个关键词或命名空间，已知准确 ID 时用 task_describe_capability。"
                elif not any(item["in_scope"] for item in search["tools"]):
                    payload["instruction"] = "本次返回的匹配项均不在授权范围内。"
                if search["status"] in {"ready", "disabled", "empty_catalog"}:
                    discovery["queries"][-1].update(catalog_hash=fingerprint, limit=proposal.limit, receipt={
                        key: value for key, value in payload.items() if key != "uses"
                    })
            # 缓存仅复用检索排名，不能重放旧的加载承诺。
            ranked = [key for key in payload["matched"] if execution.get(key) is not None]
            visible = {tool.safety.capability_id for tool in bound_capabilities(execution, discovery)}
            changes = activate_tools(execution, discovery, search_bindings(ranked, visible))
            payload.update(loaded=changes.loaded, deferred=changes.deferred)
            if changes.deferred:
                payload["instruction"] = "deferred 中的工具未加载。需要时用 task_describe_capability 指定 ID 加载。"
        else:
            capability_id = proposal.capability_id.strip()
            definition = broker.describe_capability(task, capability_id, available=available)
            in_scope = bool(definition and definition.get("in_scope"))
            event_type = "tool_describe"
            if definition is not None and in_scope:
                changes = activate_tools(execution, discovery, [capability_id], mode="describe")
                name = worker_tool_name(capability_id)
                if changes.loaded:
                    payload = {"ok": True, "capability_id": capability_id, "function_name": name, "loaded": True,
                               "descriptor_hash": definition["descriptor_hash"], "released": changes.released,
                               "instruction": f"{name} 的定义已加载，下一轮可以直接调用。"}
                else:
                    payload = control_error("tool_capacity", "definition_does_not_fit",
                                            "模型工具容量不足，无法加载该定义。请使用其他能力。")
            elif definition is not None:
                payload = control_error(
                    "capability_scope_denied", "capability_not_in_task_scope",
                    "请查找已授权的能力，或请用户调整授权范围。", summary=definition,
                )
            else:
                payload = control_error("unknown_capability", "unknown_capability",
                                        "请用 task_search_capabilities 查找当前可用的工具。")
            payload.update(capability_id=capability_id, found=definition is not None, in_scope=in_scope)
        from aiive.experience.capture import discovery_classification

        payload["experience_classification"] = discovery_classification(self.db, event_type, payload)
        task.task_state = merge_state(state, discovery)
        usage["discovery_steps"] = int(usage.get("discovery_steps", 0)) + 1
        task.usage = usage
        self.repo.append_event(task.id, event_type, payload, visibility="internal", run_id=run.id)
        # The next request already contains the schemas of loaded tools. Keep
        # full search diagnostics in the event, not in every subsequent prompt.
        receipt = {key: value for key, value in payload.items()
                   if key not in {"experience_classification", "uses", "matched", "matched_tools"}}
        if "matched_tools" in payload:
            receipt["matched_tools"] = [
                {key: item[key] for key in ("capability_id", "description", "in_scope")}
                for item in payload["matched_tools"] if item["capability_id"] not in payload["loaded"]
            ]
        return receipt

    # ------------------------------------------------------------------ 报告与收尾
    def _has_new_input(self, task: AgentTask, *, instructions_only: bool = False) -> bool:
        events = INSTRUCTION_EVENTS if instructions_only else (*INSTRUCTION_EVENTS, "watch_triggered", "watch_failed")
        return self.db.query(AgentTaskEvent.id).filter(
            AgentTaskEvent.task_id == task.id,
            AgentTaskEvent.event_type.in_(events),
            AgentTaskEvent.sequence > int((task.task_state or {}).get(SIGNAL_CURSOR_KEY) or 0),
        ).first() is not None

    def _finish_report(
        self, task: AgentTask, run: AgentRun, outcome: dict[str, Any], *, recovering: bool = False,
    ) -> dict[str, Any]:
        """Normal finish shares the decision transaction. Recheck only pre-upgrade pending reports."""
        from aiive.worker.outbox_execution_auth import require_execution_authorization

        require_execution_authorization()
        self.db.flush()
        self.repo.renew_run(run, lease_seconds=180)
        if task.status == TaskStatus.CANCELLED.value:
            self.repo.finish_run(run, status=RunStatus.INTERRUPTED.value, error="task_cancelled",
                                 token_usage=run.token_usage, model=run.model)
            self.db.commit()
            return {"status": task.status, "task_id": task.id}
        state = dict(task.task_state or {})
        state.pop("pending_report", None)
        task.task_state = state
        if self._has_new_input(task):
            self.repo.finish_run(run, summary={"continued": "new_task_input"}, token_usage=run.token_usage, model=run.model)
            self.repo.transition_task(task, TaskStatus.QUEUED.value)
            self.repo.enqueue_run(task, trigger="user_input")
            self.repo.checkpoint(task.id, reason="new_input_during_report")
            self.db.commit()
            return {"status": task.status, "task_id": task.id, "continued": True}
        from aiive.task_runtime.schemas import VerificationClaim
        from aiive.task_runtime.verification import verification_report, verify_finish

        claims = [VerificationClaim.model_validate(item) for item in outcome.get("verification_claims") or []]
        if recovering and outcome.get("status") == "succeeded":
            issues = verify_finish(self.db, task, claims, succeeded=True,
                                   evidence_refs=outcome.get("evidence_refs"), artifact_refs=outcome.get("artifact_refs"))
            if issues:
                self.repo.append_event(task.id, "verification_rejected", {"issues": issues},
                                       visibility="internal", run_id=run.id)
                ConversationStore(self.repo, task).note(
                    "【验收状态已变更】提交的结果未通过最终复核，请补充证据或修正完成状态。\n"
                    + json.dumps(issues, ensure_ascii=False),
                    kind="verification_changed",
                )
                self.repo.finish_run(run, summary={"verification_rejected": issues}, token_usage=run.token_usage, model=run.model)
                self.repo.transition_task(task, TaskStatus.QUEUED.value)
                self.repo.enqueue_run(task, trigger="verification_changed")
                self.repo.checkpoint(task.id, reason="verification_changed")
                self.db.commit()
                return {"status": task.status, "task_id": task.id, "continued": True}
        if outcome.get("stop_reason"):
            for ready in self.repo.ready_actions(task.id):
                self.repo.transition_action(ready, ActionStatus.INVALIDATED.value, error=outcome["stop_reason"])
        summary = outcome["summary"]

        return self._complete(
            task, run, status=outcome["status"], summary=summary,
            unresolved=outcome.get("unresolved"), risks=outcome.get("risks"),
            model=run.model, token_usage=run.token_usage, stop_reason=outcome.get("stop_reason"),
            evidence_refs=outcome.get("evidence_refs"), artifact_refs=outcome.get("artifact_refs"),
            verification=verification_report(task, claims),
        )

    def _validation_failed(self, task: AgentTask, run: AgentRun) -> dict[str, Any]:
        issues = ((task.task_state or {}).get("validation_feedback") or {}).get("issues", [])
        unresolved = ["agent_validation_exhausted", *[issue["code"] for issue in issues if "code" in issue]]
        return self._finish_report(task, run, {
            "status": "partial", "summary": "模型输出或工具参数校验纠错已耗尽。", "unresolved": unresolved,
            "stop_reason": "agent_validation_exhausted",
        })

    def _request_approval(
        self, task: AgentTask, run: AgentRun, action: AgentAction, *,
        token_usage: dict[str, int] | None = None, model: str | None = None,
    ) -> dict[str, Any]:
        action.requires_approval = True
        self.repo.transition_action(action, ActionStatus.AWAITING_APPROVAL.value)
        self.repo.transition_task(task, TaskStatus.BLOCKED_APPROVAL.value)
        self.repo.checkpoint(task.id, reason="blocked_approval", pending_action_refs=[action.id])
        approval = TaskApprovalService(self.db).create(task, action)
        self.repo.append_event(
            task.id, "task_blocked_approval",
            {
                "approval_id": approval.id, "action_id": action.id,
                "capability_id": action.capability_id, "arguments": action.arguments,
                "risk_level": action.risk_level, "preconditions": action.preconditions,
                "effects": action.effects,
            },
            visibility="conversation", run_id=run.id, action_id=action.id,
        )
        self.repo.finish_run(
            run, summary={"blocked": "approval", "approval_id": approval.id}, token_usage=token_usage, model=model,
        )
        self.db.commit()
        return {"status": task.status, "task_id": task.id, "approval_id": approval.id, "action_id": action.id}

    def _dispatch_independent_reads(self, task: AgentTask, run: AgentRun) -> int:
        from functools import partial

        from aiive.config import settings
        from aiive.worker.outbox_execution_auth import execute_parallel_reads

        bind = self.db.get_bind()
        if not isinstance(bind, Engine) or bind.dialect.name != "postgresql":
            return 0
        # Caller owns the task lock until the dispatch intent is committed.
        # Each reader owns an authorization connection and a dispatch session.
        # Leave overflow capacity for other jobs. The parent releases its connections before dispatch.
        pending = self.repo.ready_actions(task.id, limit=settings.db_pool_size // 2)
        if len(pending) < 2:
            return 0
        broker = CapabilityBroker(self.db)
        available = broker.available_registry(task)
        trust = ToolTrustPolicy.load(self.db, lock_for_dispatch=True)
        selected: list[AgentAction] = []
        for action in pending:
            if action.requires_approval or action.target_node_id:
                break
            prepared = broker.prepare(task, action.capability_id, action.arguments, available=available,
                                      trust=trust)
            registration = prepared.registration
            if (registration is None or not registration.definition.idempotent or prepared.decision.outcome != "allow"
                    or registration.safety.descriptor_hash != action.descriptor_hash
                    or registration.safety.writes_external_world or registration.safety.can_delete
                    or registration.safety.uses_network or registration.safety.can_access_secret
                    or not prepared.workspace_arguments):
                break
            # Two reads of the same file (e.g. different methods) do not conflict.
            # Stop at the first non-file operation; never move reads across a write.
            if not any(isinstance(prepared.workspace_arguments.get(name), str)
                       for name in registration.definition.path_parameters):
                break
            selected.append(action)
        if len(selected) < 2:
            return 0
        for action in selected:
            action.execution_run_id = run.id
            action.execution_token = str(uuid.uuid4())
            self.repo.transition_action(action, ActionStatus.DISPATCHED.value)
        task_id, run_id = task.id, run.id
        identities = [action.id for action in selected]
        self.db.commit()

        def execute(action_id: str) -> dict[str, Any]:
            with Session(bind) as child:
                child_task = child.get(AgentTask, task_id)
                child_run = child.get(AgentRun, run_id)
                child_action = child.get(AgentAction, action_id)
                if child_task is None or child_run is None or child_action is None:
                    raise RuntimeError("task_or_action_disappeared_after_dispatch")
                if child_action.status != ActionStatus.DISPATCHED.value or child_task.current_run_id != run_id:
                    raise TaskNotRunnableError("action_dispatch_owner_changed")
                try:
                    result = CapabilityBroker(child).dispatch(child_task, child_run, child_action, trust=trust)
                except Exception:
                    logger.exception("Read-only Action %s could not return a receipt", action_id)
                    return {"ok": False, "error": "read_receipt_unavailable", "error_type": "read_receipt_unavailable"}
                # A failed read cannot leave a mutation to reconcile.
                if outcome_is_unknown(result):
                    return {"ok": False, "error": "read_receipt_unavailable", "error_type": "read_receipt_unavailable"}
                return result

        results = execute_parallel_reads([partial(execute, identity) for identity in identities])
        for action, result in zip(selected, results, strict=True):
            self._persist_dispatch(task, run, action, result)
        return len(selected)

    def _dispatch_ready(
        self, task: AgentTask, run: AgentRun, action: AgentAction, *,
        token_usage: dict[str, int] | None = None, model: str | None = None,
    ) -> str | dict[str, Any]:
        self.repo.renew_run(run, lease_seconds=900)
        self.db.commit()
        broker = CapabilityBroker(self.db)
        # Serialize dispatch intent with cancellation using Task -> Action lock order.
        locked_task = self.repo.get_task(task.id, for_update=True)
        if locked_task is None:
            raise RuntimeError("task_missing")
        task = locked_task
        self.db.refresh(action)
        if task.status == TaskStatus.CANCELLED.value or action.status == ActionStatus.CANCELLED.value:
            # 派发时遇到已取消的路径：同样立即收尾，不留运行中的 Run。
            self.repo.finish_run(run, status=RunStatus.INTERRUPTED.value, error="task_cancelled",
                                 token_usage=run.token_usage, model=run.model)
            self.db.commit()
            return "terminal"
        if task.current_run_id != run.id or action.status != ActionStatus.READY.value:
            raise TaskNotRunnableError("action_dispatch_owner_changed")
        # One decision boundary for desktop, independent reads and serial actions.
        # send_input and parent replies use this same task lock.
        if self._has_new_input(task, instructions_only=True):
            self.repo.supersede_pending(task)
            self.db.commit()
            return "continue"
        if action.target_node_id and self._wait_for_desktop(task, run, action.target_node_id):
            return {"status": task.status, "task_id": task.id}
        if not action.requires_approval and not action.target_node_id and self._dispatch_independent_reads(task, run):
            return "continue"
        # Freeze the mode at dispatch intent. The broker still rechecks tool identity and execution constraints.
        trust = ToolTrustPolicy.load(self.db, lock_for_dispatch=True)
        prepared = broker.prepare(task, action.capability_id, action.arguments or {}, trust=trust)
        issues = broker.validate_preconditions(action, prepared)
        approvals = TaskApprovalService(self.db)
        pending = approvals.pending(action_id=action.id) if action.requires_approval else None
        if pending and pending.expires_at and as_utc(pending.expires_at) <= utcnow():
            issues.append("approval_expired")
        if pending and issues:
            approvals.close_at_dispatch(task, action, pending, trust=trust, error=";".join(issues))
        if issues:
            self.repo.transition_action(
                action, ActionStatus.INVALIDATED.value,
                error=";".join(issues), payload={"issues": issues, "outcome": "precondition_failed"},
            )
            self._record_tool_result(task, action)
            self.db.commit()
            return "continue"
        if (
            prepared.decision.outcome == "approval"
            and prepared.registration is not None
            and prepared.registration.safety.descriptor_hash == action.descriptor_hash
            and not broker.has_approval(action)
        ):
            return self._request_approval(task, run, action, token_usage=token_usage, model=model)
        if pending is not None:
            error = "" if (prepared.decision.outcome == "allow" and prepared.registration is not None
                           and prepared.registration.safety.descriptor_hash == action.descriptor_hash) else "approval_invalidated"
            approvals.close_at_dispatch(task, action, pending, trust=trust, error=error)
        action.execution_run_id = run.id
        action.execution_token = str(uuid.uuid4())
        self.repo.transition_action(action, ActionStatus.DISPATCHED.value)
        self.db.commit()
        # Observe the interval of a local mutation, never the whole time spent
        # waiting for CI. Another task can legitimately keep editing meanwhile.
        publication = (task.task_state or {}).get("github_publication") or {}
        observe = (not task_checkout(task) and publication.get("tree") and prepared.registration is not None
                   and prepared.registration.safety.writes_external_world
                   and not action.target_node_id and action.capability_id != "publish_task_pr")
        before = dev_checkout.development_baseline() if observe else {}
        result = broker.dispatch(task, run, action, trust=trust)
        edits = None
        if before:
            edits = dev_checkout.publication_edits(
                publication.get("post_publish_edits") or {}, before, dev_checkout.development_baseline(),
            )
        return self._persist_dispatch(task, run, action, result, edits=edits)

    def _persist_dispatch(
        self, task: AgentTask, run: AgentRun, action: AgentAction, result: dict[str, Any], *,
        edits: dict[str, str | None] | None = None,
    ) -> str:
        # Broker 会 commit/reload 边界，重新绑定实体。
        refreshed_task = self.repo.get_task(task.id, for_update=True)
        if refreshed_task is None:
            from aiive.task_runtime.read_repository import TaskContentUnavailable

            raise TaskContentUnavailable("task_unavailable_after_dispatch")
        refreshed_action = self.db.get(AgentAction, action.id)
        if refreshed_action is None:
            raise TaskNotRunnableError("action_disappeared_after_dispatch")
        self.db.refresh(refreshed_task)
        self.db.refresh(refreshed_action)
        if (refreshed_task.current_run_id != run.id or refreshed_action.execution_run_id != run.id
                or refreshed_action.status not in {ActionStatus.DISPATCHED.value, ActionStatus.RUNNING.value}):
            raise TaskNotRunnableError("action_dispatch_owner_changed")
        task = refreshed_task
        action = refreshed_action
        if edits is not None:
            state = task.task_state or {}
            task.task_state = {**state, "github_publication": {
                **state["github_publication"], "post_publish_edits": edits,
            }}
        outcome = action_outcome(result)
        if outcome == "invalidated" and action.status == ActionStatus.RUNNING.value:
            outcome = "failed"
        error_type = str(result.get("error_type", ""))
        if action.capability_id in {"publish_task_pr", "get_task_pr_status"} and outcome == "succeeded":
            payload = result.get("result") or {}
            state = task.task_state or {}
            publication = dict(state.get("github_publication") or {})
            if payload.get("head") and action.capability_id == "publish_task_pr":
                publication = {k: payload.get(k) for k in (
                    "repository", "number", "head", "state", "ci", "source_commit", "patch_sha256", "tree", "paths", "local_tree",
                )}
                publication.update(action_id=action.id, published_at=utcnow().isoformat())
            elif (payload.get("head") and publication
                  and all(payload.get(k) == publication.get(k) for k in ("repository", "number"))):
                same_head = payload["head"] == publication.get("head")
                publication["current_head"] = payload["head"]
                publication["ci"] = payload.get("ci") if same_head else "head_changed"
                publication["state"] = payload.get("state")
            if publication:
                if publication.get("state") == "closed":
                    publication["ci"] = "pull_request_closed"
                publication.pop("next_check", None)
                task.task_state = {**state, "github_publication": publication}
        if outcome == "succeeded" and action.capability_id in {"promote_slot", "run_selfdev_repair"}:
            payload = result.get("result") or {}
            promotion = payload.get("promotion") if action.capability_id == "run_selfdev_repair" else payload
            if isinstance(promotion, dict) and promotion.get("ok"):
                task.task_state = {**(task.task_state or {}), "promotion_completed": True}
        if outcome == "succeeded" and action.capability_id == "rollback_slot":
            rollback = result.get("result") or {}
            if rollback.get("ok") and rollback.get("rolled_back_to"):
                requested = rollback.get("status") == "switch_requested"
                if not requested or rollback.get("request_id"):
                    task.task_state = {**(task.task_state or {}), "rollback_accepted": True}
        if outcome == "succeeded":
            evidence = self.evidence.capture_result(
                self.db, task_id=task.id, run_id=run.id, action=action, result=result,
            )
            self.repo.transition_action(
                action, ActionStatus.SUCCEEDED.value,
                payload={"evidence_id": evidence.id, "summary": evidence.summary},
            )
            self._record_tool_result(task, action)
            self.repo.checkpoint(task.id, reason="action_succeeded")
            self.db.commit()
            return "continue"
        if outcome == "unknown":
            if action.capability_id == "run_shell":
                self.evidence.capture_result(
                    self.db, task_id=task.id, run_id=run.id, action=action, result=result, kind="tool_error",
                )
            self.repo.transition_action(
                action, ActionStatus.UNKNOWN.value,
                error=str(result.get("error", "execution_unknown")),
                payload={"outcome": "execution_unknown", "classification": "unknown", "error_type": error_type},
            )
            if task.status == TaskStatus.CANCELLED.value:
                self.repo.finish_run(
                    run, status=RunStatus.INTERRUPTED.value,
                    summary={"cancelled_with_unknown_action": action.id}, error="task_cancelled",
                )
                self.repo.checkpoint(
                    task.id, reason="cancelled_execution_unknown", pending_action_refs=[action.id],
                )
                self.db.commit()
                return "terminal"
            self.repo.transition_task(
                task, TaskStatus.RECONCILING.value, event_type="task_reconciling",
                event_payload={"action_id": action.id, "node_id": action.target_node_id},
                visibility="conversation",
            )
            self.repo.finish_run(run, summary={"blocked": "reconciliation", "action_id": action.id})
            self.repo.checkpoint(task.id, reason="execution_unknown", pending_action_refs=[action.id])
            self.db.commit()
            return "blocked"
        if outcome == "cancelled":
            self.repo.transition_action(
                action, ActionStatus.CANCELLED.value, error=str(result.get("error") or "execution_cancelled"),
            )
        elif outcome == "invalidated":
            self.repo.transition_action(
                action, ActionStatus.INVALIDATED.value,
                error=str(result.get("error", "precondition_failed")),
                payload={"outcome": "precondition_failed", "error_type": error_type},
            )
        else:
            category = {
                "unknown_tool": "capability_unavailable", "capability_disabled": "capability_unavailable",
                "policy_denied": "policy_denied", "access_denied": "policy_denied",
                "invalid_tool_arguments": "invalid_tool_arguments", "precondition_failed": "precondition_failed",
                "descriptor_changed": "definition_changed",
            }.get(error_type, "precondition_failed" if error_type.startswith("precondition_") else "execution_failed")
            if category == "execution_failed":
                usage = dict(task.usage or {})
                usage["tool_failures"] = int(usage.get("tool_failures", 0)) + 1
                task.usage = usage
            evidence = self.evidence.capture_result(
                self.db, task_id=task.id, run_id=run.id, action=action, result=result, kind="tool_error",
            )
            self.repo.transition_action(
                action, ActionStatus.FAILED.value,
                error=str(result.get("error", "execution_failed")),
                payload={
                    "evidence_id": evidence.id, "error_type": error_type, "outcome": category,
                    # 失败与"是否已产生外部影响"是两个独立事实，事件里都要保留。
                    "outcome_known": bool(result.get("outcome_known", True)),
                    "side_effect_started": bool(result.get("side_effect_started", False)),
                },
            )
        self._record_tool_result(task, action)
        self.repo.checkpoint(task.id, reason="action_failed")
        self.db.commit()
        return "continue"

    def _complete(
        self,
        task: AgentTask,
        run: AgentRun | None,
        *,
        status: Literal["succeeded", "partial", "failed"],
        summary: str,
        unresolved: list[str] | None = None,
        risks: list[str] | None = None,
        model: str | None = None,
        token_usage: dict[str, int] | None = None,
        failed_run: bool = False,
        stop_reason: str | None = None,
        evidence_refs: list[str] | None = None,
        artifact_refs: list[str] | None = None,
        verification: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        task = self.db.get(AgentTask, task.id) or task
        verified_switch = None
        if status == "succeeded" and run is not None:
            from aiive.supervisor.promotion_status import promotion_status
            from aiive.task_runtime.watchers import WatcherService

            switches = self.db.query(AgentAction).filter(
                AgentAction.task_id == task.id, AgentAction.capability_id.in_(["promote_slot", "rollback_slot", "run_selfdev_repair"]),
                AgentAction.status == ActionStatus.SUCCEEDED.value,
            ).order_by(AgentAction.sequence.desc())
            # 旧版 repair 可以发起部署。新版纯测试回执不能覆盖此前尚待确认的切换请求。
            latest = next((row for row in switches if row.capability_id != "run_selfdev_repair"
                           or (row.result_summary or {}).get("promotion_request_id")
                           or (row.result_summary or {}).get("deployment_confirmation_required")), None)
            deployment = (latest.result_summary or {}) if latest else {}
            request = deployment.get("promotion_request_id")
            if not isinstance(request, str) and deployment.get("deployment_confirmation_required"):
                status = "partial"
                summary = f"发布槽位已切换，当前服务运行版本待确认。\n\nWorker 提交的内容如下。\n\n{summary}"
                unresolved = [*(unresolved or []), "active_process_requires_verification"]
            if isinstance(request, str) and latest is not None:
                promotion = promotion_status(request)
                if promotion in {"requested", "observing"}:
                    started = latest.completed_at or utcnow()
                    if started.tzinfo is None:
                        started = started.replace(tzinfo=timezone.utc)
                    deadline = started + timedelta(minutes=20)
                    if utcnow() < deadline:
                        WatcherService(self.db).wait_for_promotion(task, request, deadline)
                        self.repo.transition_task(task, TaskStatus.BLOCKED_USER.value, event_type="task_watching",
                                                  event_payload={"reason": "awaiting_promotion_result"}, visibility="conversation")
                        self.repo.finish_run(run, summary={"blocked": "promotion", "request_id": request},
                                             token_usage=token_usage, model=model)
                        self.repo.checkpoint(task.id, reason="awaiting_promotion_result")
                        self.db.commit()
                        return {"status": task.status, "task_id": task.id, "promotion": promotion}
                rollback = latest.capability_id == "rollback_slot"
                if promotion == ("rolled_back" if rollback else "promoted"):
                    verified_switch = latest
                else:
                    status = "partial"
                    notice = "回滚未获确认。" if rollback else {
                        "rolled_back": "部署已回滚。",
                        "failed": "部署未完成。",
                    }.get(promotion, "修复结果已保留，部署结果仍待确认。")
                    summary = f"{notice}\n\nWorker 提交的内容如下。\n\n{summary}"
                    unresolved = [*(unresolved or []), f"rollback_{promotion}" if rollback else f"promotion_{promotion}"]
        if run is not None and task.status == TaskStatus.QUEUED.value:
            self.repo.transition_task(task, TaskStatus.DISPATCHING.value)
            self.repo.transition_task(task, TaskStatus.RUNNING.value)
        from aiive.task_runtime.read_repository import TaskReadRepository

        reader = TaskReadRepository(self.db)
        evidence_ids = evidence_refs or reader.report_refs(task.id, TaskEvidence)
        from aiive.task_runtime.subagents import adopt_deliveries

        selected = adopt_deliveries(self.repo, task, artifact_refs or [], verification or [])
        artifact_ids = selected or reader.report_refs(task.id, TaskArtifact)
        succeeded = self.db.query(AgentAction).filter(
            AgentAction.task_id == task.id, AgentAction.status == ActionStatus.SUCCEEDED.value,
        ).count()
        state = task.task_state or {}
        workspace = task_checkout(task)
        if state.get("development_baseline"):
            development = dev_checkout.development_status(workspace) if workspace else dev_checkout.development_status()
            state = {**state, "development_result": dev_checkout.task_changes(state["development_baseline"], development)}
        if status == "succeeded" and workspace:
            from aiive.selfdev.git_candidate import MergeConflict

            try:
                integrated = dev_checkout.integrate(workspace, task.id, (state.get("github_publication") or {}).get("local_tree") or "")
                state = {**state, "development_workspace": {**workspace, **integrated}}
                self.repo.append_event(task.id, "development_integrated", integrated, visibility="task")
            except (MergeConflict, ValueError, OSError, subprocess.SubprocessError) as error:
                logger.warning("Preserving development workspace for %s", task.id, exc_info=True)
                reason = str(error) if isinstance(error, (MergeConflict, ValueError)) else type(error).__name__
                status = "partial"
                unresolved = [*(unresolved or []), "development_integration_pending"]
                summary = f"开发成果尚未合入本地开发分支，已保留任务目录。{reason}\n\n{summary}"
        task.task_state = state
        report = TaskReport(
            status=status, summary=summary, completed_actions=succeeded,
            evidence_refs=evidence_ids, artifact_refs=artifact_ids,
            risks=list(dict.fromkeys(risks or [])),
            unresolved=list(dict.fromkeys(unresolved or [])),
            stop_reason=stop_reason,
            verification=verification or [],
        ).model_dump(mode="json", exclude_none=True)
        self.repo.transition_task(task, TaskStatus.VERIFYING.value)
        final_status = {
            "succeeded": TaskStatus.SUCCEEDED.value,
            "partial": TaskStatus.PARTIAL.value,
            "failed": TaskStatus.FAILED.value,
        }[status]
        self.repo.transition_task(
            task, final_status, report=report,
            event_type="task_completed", event_payload=report, visibility="conversation",
        )
        if run is not None:
            self.repo.finish_run(
                run,
                status=RunStatus.FAILED.value if status == "failed" or failed_run else RunStatus.COMPLETED.value,
                summary=report, token_usage=token_usage, model=model,
                error=summary if status == "failed" or failed_run else None,
            )
        if status == "succeeded" and verification:
            from aiive.task_runtime.verification import task_contract

            criteria = task_contract(task).criteria
            required = {c.id for c in criteria if c.required}
            objective = {c["criterion_id"] for c in verification if c.get("refs") and c["method"] not in {"agent_judgment", "test"}}
            # Unstructured requirements and test intent are evaluated by the Worker.
            acceptance = (task.task_brief or {}).get("acceptance_criteria") or []
            covered = {c.acceptance_index for c in criteria if c.id in objective}
            if required and required <= objective and set(range(1, len(acceptance) + 1)) <= covered:
                self.repo.append_event(task.id, "task_outcome_verified", {
                    "method": "objective_acceptance", "criteria": sorted(required),
                }, run_id=run.id if run else None, visibility="internal")
        if status == "succeeded" and verified_switch is not None:
            method = "confirmed_rollback" if verified_switch.capability_id == "rollback_slot" else "confirmed_promotion"
            self.repo.append_event(
                task.id, "task_outcome_verified", {"method": method},
                action_id=verified_switch.id, run_id=run.id if run else None, visibility="internal",
            )
        self.repo.checkpoint(task.id, reason=f"completed_{status}")
        from aiive.experience.capture import enqueue_capture

        enqueue_capture(self.db, task=task, trace_id=task.id)
        self.db.commit()
        if workspace and status == "succeeded":
            workspaces.release(task)
        return {"status": task.status, "task_id": task.id, "report": report}

    @staticmethod
    def _merge_usage(left: dict[str, int], right: dict[str, int]) -> dict[str, int]:
        merged = dict(left)
        for key, value in right.items():
            old = int(merged.get(key, 0))
            merged[key] = max(old, value) if key == "peak_input_tokens" else old + int(value or 0)
        return merged

    def _wait_for_desktop(self, task: AgentTask, run: AgentRun, node_id: str) -> bool:
        from aiive.db.models import DesktopNode
        from aiive.desktop.connection_manager import desktop_connection_manager

        if node_id and desktop_connection_manager.is_connected(node_id):
            return False
        # Serialize the blocked transition with the hello transaction that wakes this node's tasks.
        self.db.query(DesktopNode.id).filter_by(id=node_id).with_for_update().first()
        if node_id and desktop_connection_manager.is_connected(node_id):
            return False
        self.repo.transition_task(task, TaskStatus.BLOCKED_NODE.value, event_type="task_blocked_node",
                                  event_payload={"node_id": node_id})
        self.repo.finish_run(run, summary={"waiting_for_node": node_id})
        self.repo.checkpoint(task.id, reason="waiting_for_node")
        self.db.commit()
        return True
