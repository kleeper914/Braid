"""``ls`` 的行为测试：排序、目录后缀、点文件、空目录、上限与错误。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from braid_agent.tools import AgentToolResult
from braid_coding_agent.tools.ls import create_ls_tool

Call = Callable[..., Awaitable[AgentToolResult]]


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content)


async def test_lists_sorted_with_directory_suffix(workspace: Path, call: Call) -> None:
    (workspace / "src").mkdir()
    (workspace / "Beta.txt").write_text("x", encoding="utf-8")
    (workspace / "alpha.txt").write_text("x", encoding="utf-8")
    (workspace / ".gitignore").write_text("x", encoding="utf-8")
    tool = create_ls_tool(str(workspace))

    body = text_of(await call(tool))

    # 忽略大小写排序：.gitignore → alpha → Beta → src。
    assert body.splitlines() == [".gitignore", "alpha.txt", "Beta.txt", "src/"]


async def test_lists_a_subdirectory(workspace: Path, call: Call) -> None:
    (workspace / "src" / "nested").mkdir(parents=True)
    (workspace / "src" / "main.py").write_text("x", encoding="utf-8")
    tool = create_ls_tool(str(workspace))

    assert text_of(await call(tool, path="src")).splitlines() == ["main.py", "nested/"]


async def test_empty_directory(workspace: Path, call: Call) -> None:
    tool = create_ls_tool(str(workspace))

    assert text_of(await call(tool)) == "(empty directory)"


async def test_not_a_directory(workspace: Path, call: Call) -> None:
    (workspace / "a.txt").write_text("x", encoding="utf-8")
    tool = create_ls_tool(str(workspace))

    with pytest.raises(ValueError, match="Not a directory"):
        await call(tool, path="a.txt")


async def test_missing_path(workspace: Path, call: Call) -> None:
    tool = create_ls_tool(str(workspace))

    with pytest.raises(ValueError, match="Path not found"):
        await call(tool, path="nope")


async def test_limit_notice(workspace: Path, call: Call) -> None:
    for index in range(4):
        (workspace / f"f{index}.txt").write_text("x", encoding="utf-8")
    tool = create_ls_tool(str(workspace))

    body = text_of(await call(tool, limit=2))

    assert body.splitlines()[:2] == ["f0.txt", "f1.txt"]
    assert "2 entries limit reached. Use limit=4 for more" in body
