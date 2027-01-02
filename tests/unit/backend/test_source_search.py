"""Source lookup returns stable pages and exact source locations."""
import ast

import pytest

from aiive.tools.registry import get_tool_registry
from aiive.tools.tool_validation import validate_tool_params
from aiive.tools.workspace_files import read_page


def search(path, patterns, **options):
    tool = get_tool_registry().get("search_files")
    assert tool
    return tool._run(patterns, path=str(path), **options)


def hits(page):
    return [hit for group in page["files"] for hit in group["matches"]]


@pytest.mark.parametrize("patterns", ['["alpha","beta"]', "alpha|beta", [], [""], [1]])
def test_search_rejects_ambiguous_or_empty_input_before_execution(patterns):
    tool = get_tool_registry().get("search_files")
    rejection = validate_tool_params(tool, {"patterns": patterns})
    assert not rejection.ok and rejection.issues[0].path.startswith("patterns")


def test_search_contract_groups_relative_paths_and_distinguishes_regex_from_text(tmp_path):
    tool = get_tool_registry().get("search_files")
    source = tmp_path / "lib"
    source.mkdir()
    (source / "api.py").write_text("cache_read\ncache_hit\ncache_read|cache_hit\n", encoding="utf-8")
    (source / "other.py").write_text("cache_hit\n", encoding="utf-8")
    (source / "other.js").write_text("cache_hit\n", encoding="utf-8")
    args = {"patterns": ["cache_read|cache_hit"], "path": str(tmp_path), "glob": "*.py"}
    assert validate_tool_params(tool, args).ok
    assert not validate_tool_params(tool, {"query": "cache_read|cache_hit"}).ok
    page = tool._run(**args)
    assert page["root"] == str(tmp_path.resolve())
    assert page["files"] == [
        {"path": "lib/api.py", "first_line": 1, "matching_lines": 3},
        {"path": "lib/other.py", "first_line": 1, "matching_lines": 1},
    ]
    first = tool._run(**args, mode="matches", max_results=2)
    assert len(first["files"]) == 1 and first["next_offset"] == 2
    assert all("path" not in hit for hit in hits(first))
    last = tool._run(**args, mode="matches", offset=first["next_offset"], context_lines=1)
    assert [group["matches"][0]["match_lines"] for group in last["files"]] == [[3], [1]]
    assert last["next_offset"] is None
    assert [hit["line"] for hit in hits(tool._run(**args, mode="matches", literal=True))] == [3]
    with pytest.raises(ValueError, match="literal=true"):
        search(source, ["("])
    with pytest.raises(ValueError, match="mode=matches"):
        search(source, ["cache"], context_lines=1)


def test_listed_paths_are_relative_to_root_and_reusable(tmp_path):
    tool = get_tool_registry().get("list_files")
    folder = tmp_path / "nested"
    folder.mkdir()
    (folder / "main.py").write_text("return_value = 1", encoding="utf-8")
    (folder / "other.ts").touch()
    args = {"path": str(tmp_path), "glob": "*.py", "recursive": True, "max_results": 1}
    assert validate_tool_params(tool, args).ok
    page = tool._run(**args)
    assert page["items"] == [{"path": "nested/main.py", "type": "file"}]
    assert page["root"] == str(tmp_path.resolve()) and page["next_offset"] is None


def test_file_overview_and_merged_context_preserve_hit_cursor(tmp_path):
    target = tmp_path / "one.ts"
    target.write_text("a\nneedle\nb\nNEEDLE\nc\nd\nneedle\nf\n", encoding="utf-8")
    (tmp_path / "two.ts").write_text("needle\n", encoding="utf-8")
    page = search(tmp_path, ["needle"], glob="**/*.ts", max_results=1)
    assert page["files"] == [{"path": "one.ts", "first_line": 2, "matching_lines": 3}]
    assert page["next_offset"] == 1
    page = search(target, ["needle"], mode="matches", context_lines=1, max_results=2)
    first, = hits(page)
    assert first["preview"] == "a\nneedle\nb\nNEEDLE\nc"
    assert first["match_lines"] == [2, 4] and page["next_offset"] == 2
    second, = hits(search(target, ["needle"], mode="matches", context_lines=1, offset=page["next_offset"]))
    assert second["match_lines"] == [7] and second["preview"] == "d\nneedle\nf"
    merged, = hits(search(target, ["needle"], mode="matches", context_lines=1))
    assert merged["match_lines"] == [2, 4, 7] and merged["preview"].count("\n") == 7
    assert len(hits(search(target, ["needle"], mode="matches", case_sensitive=True))) == 2


