"""Check objective completion claims against stored receipts and resource state."""
from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy.orm import Session

from aiive.db.models import AgentAction, AgentTask, TaskEvidence
from aiive.task_runtime.evidence import ArtifactStore, EvidenceStore
from aiive.task_runtime.read_repository import TaskReadRepository
from aiive.task_runtime.schemas import VerificationClaim, VerificationContract, VerificationCriterion


def _read_receipt(reader: TaskReadRepository, evidence: TaskEvidence) -> dict[str, Any]:
    if evidence.kind not in {"tool_result", "desktop_reconciliation"} or evidence.content_size > 1_048_576:
        return {}
    data, more = EvidenceStore.read(reader.db, evidence, 0, 1_048_576)
    parsed = json.loads(data) if not more else None
    if not isinstance(parsed, dict) or parsed.get("ok") is not True or parsed.get("outcome_known") is False:
        return {}
    result = parsed.get("result")
    if isinstance(result, dict) and (
        result.get("ok") is False or result.get("status") in {"starting", "running", "unknown", "interrupted"}
    ):
        return {}
    return parsed


def _background_test_action(reader: TaskReadRepository, poll: AgentAction, session_id: str) -> AgentAction | None:
    rows = reader.db.query(AgentAction, TaskEvidence).join(
        TaskEvidence, TaskEvidence.action_id == AgentAction.id,
    ).filter(
        AgentAction.task_id == poll.task_id, AgentAction.capability_id == "run_shell", AgentAction.status == "succeeded",
        AgentAction.sequence < poll.sequence, TaskEvidence.kind == "tool_result",
    ).order_by(AgentAction.sequence.desc())
    for action, evidence in rows:
        if (not action.arguments.get("background")
                or not reader.visible_child("agent_action", action) or not reader.get_evidence(poll.task_id, evidence.id)):
            continue
        data, more = EvidenceStore.read(reader.db, evidence, 0, 4096)
        receipt = json.loads(data) if not more else {}
        result = receipt.get("result")
        if (receipt.get("ok") is True and receipt.get("outcome_known") is not False and isinstance(result, dict)
                and result.get("session_id") == session_id):
            return action
    return None


def _test_passed(
    reader: TaskReadRepository, action: AgentAction, receipt: dict[str, Any], capability_id: str,
) -> bool:
    result = receipt.get("result")
    if not isinstance(result, dict) or result.get("ok") is False:
        return False
    if action.capability_id == "run_selfdev_repair":
        if capability_id not in {"", action.capability_id}:
            return False
        report = result.get("targeted_test_report")
        if not isinstance(report, dict) or report.get("ok") is not True:
            return False
        if not any(isinstance(row, dict) and row.get("result") == "passed"
                   for row in report.get("results") or []):
            # No mapped test, all skipped/deferred and empty changes are not evidence.
            return False
        # Legacy repair-loop receipts carry a deployment gate; worker test receipts do not.
        if "gate" in result:
            gate = result["gate"]
            return isinstance(gate, dict) and gate.get("ok") is True
        return True
    if action.capability_id == "shell_session":
        identity = result.get("session_id")
        if (capability_id not in {"", "run_shell", "shell_session"} or not isinstance(identity, str)
                or identity != action.arguments.get("session_id") or result.get("status") != "finished"
                or result.get("command_ok") is not True):
            return False
        origin = _background_test_action(reader, action, identity)
        if origin is None:
            return False
        action = origin
    elif (action.capability_id not in {"run_shell", "desktop_exec"} or action.arguments.get("background")
          or capability_id not in {"", action.capability_id}):
        return False
    command = str(action.arguments.get("command") or "").strip()
    code = result.get("exit_code")
    flags = {token.split("=", 1)[0] for token in command.split() if token.startswith("-")}
    output = str(result.get("stdout") or "") + str(result.get("stderr") or "")
    return (
        type(code) is int and code == 0
        and not any(result.get(key) for key in ("timed_out", "timeout", "cancelled"))
        and not flags & {"-h", "--help", "--version", "--collect-only", "--co", "--no-run", "--list", "-list"}
        and not re.search(r"\b(?:ran 0 tests|no tests (?:ran|found)|0 tests (?:passed|run))\b", output, re.IGNORECASE)
        and bool(re.fullmatch(
            r"(?:python(?:3)? -m (?:pytest|unittest)|pytest|(?:npm|pnpm) (?:test|run test(?::[\w-]+)?)|"
            + r"node --test|cargo test|go test|dotnet test)(?: [\w./:=*+-]+)*", command,
        ))
    )

def _successful_action(
    reader: TaskReadRepository, task_id: str, identity: str | None, capability_id: str,
) -> AgentAction | None:
    action = reader.db.get(AgentAction, identity) if identity else None
    if (action is not None and action.task_id == task_id and action.status == "succeeded"
            and (not capability_id or capability_id == action.capability_id)
            and reader.visible_child("agent_action", action)):
        return action
    return None


