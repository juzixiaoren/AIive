"""Tool observations and conservative links between separate Main model decisions."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from itertools import groupby
from typing import Any

from aiive.db.models import Event
from aiive.runtime.message_normalizer import tool_result_content
from aiive.runtime.tool_events import parse_tool_execution_receipt, summarize_tool_receipt

TOOL_SIGNAL_KINDS = frozenset({"tool_failure", "tool_recovery", "tool_retry", "tool_unknown"})
_EXECUTED = frozenset({"completed", "succeeded", "failed", "execution_unknown"})
_SUBJECT_FIELDS = ("query", "url", "path", "file_path", "task_id", "episode_id", "attachment_id", "command")
_MAX_ATTEMPTS = 10


def _batch(event: Event) -> int | None:
    value = event.payload.get("batch_index")
    return value if type(value) is int and value >= 0 else None


def _key(event: Event) -> tuple[int | None, str]:
    return _batch(event), str(event.payload.get("tool_call_id") or "")


def summarize_attempt(event: Event) -> dict[str, Any] | None:
    payload = event.payload
    if (event.event_type != "tool_result" or payload.get("protocol_only") or payload.get("interrupted")
            or payload.get("cancelled") or payload.get("status") not in _EXECUTED or not payload.get("name")):
        return None
    name = str(payload["name"])[:128]
    raw = payload.get("result")
    receipt = parse_tool_execution_receipt(tool_result_content(raw, name))
    observed = payload.get("tool_observation")
    if not isinstance(observed, dict):
        # Old records preserve the outer status even when their raw result was referenced or truncated.
        status = receipt.status if receipt.status != "completed" else str(payload["status"])
        if payload["status"] == "execution_unknown":
            status = "execution_unknown"
        observed = summarize_tool_receipt(replace(receipt, status=status))
    if observed.get("status") == "not_executed":
        return None
    status = receipt.status if receipt.status != "completed" else payload["status"]
    if payload["status"] == "execution_unknown":
        status = "execution_unknown"
    attempt = {"source": event.id, "tool": name, "result": status, "sequence": event.turn_event_index,
               "batch_index": _batch(event), "batch_position": payload.get("batch_position")}
    attempt.update({key: observed[key] for key in ("error_type", "error", "summary") if key in observed})
    observed_started = observed.get("side_effect_started")
    if receipt.side_effect_started is True or observed_started is True:
        attempt["side_effect_started"] = True
    elif receipt.side_effect_started is False or observed_started is False:
        attempt["side_effect_started"] = False
    return attempt


def paired(call: Event, result: Event) -> bool:
    return (call.turn_event_index is not None and result.turn_event_index is not None
            and call.event_type == "tool_call" and call.thread_id == result.thread_id and call.turn_id == result.turn_id
            and call.turn_event_index < result.turn_event_index and bool(_key(call)[1]) and _key(call) == _key(result)
            and call.payload.get("name") == result.payload.get("name") and not call.payload.get("protocol_only"))


def _same_subject(one: Event, other: Event) -> bool:
    first, second = one.payload.get("params"), other.payload.get("params")
    if not isinstance(first, dict) or not isinstance(second, dict):
        return False
    same_tool = one.payload["name"] == other.payload["name"]
    if same_tool and first == second:
        return True
    if not (one.payload.get("read_only") is True and other.payload.get("read_only") is True):
        return False

    def subject(params: dict[str, Any]) -> dict[str, str]:
        return {key: value.strip() for key in _SUBJECT_FIELDS
                if isinstance(value := params.get(key), str) and value.strip()}

    known = subject(first)
    return bool(known) and known == subject(second)


def clean_failure(attempt: dict[str, Any], call: Event) -> bool:
    if attempt["result"] != "failed":
        return False
    started = attempt.get("side_effect_started")
    # Older records may lack the flag. Read-only registration is independent evidence.
    return started is False or (started is None and call.payload.get("read_only") is True)


def recovery_link(failure: Event, failure_call: Event, replacement_call: Event, replacement: Event) -> bool:
    """The next model request can only observe the preceding completed batch."""
    first, second = _batch(failure), _batch(replacement)
    earlier = summarize_attempt(failure)
    return (earlier is not None and clean_failure(earlier, failure_call)
            and first is not None and second is not None and first < second
            and failure.turn_event_index is not None and replacement_call.turn_event_index is not None
            and failure.turn_event_index < replacement_call.turn_event_index
            and paired(failure_call, failure) and paired(replacement_call, replacement)
            and _same_subject(failure_call, replacement_call))


@dataclass
class ToolTrace:
    attempts: list[dict[str, Any]]
    signals: list[tuple[Event, str, dict[str, Any]]]


def turn_tool_trace(events: Sequence[Event]) -> ToolTrace:
    calls = {_key(e): e for e in events if e.event_type == "tool_call"}
    results = {e.id: e for e in events if e.event_type == "tool_result"}
    attempts = [view for event in results.values() if (view := summarize_attempt(event)) is not None]
    prior_failures: list[tuple[Event, Event]] = []
    for _, group in groupby(attempts, key=lambda a: a["batch_index"]):
        new_failures: list[tuple[Event, Event]] = []
        for attempt in group:
            event = results[attempt["source"]]
            call = calls.get(_key(event))
            if call is None or not paired(call, event):
                continue
            attempt["call_source"] = call.id
            related = [(failed, original) for failed, original in prior_failures
                       if recovery_link(failed, original, call, event)]
            if attempt["result"] == "execution_unknown" or (
                attempt["result"] == "failed" and not clean_failure(attempt, call)
            ):
                # A possibly started side effect breaks the chain for this subject.
                prior_failures = [item for item in prior_failures if item not in related]
                continue
            if related:
                latest_batch = _batch(related[-1][0])
                latest = [(failed, original) for failed, original in related if _batch(failed) == latest_batch]
                if len(latest) == 1:
                    failure, original = latest[0]
                    attempt["failure_source"] = failure.id
                    attempt["failure_call_source"] = original.id
                    attempt["recovery_method"] = "retry" if call.payload["name"] == original.payload["name"] else "alternative"
                    if attempt["result"] in {"completed", "succeeded"}:
                        attempt["recovered_from"] = failure.id
                        attempt["resolved_failures"] = [failed.id for failed, _ in related]
                        prior_failures = [item for item in prior_failures if item not in related]
            if attempt["result"] == "failed":
                new_failures.append((event, call))
        prior_failures.extend(new_failures)

    by_source = {a["source"]: a for a in attempts}
    selected: dict[str, dict[str, Any]] = {}
    # Reserve room for a local failure, an unknown result and later recovery pairs.
    unresolved = {failure.id for failure, _ in prior_failures}
    for attempt in reversed(attempts):
        if attempt["source"] in unresolved:
            selected[attempt["source"]] = attempt
            break
    for attempt in reversed(attempts):
        if attempt["result"] == "execution_unknown":
            selected[attempt["source"]] = attempt
            break
    for key in ("recovered_from", "failure_source"):
        for attempt in reversed(attempts):
            if key in attempt and len(selected) <= _MAX_ATTEMPTS - 2:
                selected[attempt["source"]] = attempt
                selected[attempt[key]] = by_source[attempt[key]]
    for wanted in ({"failed"}, _EXECUTED):
        for attempt in reversed(attempts):
            if len(selected) >= _MAX_ATTEMPTS:
                break
            if attempt["result"] in wanted:
                selected[attempt["source"]] = attempt

    trace: list[dict[str, Any]] = []
    signals: list[tuple[Event, str, dict[str, Any]]] = []
    resolved = {source for a in attempts for source in a.get("resolved_failures", [])}
    for source, attempt in by_source.items():
        if (attempt["tool"] == "report_harness_issue" and attempt["result"] in {"completed", "succeeded"}
                and attempt.get("call_source")):
            signals.append((results[source], "harness_issue", {
                "source_type": "event", "call_source": attempt["call_source"],
                "source_event_ids": [source, attempt["call_source"]],
            }))
        if source not in selected:
            continue
        view = {key: value for key, value in attempt.items() if key != "resolved_failures"}
        if view.get("failure_source") not in selected:
            for key in ("failure_source", "failure_call_source", "recovery_method", "recovered_from"):
                view.pop(key, None)
        trace.append(view)
        event_sources = [identity for identity in (source, view.get("call_source")) if identity]
        base = {"source_type": "event", "tool": view["tool"], "call_source": view.get("call_source"),
                "error_type": view.get("error_type"), "source_event_ids": event_sources}
        if view["result"] == "failed":
            signals.append((results[source], "tool_failure", {**base, "recovered": source in resolved}))
        if view["result"] == "execution_unknown":
            signals.append((results[source], "tool_unknown", base))
        if failure_source := view.get("failure_source"):
            failure = by_source[failure_source]
            signals.append((results[source], "tool_recovery" if view.get("recovered_from") else "tool_retry", {
                **base, "failure_source": failure_source, "failed_tool": failure["tool"],
                "failure_error_type": failure.get("error_type"), "failure_call_source": failure.get("call_source"),
                "method": view["recovery_method"], "source_event_ids": [
                    *event_sources, failure_source, failure["call_source"]],
            }))
    return ToolTrace(trace, signals)
