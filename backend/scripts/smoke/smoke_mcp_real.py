"""Run MCP discovery, verification, enablement and a real call in an isolated smoke database."""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path


def run(args: argparse.Namespace) -> None:
    from aiive.api.routes_mcp_install import InstallRequest, install_to_sandbox
    from aiive.capability.lifecycle import CapabilityLifecycleService
    from aiive.control.scope import TaskScope
    from aiive.control.task_policy import TaskPolicyEngine
    from aiive.db.base import SessionLocal, engine
    from aiive.db.models import Base
    from aiive.mcp.bootstrap import mcp_tool_capability_id, restore_active_capabilities, sync_registry_candidates
    from aiive.mcp.discovery import resolve_candidate
    from aiive.mcp.runtime_client import get_runtime_client
    from aiive.tools.registry import ToolRegistry

    def show(step: str, result: object) -> None:
        print(step, json.dumps(result, ensure_ascii=False), flush=True)

    Base.metadata.create_all(engine)
    client = get_runtime_client()
    with SessionLocal() as db:
        candidate, error = resolve_candidate(args.candidate, args.version)
        assert candidate and candidate.installable, error or (candidate and candidate.install_reason)
        show("candidate", {"name": candidate.name, "version": candidate.version,
                           "integrity": candidate.integrity, "commit": candidate.commit})
        outcome = install_to_sandbox(candidate.name, InstallRequest(
            package_ref=candidate.package_ref, version=candidate.version, env_keys=[],
            candidate_descriptor_hash=candidate.descriptor_hash, registry_version=candidate.registry_version,
        ), db)
        show("install", outcome)
        assert outcome["ok"], outcome
        cap_id = outcome["capability_id"]
        assert isinstance(cap_id, str)
        registry = ToolRegistry()
        service = CapabilityLifecycleService(db, registry=registry)
        verified = service.verify(cap_id)
        show("verify", verified)
        assert verified["ok"], verified
        enabled = service.enable(cap_id)
        show("enable", enabled)
        assert enabled["ok"], enabled
        db.commit()
        worker = ToolRegistry()
        sync_registry_candidates(db, worker)
        client.close(cap_id)
        fresh = ToolRegistry()
        restored = restore_active_capabilities(fresh)
        show("restore", restored)
        assert cap_id in restored["capabilities"], restored
        key = mcp_tool_capability_id(candidate.name, args.tool)
        registration = worker.get(key)
        assert registration and fresh.get(key) and registry.get(key)
        scope = TaskScope.from_brief({"scope": {"capability_policy": "unified", "allow_network": True, "allow_secrets": False}})
        arguments = json.loads(args.arguments)
        show("scope", {"uses_network": registration.safety.uses_network,
                       "can_access_secret": registration.safety.can_access_secret})
        assert TaskPolicyEngine().decide(registration, scope, key, arguments).outcome == "allow"
        called = fresh.execute(key, arguments, "trusted_user_command")
        show("call", called)
        assert called["ok"], called
        if candidate.name == "aiive-weather":
            assert "temperature_2m" in str(called["result"]), called
    client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", default="aiive-weather")
    parser.add_argument("--version", default="1.0.0")
    parser.add_argument("--tool", default="get_current_weather")
    parser.add_argument("--arguments", default='{"city":"Shanghai"}')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="aiive-mcp-smoke-") as directory:
        os.environ["AIIVE_DATA_DIR"] = directory
        os.environ["DATABASE_URL"] = f"sqlite:///{Path(directory, 'smoke.db').as_posix()}"
        os.environ["AIIVE_MEMORY_VECTOR_ENABLED"] = "false"
        from aiive.db.base import engine

        try:
            run(args)
        finally:
            from aiive.mcp.runtime_client import get_runtime_client

            get_runtime_client().close()
            engine.dispose()


if __name__ == "__main__":
    main()