def valid_verification_reference(reader: TaskReadRepository, task_id: str, criterion: VerificationCriterion, identity: str) -> bool:
    try:
        if criterion.verification == "artifact":
            artifact = reader.get_artifact(task_id, identity)
            if artifact is None:
                return False
            if not _successful_action(
                reader, task_id, artifact.action_id, criterion.capability_id,
            ):
                return False
            ArtifactStore.read(reader.db, artifact, 0, 1)
            return True
        evidence = reader.get_evidence(task_id, identity)
        if evidence is None or evidence.kind in {"tool_error", "user_reconciliation"}:
            return False
        capability = "" if criterion.verification == "test" else criterion.capability_id
        action = _successful_action(reader, task_id, evidence.action_id, capability)
        if action is None:
            return False
        if criterion.verification == "evidence":
            EvidenceStore.read(reader.db, evidence, 0, 1)
            return True
        receipt = _read_receipt(reader, evidence)
        if not receipt:
            return False
        result = receipt.get("result")
        if isinstance(result, dict) and action.capability_id in {"run_shell", "desktop_exec", "shell_session"}:
            if result.get("exit_code") not in {None, 0} or result.get("command_ok") is False:
                return False
        return criterion.verification != "test" or _test_passed(reader, action, receipt, criterion.capability_id)
    except (OSError, ValueError, TypeError, RuntimeError, AttributeError):
        return False


def task_contract(task: AgentTask) -> VerificationContract:
    return VerificationContract.model_validate((task.task_brief or {}).get("verification_contract") or {})


def verification_report(task: AgentTask, claims: list[VerificationClaim]) -> list[dict[str, Any]]:
    criteria = {item.id: item for item in task_contract(task).criteria}
    return [{
        "criterion_id": claim.criterion_id, "acceptance_index": criteria[claim.criterion_id].acceptance_index,
        "method": criteria[claim.criterion_id].verification,
        **({"rationale": claim.rationale} if criteria[claim.criterion_id].verification == "agent_judgment"
           else {"refs": claim.refs}),
    } for claim in claims if claim.criterion_id in criteria]


def _resource_issues(task: AgentTask) -> list[str]:
    """仅检查用户显式请求的独立交付动作是否完成；本地开发不依赖任何工作区回执。"""
    initial = (task.task_brief or {}).get("initial_input") or {}
    state = task.task_state or {}
    if initial.get("publish_pr_requested"):
        publication = state.get("github_publication") or {}
        if not publication.get("head"):
            return ["github_publication_missing:publish_task_pr"]
        if publication.get("ci") != "passed":
            return [f"github_ci_{publication.get('ci') or 'unchecked'}:get_task_pr_status"]
    if initial.get("promote_requested") and not state.get("promotion_completed"):
        return ["promotion_missing:promote_slot"]
    if initial.get("rollback_requested") and not state.get("rollback_accepted"):
        return ["rollback_missing:rollback_slot"]
    return []


def verify_finish(
    db: Session, task: AgentTask, claims: list[VerificationClaim], *, succeeded: bool, require_acceptance: bool = True,
) -> list[str]:
    if db.query(AgentAction.id).filter(
        AgentAction.task_id == task.id, AgentAction.status == "unknown",
    ).first():
        return ["unresolved_unknown_action"]
    contract = task_contract(task)
    by_id = {criterion.id: criterion for criterion in contract.criteria}
    submitted = set()
    issues = []
    reader = TaskReadRepository(db)
    for claim in claims:
        criterion = by_id.get(claim.criterion_id)
        if criterion is None:
            issues.append(f"unknown_criterion:{claim.criterion_id}")
            continue
        if criterion.id in submitted:
            issues.append(f"duplicate_verification_claim:{criterion.id}")
        elif criterion.verification == "agent_judgment":
            if claim.rationale.strip() and not claim.refs:
                submitted.add(criterion.id)
            else:
                issues.append(f"agent_judgment_rationale_required:{criterion.id}")
        elif claim.refs and all(valid_verification_reference(reader, task.id, criterion, ref) for ref in claim.refs):
            submitted.add(criterion.id)
        else:
            issues.append(f"invalid_verification_reference:{criterion.id}")
    if not succeeded or not require_acceptance:
        return issues
    acceptance = (task.task_brief or {}).get("acceptance_criteria") or []
    covered = {item.acceptance_index for item in contract.criteria if item.required}
    issues.extend(f"acceptance_contract_missing:{index}" for index in range(1, len(acceptance) + 1) if index not in covered)
    issues.extend(f"required_criterion_missing:{item.id}" for item in contract.criteria
                  if item.required and item.id not in submitted)
    progress = (task.task_state or {}).get("attachment_processing") or {}
    images = (task.task_state or {}).get("attachment_image_receipts") or {}
    for identity in (task.task_state or {}).get("required_attachment_ids") or []:
        item = progress.get(identity) or {}
        count = item.get("total_chunks", 0)
        if identity not in images and (not count or count != item.get("next_chunk_index")
                                      or count != item.get("processed_chunk_count")):
            issues.append(f"attachment_processing_incomplete:{identity}")
    required = set((task.task_brief or {}).get("required_capabilities") or [])
    if required:
        executed = {row[0] for row in db.query(AgentAction.capability_id).filter(
            AgentAction.task_id == task.id, AgentAction.status == "succeeded", AgentAction.capability_id.in_(required),
        )}
        issues.extend(f"required_capability_receipt_missing:{identity}" for identity in sorted(required - executed))
    return [*issues, *_resource_issues(task)]