def test_long_hits_page_without_skipping_or_losing_match(tmp_path):
    path = tmp_path / "test.ts"
    path.write_text(("ß" * 800 + "hit\n") * 90, encoding="utf-8")
    offset, rows = 0, []
    while offset is not None:
        page = search(path, ["hit"], mode="matches", offset=offset, max_results=200)
        assert hits(page) and all("hit" in row["preview"] for row in hits(page))
        rows.extend(hits(page))
        offset = page["next_offset"]
        assert offset is None or offset == len(rows)
    assert [row["line"] for row in rows] == list(range(1, 91))
    assert len(hits(page)) < 90
    assert read_page(path, start_line=1, end_line=1, char_offset=rows[0]["char_offset"])["content"].strip() == rows[0]["preview"]


def test_symbol_navigation_does_not_execute_file_and_keeps_exact_bytes(tmp_path):
    target = tmp_path / "example.py"
    method = '    @staticmethod\r\n    def open():\r\n        return "你好"\r\n'
    text = 'raise RuntimeError("do not import")\r\nclass A:\r\n' + method + 'class B:\r\n' + method
    target.write_bytes(text.encode("utf-8-sig"))
    (tmp_path / "broken.py").write_text("def open(:\n", encoding="utf-8")
    page = search(tmp_path, ["open"], mode="symbols")
    assert page["skipped"]["SyntaxError"] == 1
    assert [row["symbol"] for row in hits(page)] == ["A.open", "B.open"]
    assert [row["symbol"] for row in hits(search(target, [".*"], mode="symbols"))] == ["A", "A.open", "B", "B.open"]
    ambiguous = read_page(target, symbol="open")
    assert ambiguous["error_type"] == "symbol_ambiguous"
    assert [item["symbol"] for item in ambiguous["candidates"]] == ["A.open", "B.open"]
    assert [row["symbol"] for row in hits(search(target, ["A.open", "B.open", "open"], mode="symbols"))] == [
        "A.open", "B.open",
    ]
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
    rows = hits(search(path, [".*"], mode="symbols"))
    assert rows[0]["signature"] == "class Store(Base):"
    page = search(path, [r"^Store\."], mode="symbols", max_results=1)
    assert hits(page) == rows[1:2] and page["next_offset"] == 1
    expected = "async def get(self, key: str, *, fresh: bool = False) -> int: pass"
    assert ast.dump(ast.parse(rows[1]["signature"] + " pass")) == ast.dump(ast.parse(expected))
    assert hits(search(path, [r"^Store\."], mode="symbols", offset=page["next_offset"])) == rows[2:]
    assert "dangerous" not in str(rows)
    assert "dangerous" in read_page(path, symbol=rows[1]["symbol"])["content"]


def test_alternatives_are_literal_and_paginate_by_matching_line(tmp_path):
    source = tmp_path / "one.py"
    source.write_text("value[a] = STRASSE\nignored\nvaluea\nStraße\nvalue[a]", encoding="utf-8")
    terms = ["straße", "value[a]", "STRASSE"]
    first = search(source, terms, mode="matches", literal=True, max_results=2)
    assert [row["line"] for row in hits(first)] == [1, 4]
    assert first["next_offset"] == 2
    last = search(source, terms, mode="matches", literal=True, offset=first["next_offset"])
    assert [row["line"] for row in hits(last)] == [5] and last["next_offset"] is None
    assert search(source, terms, literal=True)["files"][0]["matching_lines"] == 3
    assert hits(search(source, terms, mode="matches", literal=True, context_lines=1))[0]["match_lines"] == [1, 4, 5]
    assert [row["line"] for row in hits(search(source, terms, mode="matches", literal=True, case_sensitive=True))] == [1, 5]


def test_disjoint_ranges_share_one_cursor_with_no_gaps_or_repeated_lines(tmp_path):
    target = tmp_path / "excerpt.txt"
    lines = ["头\r\n", "never return\r\n", "three\r\n", "four\r\n", "five\r\n", "skip\r\n", "末"]
    target.write_bytes("".join(lines).encode())
    wanted = [[7, 7], [4, 5], [1, 1], [3, 4]]
    expected = lines[0] + "".join(lines[2:5]) + lines[-1]
    page = read_page(target, ranges=wanted)
    assert [(s["start_line"], s["end_line"]) for s in page["sections"]] == [(1, 1), (3, 5), (7, 7)]
    for limit in (1, len(lines[0]), len(lines[0] + lines[2]), len(expected)):
        page = read_page(target, ranges=wanted, max_chars=limit)
        received = ""
        while True:
            piece = "".join(section["content"] for section in page["sections"])
            assert 0 < len(piece) <= limit
            received += piece
            if page["complete"]:
                assert page["eof"] and "continuation" not in page
                break
            assert len(received) < len(expected)
            page = read_page(target, **page["continuation"])
        assert received == expected
