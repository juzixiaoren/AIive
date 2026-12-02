"""Check objective completion claims against stored receipts and resource state."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from aiive.db.models import AgentAction, AgentTask
from aiive.task_runtime.evidence import ArtifactStore, EvidenceStore
from aiive.task_runtime.read_repository import TaskReadRepository
from aiive.task_runtime.schemas import VerificationClaim, VerificationContract, VerificationCriterion
from aiive.task_runtime.workspace import changes, inventory, local_workspace, read_metadata, snapshot_hash


def _test_passed(action: AgentAction, receipt: dict[str, Any]) -> bool:
    result = receipt.get("result") or {}
    if not isinstance(result, dict):
        return False
    if action.capability_id == "run_selfdev_repair":
        report = result.get("targeted_test_report") or result.get("tests") or {}
        return isinstance(report, dict) and report.get("ok") is True and bool(report.get("results"))
    if action.capability_id in {"run_shell", "desktop_exec"}:
        command = str(action.arguments.get("command") or "")
        return result.get("exit_code") == 0 and bool(re.fullmatch(
            r"(?:python(?:3)? -m (?:pytest|unittest)|pytest|npm (?:test|run test)|pnpm test|cargo test|go test)(?: [\w./:=*+-]+)*",
            command.strip(),
        ))
    return False


def _valid_reference(reader: TaskReadRepository, task_id: str, criterion: VerificationCriterion, identity: str) -> bool:
    try:
        if criterion.verification == "artifact":
            artifact = reader.get_artifact(task_id, identity)
            if artifact is None:
                return False
            if criterion.capability_id:
                action = reader.db.get(AgentAction, artifact.action_id) if artifact.action_id else None
                if (action is None or action.task_id != task_id or action.status != "succeeded"
                        or action.capability_id != criterion.capability_id
                        or not reader.visible_child("agent_action", action)):
                    return False
            ArtifactStore.read(reader.db, artifact, 0, 1)
            return True
        evidence = reader.get_evidence(task_id, identity)
        if evidence is None:
            return False
        if criterion.verification == "evidence" and not criterion.capability_id:
            EvidenceStore.read(reader.db, evidence, 0, 1)
            return True
        action = reader.db.get(AgentAction, evidence.action_id) if evidence.action_id else None
        if (action is None or action.task_id != task_id or action.status != "succeeded"
                or (criterion.capability_id and criterion.capability_id != action.capability_id)
                or not reader.visible_child("agent_action", action)):
            return False
        if criterion.verification == "test" and evidence.content_size > 1_048_576:
            return False
        data, more = EvidenceStore.read(reader.db, evidence, 0, 1_048_576 if criterion.verification == "test" else 1)
        return criterion.verification != "test" or (not more and _test_passed(action, json.loads(data)))
    except (OSError, ValueError, TypeError, RuntimeError):
        return False


def verified_delivery(db: Session, task: AgentTask, digest: str) -> bool:
    """Accept a visible repair receipt for this exact task snapshot."""
    delivery = (task.task_state or {}).get("workspace_delivery") or {}
    if not delivery.get("verified") or delivery.get("hash") != digest:
        return False
    reader = TaskReadRepository(db)
    query = db.query(AgentAction).filter_by(task_id=task.id, capability_id="run_selfdev_repair", status="succeeded")
    if delivery.get("action_id"):
        query = query.filter_by(id=delivery["action_id"])
    action = query.order_by(AgentAction.sequence.desc()).first()
    if action is None or not reader.visible_child("agent_action", action):
        return False
    for record in action.evidence_refs or []:
        identity = record.get("evidence_id")
        if identity and reader.get_evidence(task.id, identity) is not None:
            return True
    return False


def _resource_issues(task: AgentTask, db: Session | None = None) -> list[str]:
    workspace = local_workspace(task)
    initial = (task.task_brief or {}).get("initial_input") or {}
    state = task.task_state or {}
    requested = initial.get("publish_pr_requested") or initial.get("promote_requested")
    if not workspace.get("protected_source") or workspace.get("isolation") != "git_worktree":
        return ["protected_workspace_required"] if requested else []
    try:
        path = Path(workspace["path"])
        metadata = read_metadata(path)
        files = inventory(path, git=metadata["git"])
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return ["protected_workspace_snapshot_unavailable"]
    if not changes(path, metadata, files):
        return ["github_no_task_changes"] if initial.get("publish_pr_requested") else (
            ["promotion_requires_candidate_changes"] if initial.get("promote_requested") else [])
    delivery = state.get("workspace_delivery") or {}
    digest = snapshot_hash(files)
    if (not delivery.get("verified") or delivery.get("hash") != digest
            or (db is not None and not verified_delivery(db, task, digest))):
        return ["workspace_candidate_unverified:run_selfdev_repair"]
    if initial.get("publish_pr_requested"):
        publication = state.get("github_publication") or {}
        if publication.get("hash") != digest or not publication.get("head"):
            return ["workspace_publication_missing:publish_task_pr"]
        if publication.get("ci") != "passed":
            return [f"github_ci_{publication.get('ci') or 'unchecked'}:get_task_pr_status"]
    if initial.get("promote_requested") and state.get("promotion_workspace_hash") != digest:
        return ["workspace_promotion_missing:promote_slot"]
    return []


def verify_finish(
    db: Session, task: AgentTask, claims: list[VerificationClaim], *, succeeded: bool,
) -> list[str]:
    if db.query(AgentAction.id).filter(
        AgentAction.task_id == task.id, AgentAction.status == "unknown",
    ).first():
        return ["unresolved_unknown_action"]
    contract = VerificationContract.model_validate((task.task_brief or {}).get("verification_contract") or {})
    by_id = {criterion.id: criterion for criterion in contract.criteria}
    submitted = set()
    issues = []
    reader = TaskReadRepository(db)
    for claim in claims:
        criterion = by_id.get(claim.criterion_id)
        if criterion is None:
            issues.append(f"unknown_criterion:{claim.criterion_id}")
            continue
        if all(_valid_reference(reader, task.id, criterion, ref) for ref in claim.refs):
            submitted.add(criterion.id)
        else:
            issues.append(f"invalid_verification_reference:{criterion.id}")
    if not succeeded:
        return issues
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
    return [*issues, *_resource_issues(task, db)]
