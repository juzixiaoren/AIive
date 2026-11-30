"""One-shot stdio LSP navigation, runnable with just Python and a project's language server."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, final


@final
class Session:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, folder: dict[str, str]):
        self.reader = reader
        self.writer = writer
        self.folder = folder
        self.next_id = 0

    async def send(self, **message: Any) -> None:
        data = json.dumps({"jsonrpc": "2.0", **message}).encode()
        self.writer.write(f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
        await self.writer.drain()

    async def receive(self) -> dict[str, Any]:
        header = await self.reader.readuntil(b"\r\n\r\n")
        for field in header.splitlines():
            key, _, value = field.partition(b":")
            if key.lower() == b"content-length":
                size = int(value)
                if 0 < size <= 16 * 1024 * 1024:
                    return json.loads(await self.reader.readexactly(size))
                break
        raise ValueError("Invalid LSP message length")

    async def request(self, method: str, params: Any) -> Any:
        self.next_id += 1
        await self.send(id=self.next_id, method=method, params=params)
        while True:
            msg = await self.receive()
            if "id" not in msg:  # notification
                continue
            if "method" in msg:
                if msg["method"] == "workspace/configuration":
                    await self.send(id=msg["id"], result=[None] * len(msg["params"]["items"]))
                elif msg["method"] == "workspace/workspaceFolders":
                    await self.send(id=msg["id"], result=[self.folder])
                else:
                    await self.send(id=msg["id"], error={"code": -32601, "message": "Unsupported client request"})
            elif msg["id"] == self.next_id:
                if "error" in msg:
                    raise ValueError(f"{method}: {msg['error']}")
                return msg["result"]


async def navigate(action: str, path: Path, line: int, column: int, language: str,
                   command: list[str]) -> dict[str, Any]:
    root = Path.cwd().resolve()
    path = path.resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("Select a file inside the current project directory")
    with path.open("rb") as stream:
        data = stream.read(2_000_001)
    if len(data) > 2_000_000:
        raise ValueError("File exceeds 2 MB")
    source = data.decode("utf-8-sig")
    lines = source.split("\n")
    if not 1 <= line <= len(lines) or not 1 <= column <= 1 + len(lines[line - 1].rstrip("\r").encode("utf-16-le")) // 2:
        raise ValueError("Position outside document (use 1-based UTF-16 line and column)")
    folder = {"uri": root.as_uri(), "name": root.name}
    uri = path.as_uri()
    proc = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
    try:
        assert proc.stdout and proc.stdin
        session = Session(proc.stdout, proc.stdin, folder)
        await session.request("initialize", {
            "processId": os.getpid(), "rootUri": folder["uri"], "workspaceFolders": [folder],
            "capabilities": {"workspace": {"workspaceFolders": True, "configuration": True},
                             "general": {"positionEncodings": ["utf-16"]}},
        })
        await session.send(method="initialized", params={})
        await session.send(method="textDocument/didOpen", params={"textDocument": {
            "uri": uri, "languageId": language, "version": 1, "text": source}})
        params: dict[str, Any] = {"textDocument": {"uri": uri}, "position": {"line": line - 1, "character": column - 1}}
        if action == "references":
            params["context"] = {"includeDeclaration": True}
        raw = await session.request(f"textDocument/{action}", params)
        rows = raw if isinstance(raw, list) else [raw] if raw else []
        locations = []
        for row in rows[:200]:
            start = (row.get("targetSelectionRange") or row["range"])["start"]
            locations.append({"uri": row.get("targetUri") or row["uri"], "line": start["line"] + 1,
                              "column": start["character"] + 1})
        await session.request("shutdown", None)
        await session.send(method="exit")
        await proc.communicate()
        return {"locations": locations, "total": len(rows), "truncated": len(rows) > len(locations)}
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["definition", "references"])
    parser.add_argument("path", type=Path)
    parser.add_argument("line", type=int)
    parser.add_argument("column", type=int, help="1-based UTF-16 column")
    parser.add_argument("language", help="LSP language ID, e.g. go or python")
    parser.add_argument("server", nargs="+", help="stdio language server command and arguments (after --)")
    args = parser.parse_args()
    try:
        result = asyncio.run(asyncio.wait_for(navigate(
            args.action, args.path, args.line, args.column, args.language, args.server), timeout=60))
    except (OSError, ValueError, EOFError, asyncio.LimitOverrunError, TimeoutError) as exc:
        print(json.dumps({"error": str(exc) or type(exc).__name__}), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
