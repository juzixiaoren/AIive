"""One-shot stdio LSP navigation, runnable with just Python and a project's language server."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, final


# Language IDs are sent to the server verbatim (in particular, JSX and TSX).
LANGUAGES = {
    **dict.fromkeys((".py", ".pyi"), "python"),
    **dict.fromkeys((".ts", ".cts", ".mts"), "typescript"), ".tsx": "typescriptreact",
    **dict.fromkeys((".js", ".cjs", ".mjs"), "javascript"), ".jsx": "javascriptreact",
    ".go": "go", ".rs": "rust", ".java": "java", ".c": "c",
    **dict.fromkeys((".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"), "cpp"),
}
TS_SERVERS = (("typescript-language-server", "--stdio"),)
SERVERS = {
    "python": (("basedpyright-langserver", "--stdio"), ("pyright-langserver", "--stdio"), ("pylsp",)),
    "typescript": TS_SERVERS, "typescriptreact": TS_SERVERS, "javascript": TS_SERVERS, "javascriptreact": TS_SERVERS,
    "go": (("gopls",),), "rust": (("rust-analyzer",),), "java": (("jdtls",),),
    "c": (("clangd",),), "cpp": (("clangd",),),
}


def project_file(path: Path) -> Path:
    path = path.resolve()
    if not path.is_relative_to(Path.cwd().resolve()) or not path.is_file():
        raise ValueError("Select a file inside the current project directory")
    return path


def discover(path: Path, language: str | None = None) -> dict[str, Any]:
    path = project_file(path)
    root = Path.cwd().resolve()
    language = language or LANGUAGES.get(path.suffix.lower())
    candidates = SERVERS.get(language or "", ())
    base: dict[str, Any] = {"language": language, "candidates": candidates}
    if not candidates:
        return {**base, "error": "unknown_language", "hint": "Specify the LSP language ID and stdio server explicitly"}

    # An inner package's toolchain takes precedence over the enclosing monorepo.
    directories: list[tuple[str, Path]] = []
    for parent in path.parents:
        if language == "python":
            for venv in (".venv", "venv"):
                directories.append(("project", parent / venv / ("Scripts" if os.name == "nt" else "bin")))
        if language == "python" or candidates == TS_SERVERS:
            directories.append(("project", parent / "node_modules" / ".bin"))
        if parent == root:
            break
    if language == "python" and sys.prefix != sys.base_prefix:
        directories.append(("interpreter", Path(sys.executable).parent))
    directories.extend(("PATH", Path(p)) for p in os.get_exec_path() if p and Path(p).is_absolute())
    for origin, directory in directories:
        for name, *args in candidates:
            # Windows npm installs a Unix shell script alongside its executable .cmd shim.
            filenames = [name + ext for ext in (".exe", ".cmd", ".bat")] if os.name == "nt" else [name]
            for filename in filenames:
                executable = directory / filename
                if executable.is_file() and os.access(executable, os.X_OK):
                    return {**base, "command": [str(executable), *args], "origin": origin}
    return {**base, "error": "server_not_found", "hint": "Use an installed stdio server explicitly or use text search"}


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
    path = project_file(path)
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
        initialize: dict[str, Any] = {
            "processId": os.getpid(), "rootUri": folder["uri"], "workspaceFolders": [folder],
            "capabilities": {"workspace": {"workspaceFolders": True, "configuration": True},
                             "general": {"positionEncodings": ["utf-16"]}},
        }
        # A one-shot cross-file query needs the project graph, even during TS startup.
        if Path(command[0]).stem == "typescript-language-server":
            initialize["initializationOptions"] = {"tsserver": {"useSyntaxServer": "never"}}
        await session.request("initialize", initialize)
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
    actions = parser.add_subparsers(dest="action", required=True)
    probe = actions.add_parser("discover", help="Locate an installed language server without launching it")
    probe.add_argument("path", type=Path)
    for action in ("definition", "references"):
        query = actions.add_parser(action)
        query.add_argument("path", type=Path)
        query.add_argument("line", type=int)
        query.add_argument("column", type=int, help="1-based UTF-16 column")
        query.add_argument("language", nargs="?", help="optional LSP language ID")
        query.add_argument("server", nargs=argparse.REMAINDER, help="optional stdio language server and arguments")
    args = parser.parse_args()
    try:
        if args.action == "discover":
            result = discover(args.path)
            print(json.dumps(result))
            return int("error" in result)
        language = args.language
        command = args.server
        if command[:1] == ["--"]:
            command = command[1:]
        if not command:
            selection = discover(args.path, language)
            if "error" in selection:
                print(json.dumps(selection), file=sys.stderr)
                return 1
            language, command = selection["language"], selection["command"]
        result = asyncio.run(asyncio.wait_for(navigate(
            args.action, args.path, args.line, args.column, language, command), timeout=60))
    except (OSError, ValueError, EOFError, asyncio.LimitOverrunError, TimeoutError) as exc:
        print(json.dumps({"error": str(exc) or type(exc).__name__}), file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
