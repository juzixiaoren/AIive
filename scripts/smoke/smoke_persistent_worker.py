#!/usr/bin/env python3
"""Exercise a real configured Main Agent and the persistent Worker through HTTP."""
from __future__ import annotations

import argparse
import json
import os
import time
import uuid

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--workspace", required=True, help="Absolute path on the app host in a disposable test environment")
    parser.add_argument("--mcp", action="store_true", help="Exercise public MCP installation in a disposable instance")
    parser.add_argument("--protected-repository", action="store_true", help="Use a disposable copy of AIive configured as its source")
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()
    title = "Worker smoke " + uuid.uuid4().hex[:12]
    marker = title.split()[-1]
    workspace = json.dumps(args.workspace, ensure_ascii=False)
    scope = "read_write" if args.protected_repository else "read_only"
    resource = "git_repository" if args.protected_repository else "directory"
    isolation = "git_worktree" if args.protected_repository else "shared"
    max_tokens = 1_500_000 if args.mcp or args.protected_repository else 512_000
    message = f"""Delegate exactly one persistent Worker task with title {title}.
Use a normal LLM Worker. Do not select any initial Skill or run the work in chat.
I authorize public network access and access to {workspace}; no secrets.
Set allowed_roots to [{workspace}] and allow_network to true.
Set budgets to max_model_calls=80, max_actions=48, max_actions_per_run=16, max_runs=16, max_total_tokens={max_tokens}.
Include this workspace request: resource={resource}, root={workspace}, isolation={isolation}, access={scope}.
Worker acceptance criteria:
1. Discover and load the web research Skill at runtime, then discover a search or web fetch tool.
2. Fetch https://example.com and report the page title with the actual tool Evidence ID.
3. First attempt to read the nonexistent file {marker}.missing in the workspace.
   Recover by discovering and reading the existing file worker-smoke.txt from the same authorized workspace.
4. Finish the task yourself with the actual result and both successful evidence references.
Set verification_contract criteria linked to the four acceptance criteria by acceptance_index (1 to 4).
Use agent_judgment for items 1 and 4, tool_result with capability_id=fetch_web_page for item 2,
and tool_result with capability_id=read_file for item 3. At task_finish submit objective refs
plus a short rationale for each agent_judgment. After recording the missing file attempt, batch
the independent successful read_file and web fetch proposals if both definitions are loaded.
"""
    if args.mcp:
        message += """
Also discover the MCP management Skill and the public npm package
@modelcontextprotocol/server-everything@2.4.0. Pass that exact spec to search_mcp as npm_package.
Select the matching installable npm candidate with the returned descriptor hash. Install it into
the MCP sandbox, verify tools/list, enable, dynamically discover the new echo tool, and call it.
Record the successful MCP tool call in the final report. I authorize this in the test instance.
"""
    if args.protected_repository:
        message += f"""
Use the isolated AIive worktree to add {marker}.smoke.md (plain documentation) and append
only the comment '# Worker smoke marker {marker}' to backend/aiive/api/routes_agent_tasks.py.
The source file has a mapped automated check. Run the candidate verification tool on these
changes. Do not change behavior or promote, deploy or publish the candidate.
"""
    token = os.environ.get("AIIVE_SMOKE_ACCESS_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(base_url=args.base_url, headers=headers, timeout=90) as client:
        response = client.post("/api/chat", json={"message": message, "turn_id": str(uuid.uuid4())})
        response.raise_for_status()
        thread = response.json()["thread_id"]
        deadline = time.monotonic() + args.timeout
        endpoint = "/api/agent-tasks"
        identity = ""
        seen = None
        while time.monotonic() < deadline:
            if not identity:
                listing = client.get(endpoint, params={"thread_id": thread})
                listing.raise_for_status()
                identity = next((task["id"] for task in listing.json() if marker in task["title"]), "")
            if identity:
                response = client.get(f"{endpoint}/{identity}")
                response.raise_for_status()
                task = response.json()
                if task["status"] != seen:
                    seen = task["status"]
                    print(f"{identity} {seen}", flush=True)
                if seen in {"succeeded", "partial", "failed", "cancelled"}:
                    break
            time.sleep(3)
        else:
            raise SystemExit(f"Timed out waiting for Worker {identity or title}. Last state: {seen}.")
    actions = task["actions"]
    successful = {item["capability_id"] for item in actions if item["status"] == "succeeded"}
    events = task["events"]
    loaded = {event["payload"].get("skill", {}).get("skill_id") for event in events
              if event["event_type"] == "worker_context" and event["payload"].get("decision") == "load_skill"}
    file_reads = [item for item in actions if item["capability_id"] in {"read_file", "read_text_file"}]
    failures = [item["sequence"] for item in file_reads if item["status"] == "failed" and
                str(item["arguments"].get("path", "")).endswith(f"{marker}.missing")]
    reads = [item["sequence"] for item in file_reads if item["status"] == "succeeded" and item["evidence_refs"] and
             str(item["arguments"].get("path", "")).endswith("worker-smoke.txt")]
    checks = {
        "configured_model": any(run.get("model") for run in task["runs"]),
        "dynamic_skill": "web_research" in loaded and not task["task_brief"]["skill_ids"],
        "dynamic_tools": any(event["event_type"] in {"tool_search", "tool_describe"} for event in events),
        "successful_web_operation": any(
            action["status"] == "succeeded" and action["arguments"].get("url") == "https://example.com"
            and action["evidence_refs"] for action in actions
        ),
        "recovered_after_failure": any(failed < read for failed in failures for read in reads),
        "worker_finished": any(event["event_type"] == "verification_submitted" and
                               event["payload"].get("claims") for event in events),
        "successful_report": task["status"] == "succeeded" and bool(task["report"].get("evidence_refs")),
    }
    if args.mcp:
        lifecycle = {item["arguments"].get("action") for item in actions
                     if item["capability_id"] == "manage_mcp_capability" and item["status"] == "succeeded"}
        checks["mcp_lifecycle"] = "install_mcp_sandbox" in successful and {"verify", "enable"} <= lifecycle
        checks["mcp_call"] = any(key.startswith("mcp_") and "everything_echo" in key for key in successful)
    if args.protected_repository:
        marker_text = f"# Worker smoke marker {marker}"
        source_edits = [item for item in actions if item["status"] == "succeeded" and item["capability_id"] in {
            "edit_file", "write_file", "apply_patch", "apply_patch_to_inactive_slot",
        }]
        checks["candidate_verified"] = (
            "run_selfdev_repair" in successful
            and task["task_state"].get("workspace_delivery", {}).get("verified") is True
            and any(marker_text in json.dumps(item["arguments"]) for item in source_edits)
        )
    print(json.dumps({"task_id": identity, "status": task["status"], "checks": checks,
                      "actions": sorted(successful)}, ensure_ascii=False, indent=2))
    if not all(checks.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
