"""Source lookup returns stable pages and exact source locations."""
import ast

from aiive.tools.registry import get_tool_registry
from aiive.tools.workspace_files import read_page


def search(path, query, **options):
    tool = get_tool_registry().get("search_files")
    assert tool
    return tool._run(query, path=str(path), **options)


def test_file_overview_and_merged_context_preserve_hit_cursor(tmp_path):
    target = tmp_path / "one.ts"
    target.write_text("a\nneedle\nb\nNEEDLE\nc\nd\nneedle\nf\n", encoding="utf-8")
    (tmp_path / "two.ts").write_text("needle\n", encoding="utf-8")
    page = search(tmp_path, "needle", mode="files", pattern="**/*.ts", limit=1)
    assert page["items"] == [{"path": str(target), "first_line": 2, "matching_lines": 3}]
    assert page["next_offset"] == 1
    page = search(target, "needle", context_lines=1, limit=2)
    first, = page["items"]
    assert first["preview"] == "a\nneedle\nb\nNEEDLE\nc"
    assert first["match_lines"] == [2, 4] and page["next_offset"] == 2
    second, = search(target, "needle", context_lines=1, offset=page["next_offset"])["items"]
    assert second["match_lines"] == [7] and second["preview"] == "d\nneedle\nf"
    merged, = search(target, "needle", context_lines=1)["items"]
    assert merged["match_lines"] == [2, 4, 7] and merged["preview"].count("\n") == 7
    assert len(search(target, "needle", case_sensitive=True)["items"]) == 2


def test_long_hits_page_without_skipping_or_losing_match(tmp_path):
    path = tmp_path / "test.ts"
    path.write_text(("ß" * 800 + "hit\n") * 90, encoding="utf-8")
    offset, rows = 0, []
    while offset is not None:
        page = search(path, "hit", offset=offset, limit=200)
        assert page["items"] and all("hit" in row["preview"] for row in page["items"])
        rows.extend(page["items"])
        offset = page["next_offset"]
        assert offset is None or offset == len(rows)
    assert [row["line"] for row in rows] == list(range(1, 91))
    assert len(page["items"]) < 90
    assert read_page(path, start_line=1, end_line=1, char_offset=rows[0]["char_offset"])["content"].strip() == rows[0]["preview"]


def test_symbol_navigation_does_not_execute_file_and_keeps_exact_bytes(tmp_path):
    target = tmp_path / "example.py"
    method = '    @staticmethod\r\n    def open():\r\n        return "你好"\r\n'
    text = 'raise RuntimeError("do not import")\r\nclass A:\r\n' + method + 'class B:\r\n' + method
    target.write_bytes(text.encode("utf-8-sig"))
    (tmp_path / "broken.py").write_text("def open(:\n", encoding="utf-8")
    page = search(tmp_path, "open", mode="symbols")
    assert page["skipped"]["SyntaxError"] == 1
    assert [row["symbol"] for row in page["items"]] == ["A.open", "B.open"]
    assert [row["symbol"] for row in search(target, "*", mode="symbols")["items"]] == ["A", "A.open", "B", "B.open"]
    assert read_page(target, symbol="open")["error_type"] == "symbol_ambiguous"
    selected = read_page(target, symbol="A.open")
    assert selected["content"] == method and selected["start_line"] == 3 and selected["end_line"] == 5
    assert "content" not in read_page(target, symbol="absent")
    assert read_page(tmp_path / "broken.py", symbol="open")["error_type"] == "symbol_parse_failed"


def test_class_overview_preserves_async_signatures_and_pages_without_bodies(tmp_path):
    path = tmp_path / "store.py"
    path.write_text(
        "class Store(Base):\n"
        "    async def get(self, key: str, *, fresh: bool = False) -> int:\n"
        "        return dangerous()\n"
        "    def put(self, value): pass\n",
        encoding="utf-8",
    )
    rows = search(path, "*", mode="symbols")["items"]
    assert rows[0]["signature"] == "class Store(Base):"
    page = search(path, "Store.", mode="symbols", limit=1)
    assert page["items"] == rows[1:2] and page["next_offset"] == 1
    expected = "async def get(self, key: str, *, fresh: bool = False) -> int: pass"
    assert ast.dump(ast.parse(rows[1]["signature"] + " pass")) == ast.dump(ast.parse(expected))
    assert search(path, "Store.", mode="symbols", offset=page["next_offset"])["items"] == rows[2:]
    assert "dangerous" not in str(rows)
    assert "dangerous" in read_page(path, symbol=rows[1]["symbol"])["content"]
