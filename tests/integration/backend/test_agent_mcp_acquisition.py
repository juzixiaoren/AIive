"""Install an immutable test tarball with npm and use its stdio tool after a cold registry start."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import tarfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from langchain_core.messages import AIMessage

from aiive.control.tool_trust import ToolTrustPolicy
from aiive.db.models import AgentAction, Capability
from aiive.mcp import bootstrap, community, installer, official_registry, runtime_client
from aiive.mcp.discovery import DiscoveryResult
from aiive.task_runtime.agent_executor import TaskAgentExecutor
from aiive.task_runtime.function_decisions import proposal_function_name
from aiive.task_runtime.runtime import PersistentTaskRuntime
from tests.unit.backend.test_agent_working_state import chat_model, database_tools  # noqa: F401
from tests.unit.backend.test_coding_workspace import _result
from tests.unit.backend.test_persistent_task_runtime import _task, _thread

SERVER = r"""
const rl = require('node:readline').createInterface({input: process.stdin});
rl.on('line', line => {
  const {id, method, params} = JSON.parse(line);
  if (id == null) return;
  const tool = {name:'echo', description:'Return a test receipt', inputSchema:{
    type:'object', required:['text'], properties:{text:{type:'string'}}}};
  let result;
  if (method === 'initialize') result = {protocolVersion:params.protocolVersion,
    capabilities:{tools:{}}, serverInfo:{name:'fixture',version:'1.0.0'}};
  if (method === 'tools/list') result = {tools:[tool]};
  if (method === 'tools/call') result = {content:[{type:'text',text:'echo:'+params.arguments.text}]};
  process.stdout.write(JSON.stringify({jsonrpc:'2.0',id,result})+'\n');
});
"""


@pytest.fixture
def local_npm(tmp_path, monkeypatch):
    name = "aiive-mcp-receipt"
    manifest = {"name": name, "version": "1.0.0", "description": "MCP receipt fixture", "bin": {name: "index.js"}}
    tar = io.BytesIO()
    with tarfile.open(fileobj=tar, mode="w:gz") as package:
        for path, data in (("package.json", json.dumps(manifest)), ("index.js", SERVER)):
            content = data.encode()
            entry = tarfile.TarInfo("package/" + path)
            entry.size = len(content)
            package.addfile(entry, io.BytesIO(content))
    archive = tar.getvalue()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.endswith(".tgz"):
                body = archive
            elif self.path == "/" + name:
                body = json.dumps({"name": name, "versions": {"1.0.0": release},
                                   "dist-tags": {"latest": "1.0.0"}}).encode()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        origin = f"http://127.0.0.1:{http.server_port}"
        tarball = origin + "/fixture.tgz"
        release = {**manifest, "dist": {"tarball": tarball, "integrity": "sha512-" +
                   base64.b64encode(hashlib.sha512(archive).digest()).decode()}}
        server = Thread(target=http.serve_forever, daemon=True)
        server.start()
        monkeypatch.setattr(community, "NPM", origin)
        monkeypatch.setattr(community, "registry_tarball", lambda url: url == tarball)
        monkeypatch.setattr(community, "read_public_json", lambda url, *args:
                            {"objects": [], "total": 0} if "/-/v1/search" in url else release)
        monkeypatch.setattr(community, "search_github", lambda _: DiscoveryResult())
        monkeypatch.setattr(official_registry, "search_report", lambda _: DiscoveryResult())
        monkeypatch.setattr(installer, "SANDBOX_ROOT", tmp_path / "sandbox")
        try:
            yield name
        finally:
            http.shutdown()
            server.join()


def test_agent_acquires_mcp_and_uses_restored_stdio_tool(database_tools, local_npm, monkeypatch):
    from aiive.tools import registry
    from aiive.control.approval_service import TaskApprovalService

    db = database_tools
    monkeypatch.setattr(registry, "_registry", None)
    monkeypatch.setattr(runtime_client, "_runtime_client", None)
    ToolTrustPolicy.save(db, "full_trust", None)
    thread = _thread(db)
    capabilities = {}
    installation = [
        ("search_mcp", {"goal": "echo", "npm_package": local_npm + "@1.0.0"}),
        ("task_update_plan", {"plan": ["Install the pinned echo package, verify tools/list, then enable it"]}),
        ("install_mcp_sandbox", None), ("manage_mcp_capability", "verify"), ("manage_mcp_capability", "enable"),
        ("task_finish", {"summary": "Verified and enabled echo"}),
    ]

    def run(steps):
        task = _task(db, thread, goal="Acquire a stdio echo capability",
                     task_brief={"scope": {"allow_network": True}})
        cursor = 0

        def decide(messages, tools=None, **kwargs):
            nonlocal cursor
            if tools is None:
                return AIMessage(content="Echo receipt")
            view = json.loads(messages[1].content)
            assert not [a for a in view["actions"] if a["status"] == "failed"], view["actions"]
            capability, args = steps[cursor]
            if capability == "install_mcp_sandbox" and "candidate" not in capabilities:
                raw = next(e["summary"] for e in reversed(view["evidence"]) if local_npm in e["summary"])
                receipt = json.loads(raw)
                catalog = receipt.get("result", receipt)
                chosen = next(c for c in catalog["candidates"] if c["name"] == "npm:" + local_npm)
                capabilities["candidate"] = {"candidate_name": chosen["name"], "version": chosen["version"],
                                             "candidate_descriptor_hash": chosen["descriptor_hash"]}
            name = capability if capability.startswith("task_") else proposal_function_name(capability)
            if name not in {tool["function"]["name"] for tool in tools}:
                name, args = "task_describe_capability", {"capability_id": capability}
            else:
                cursor += 1
                if capability == "install_mcp_sandbox":
                    args = capabilities["candidate"]
                if capability == "manage_mcp_capability":
                    args = {"capability_id": "mcp:npm:" + local_npm, "action": args}
                if not capability.startswith("task_"):
                    args = {"arguments": args}
            return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "call-" + str(cursor)}])

        worker = PersistentTaskRuntime(db, agent_executor=TaskAgentExecutor(db, chat_model=chat_model(decide)))
        result = worker.run(task.id)
        for _ in range(8):
            if not result.get("continued") and result["status"] != "blocked_approval":
                break
            if result["status"] == "blocked_approval":
                assert TaskApprovalService(db).decide(result["approval_id"], "approve")["ok"]
                db.commit()
            result = worker.run(task.id)
        assert result["status"] == "succeeded", result
        return task

    task = run(installation)
    cap = db.query(Capability).filter_by(capability_id="mcp:npm:" + local_npm).one()
    assert cap.state == "active" and [tool["name"] for tool in cap.definition["tools"]] == ["echo"]
    from pathlib import Path
    assert Path(cap.definition["launch"]["entry_js"]).is_file()
    assert Path(cap.definition["launch"]["entry_js"]).is_relative_to(installer.SANDBOX_ROOT)
    assert [a.status for a in db.query(AgentAction).filter_by(task_id=task.id)] == ["succeeded"] * 4
    install = db.query(AgentAction).filter_by(task_id=task.id, capability_id="install_mcp_sandbox").one()
    assert _result(db, install)["timings_ms"].keys() == {
        "npm_metadata", "lock_resolution", "lock_validation", "npm_ci", "bin_resolution", "total",
    }
    tool = bootstrap.registered_tool_ids(cap)[0]
    registry._registry = None
    runtime_client._runtime_client = None
    db.expire_all()
    restored = bootstrap.restore_active_capabilities(registry.get_tool_registry())
    assert registry.get_tool_registry().get(tool) is not None, restored
    later = run([("task_search_capabilities", {"query": "echo"}), (tool, {"text": "receipt-921"}),
                 ("task_finish", {"summary": "Echo received"})])
    action = db.query(AgentAction).filter_by(task_id=later.id, capability_id=tool).one()
    assert action.status == "succeeded" and "echo:receipt-921" in json.dumps(_result(db, action))
