import asyncio
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys

import pytest

from aiive.tools import code_navigation
from aiive.tools.code_navigation import discover, navigate


def executable(directory, name):
    directory.mkdir(exist_ok=True, parents=True)
    path = directory / (name + ".cmd" if os.name == "nt" else name)
    path.touch()
    path.chmod(0o755)
    return path


def test_prefers_nearest_installed_server_and_preserves_tsx_language(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    project = tmp_path / "packages" / "web app"
    project.mkdir(parents=True)
    source = project / "View.tsx"
    source.touch()
    name = "typescript-language-server"
    local = executable(project / "node_modules/.bin", name)
    outer = executable(tmp_path / "node_modules/.bin", name)
    global_bin = executable(tmp_path / "tools", name)
    monkeypatch.setenv("PATH", str(global_bin.parent))
    for expected, origin in ((local, "project"), (outer, "project"), (global_bin, "PATH")):
        result = discover(source)
        assert result["language"] == "typescriptreact" and result["origin"] == origin
        assert result["command"] == [str(expected), "--stdio"]
        expected.unlink()
    result = discover(source)
    assert result["error"] == "server_not_found" and result["candidates"] == ((name, "--stdio"),)


def test_python_project_venv_precedes_interpreter_and_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "model.pyi"
    source.touch()
    tool = executable(tmp_path / ".venv" / ("Scripts" if os.name == "nt" else "bin"), "pylsp")
    assert discover(source)["command"] == [str(tool)]


def test_auto_query_launches_project_shim_with_semantic_typescript_server(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    folder = tmp_path / "web app"
    shim = executable(folder / "node_modules/.bin", "typescript-language-server")
    argv = [sys.executable, str(Path(__file__).resolve())]
    wrapper = ("@echo off\r\n" + subprocess.list2cmdline(argv) + " %*\r\n" if os.name == "nt"
               else "#!/bin/sh\nexec " + shlex.join(argv) + ' "$@"\n')
    shim.write_bytes(wrapper.encode())
    source = folder / "View.tsx"
    source.write_bytes("😀call".encode())
    monkeypatch.setattr(sys, "argv", ["nav", "definition", str(source), "1", "3"])
    assert code_navigation.main() == 0
    assert json.loads(capsys.readouterr().out)["locations"][0]["uri"] == source.as_uri()


def test_discovery_stops_at_workspace_root(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("PATH", "")
    executable(tmp_path / "node_modules/.bin", "typescript-language-server")
    source = project / "file.js"
    source.touch()
    assert discover(source)["error"] == "server_not_found"
    with pytest.raises(ValueError, match="inside the current project"):
        discover(tmp_path / "node_modules/.bin")


def test_cli_discovery_auto_query_and_custom_server(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "main.go"
    source.touch()
    tool = executable(tmp_path / "tools", "gopls")
    monkeypatch.setenv("PATH", str(tool.parent))
    monkeypatch.setattr(sys, "argv", ["nav", "discover", "main.go"])
    assert code_navigation.main() == 0
    assert json.loads(capsys.readouterr().out)["command"] == [str(tool)]

    async def query(action, path, line, column, language, command):
        return {"action": action, "language": language, "command": command}

    monkeypatch.setattr(code_navigation, "navigate", query)
    monkeypatch.setattr(sys, "argv", ["nav", "definition", "main.go", "1", "1"])
    assert code_navigation.main() == 0
    assert json.loads(capsys.readouterr().out)["command"] == [str(tool)]
    custom = tmp_path / "test.custom"
    custom.touch()
    monkeypatch.setattr(sys, "argv", ["nav", "references", str(custom), "1", "1"])
    assert code_navigation.main() == 1
    assert json.loads(capsys.readouterr().err)["error"] == "unknown_language"
    sys.argv.extend(["custom", "--", "custom-server", "--stdio"])
    assert code_navigation.main() == 0
    assert json.loads(capsys.readouterr().out) == {
        "action": "references", "language": "custom", "command": ["custom-server", "--stdio"]}


@pytest.mark.parametrize("action", ["definition", "references"])
def test_queries_standard_server_and_preserves_positions(tmp_path, monkeypatch, action):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "example.custom"
    source.write_bytes("😀call".encode())
    result = asyncio.run(navigate(action, source, 1, 3, "custom", [sys.executable, __file__]))
    assert result == {"locations": [{"uri": source.as_uri(), "line": 2, "column": 4}],
                      "total": 1, "truncated": False}


def test_rejects_out_of_range_before_starting_server(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "example.custom"
    source.write_bytes(b"abc")
    with pytest.raises(ValueError, match="Position outside"):
        asyncio.run(navigate("definition", source, 1, 99, "custom", ["missing-server"]))


if __name__ == "__main__":
    # Minimal stdio peer to exercise framing, notifications and server-initiated requests.
    def send(**fields):
        body = json.dumps({"jsonrpc": "2.0", **fields}).encode()
        sys.stdout.buffer.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        sys.stdout.buffer.flush()

    def read():
        size = int(sys.stdin.buffer.readline().split(b":")[1])
        assert sys.stdin.buffer.readline() == b"\r\n"
        return json.loads(sys.stdin.buffer.read(size))

    init = read()
    assert init["params"]["rootUri"] == Path.cwd().as_uri()
    send(id=init["id"], result={"capabilities": {}})
    assert read()["method"] == "initialized"
    doc = read()["params"]["textDocument"]
    if "--stdio" in sys.argv:
        assert doc["languageId"] == "typescriptreact"
        assert init["params"]["initializationOptions"]["tsserver"]["useSyntaxServer"] == "never"
    else:
        assert doc["languageId"] == "custom"
    assert doc["text"] == "😀call"
    req = read()
    assert req["params"]["position"] == {"line": 0, "character": 2}
    send(method="window/logMessage", params={"type": 3, "message": "index ready"})
    send(id=1, method="workspace/configuration", params={"items": [{}]})
    assert read()["result"] == [None]
    span = {"start": {"line": 1, "character": 3}, "end": {"line": 1, "character": 6}}
    if req["method"] == "textDocument/definition":
        result = [{"targetUri": doc["uri"], "targetSelectionRange": span, "targetRange": span}]
    else:
        assert req["params"]["context"]["includeDeclaration"]
        result = [{"uri": doc["uri"], "range": span}]
    send(id=req["id"], result=result)
    shutdown = read()
    send(id=shutdown["id"], result=None)
    assert read()["method"] == "exit"
