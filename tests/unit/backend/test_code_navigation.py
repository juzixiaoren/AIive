import asyncio
import json
from pathlib import Path
import sys

import pytest

from aiive.tools.code_navigation import navigate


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
    assert doc["languageId"] == "custom" and doc["text"] == "😀call"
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
