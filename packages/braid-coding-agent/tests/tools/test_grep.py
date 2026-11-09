"""``grep`` 的行为测试：输出形状、上下行、过滤、忽略规则、上限与二进制跳过。

忽略规则是重点：``.gitignore`` 的否定模式、目录尾斜杠与嵌套层级都容易写错，
每一条都对应 ``rg`` 的实际行为。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from braid_agent.tools import AgentToolResult
from braid_coding_agent.tools.grep import create_grep_tool

Call = Callable[..., Awaitable[AgentToolResult]]


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content)


def write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def build_tree(root: Path) -> None:
    write(root / "a.py", "import os\nMAGIC = 1\nprint(MAGIC)\n")
    write(root / "b.ts", "const magic = 'MAGIC'\n")
    write(root / "ignored.log", "MAGIC in log\n")
    write(root / "build" / "out.py", "MAGIC in build\n")
    write(root / "node_modules" / "pkg" / "index.js", "MAGIC in dependency\n")
    write(root / ".git" / "hooks" / "pre-commit", "MAGIC in git internals\n")
    write(root / ".hidden.py", "MAGIC in dotfile\n")
    write(root / "pkg" / "nested.py", "MAGIC nested\n")
    (root / ".gitignore").write_text("*.log\nbuild/\n", encoding="utf-8")


async def test_reports_path_line_and_text(workspace: Path, call: Call) -> None:
    build_tree(workspace)
    tool = create_grep_tool(str(workspace))

    result = await call(tool, pattern="MAGIC")

    lines = text_of(result).splitlines()
    assert lines == [
        ".hidden.py:1: MAGIC in dotfile",
        "a.py:2: MAGIC = 1",
        "a.py:3: print(MAGIC)",
        "b.ts:1: const magic = 'MAGIC'",
        "pkg/nested.py:1: MAGIC nested",
    ]


async def test_gitignore_node_modules_and_git_are_skipped(workspace: Path, call: Call) -> None:
    build_tree(workspace)
    tool = create_grep_tool(str(workspace))

    body = text_of(await call(tool, pattern="MAGIC"))

    assert "ignored.log" not in body
    assert "build/" not in body
    assert "node_modules" not in body
    assert ".git/" not in body


async def test_negated_gitignore_pattern_restores_a_file(workspace: Path, call: Call) -> None:
    write(workspace / "keep.log", "MAGIC kept\n")
    (workspace / ".gitignore").write_text("*.log\n!keep.log\n", encoding="utf-8")
    tool = create_grep_tool(str(workspace))

    body = text_of(await call(tool, pattern="MAGIC"))

    assert "keep.log:1: MAGIC kept" in body


async def test_nested_gitignore_applies_only_below_its_directory(
    workspace: Path, call: Call
) -> None:
    write(workspace / "sub" / "skipme.py", "MAGIC skipped\n")
    write(workspace / "sub" / "keep.py", "MAGIC kept\n")
    write(workspace / "root.py", "MAGIC root\n")
    (workspace / "sub" / ".gitignore").write_text("skipme.py\n", encoding="utf-8")
    tool = create_grep_tool(str(workspace))

    body = text_of(await call(tool, pattern="MAGIC"))

    assert "sub/skipme.py" not in body
    assert "sub/keep.py" in body
    assert "root.py" in body


async def test_context_lines_use_dash_separators(workspace: Path, call: Call) -> None:
    write(workspace / "a.txt", "before\nMAGIC\nafter\n")
    tool = create_grep_tool(str(workspace))

    body = text_of(await call(tool, pattern="MAGIC", context=1))

    assert body.splitlines() == ["a.txt-1- before", "a.txt:2: MAGIC", "a.txt-3- after"]


async def test_ignore_case_and_literal(workspace: Path, call: Call) -> None:
    write(workspace / "a.txt", "magic\na.c\nabc\n")
    tool = create_grep_tool(str(workspace))

    assert text_of(await call(tool, pattern="MAGIC", ignoreCase=True)).startswith("a.txt:1:")
    literal = text_of(await call(tool, pattern="a.c", literal=True))
    assert literal == "a.txt:2: a.c"


async def test_glob_filter_limits_files(workspace: Path, call: Call) -> None:
    build_tree(workspace)
    tool = create_grep_tool(str(workspace))

    body = text_of(await call(tool, pattern="MAGIC", glob="*.ts"))

    assert body == "b.ts:1: const magic = 'MAGIC'"


async def test_no_matches(workspace: Path, call: Call) -> None:
    write(workspace / "a.txt", "nothing here\n")
    tool = create_grep_tool(str(workspace))

    assert text_of(await call(tool, pattern="MAGIC")) == "No matches found"


async def test_limit_notice_tells_the_model_how_to_get_more(workspace: Path, call: Call) -> None:
    write(workspace / "a.txt", "\n".join("MAGIC" for _ in range(10)))
    tool = create_grep_tool(str(workspace))

    body = text_of(await call(tool, pattern="MAGIC", limit=3))

    assert body.count("MAGIC") == 3
    assert "3 matches limit reached. Use limit=6 for more, or refine pattern" in body


async def test_long_lines_are_truncated_with_a_notice(workspace: Path, call: Call) -> None:
    write(workspace / "a.txt", "MAGIC" + "x" * 600 + "\n")
    tool = create_grep_tool(str(workspace))

    body = text_of(await call(tool, pattern="MAGIC"))

    assert "... [truncated]" in body
    assert "Use read tool to see full lines" in body


async def test_binary_files_are_skipped(workspace: Path, call: Call) -> None:
    (workspace / "blob.bin").write_bytes(b"MAGIC\x00\x00\x00")
    write(workspace / "a.txt", "MAGIC text\n")
    tool = create_grep_tool(str(workspace))

    body = text_of(await call(tool, pattern="MAGIC"))

    assert body == "a.txt:1: MAGIC text"


async def test_single_file_search_uses_the_basename(workspace: Path, call: Call) -> None:
    write(workspace / "pkg" / "a.py", "MAGIC\n")
    tool = create_grep_tool(str(workspace))

    body = text_of(await call(tool, pattern="MAGIC", path="pkg/a.py"))

    assert body == "a.py:1: MAGIC"


async def test_missing_path_is_reported(workspace: Path, call: Call) -> None:
    tool = create_grep_tool(str(workspace))

    with pytest.raises(ValueError, match="Path not found"):
        await call(tool, pattern="MAGIC", path="nope")


async def test_invalid_regex_is_reported_as_a_pattern_error(workspace: Path, call: Call) -> None:
    tool = create_grep_tool(str(workspace))

    with pytest.raises(ValueError, match="Invalid pattern"):
        await call(tool, pattern="(unclosed")
