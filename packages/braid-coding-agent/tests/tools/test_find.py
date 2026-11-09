"""``find`` 的行为测试：相对路径、glob 形态、上限与忽略规则。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from braid_agent.tools import AgentToolResult
from braid_coding_agent.tools.find import create_find_tool

Call = Callable[..., Awaitable[AgentToolResult]]


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content)


def write(path: Path, content: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


async def test_matches_by_basename_and_returns_relative_paths(workspace: Path, call: Call) -> None:
    write(workspace / "a.py")
    write(workspace / "pkg" / "b.py")
    write(workspace / "pkg" / "c.txt")
    tool = create_find_tool(str(workspace))

    body = text_of(await call(tool, pattern="*.py"))

    assert body.splitlines() == ["a.py", "pkg/b.py"]


async def test_double_star_matches_nested_paths(workspace: Path, call: Call) -> None:
    write(workspace / "src" / "a.ts")
    write(workspace / "src" / "deep" / "b.ts")
    write(workspace / "other" / "c.ts")
    tool = create_find_tool(str(workspace))

    body = text_of(await call(tool, pattern="src/**/*.ts"))

    assert body.splitlines() == ["src/a.ts", "src/deep/b.ts"]


async def test_respects_gitignore_and_skips_vendor_directories(workspace: Path, call: Call) -> None:
    write(workspace / "keep.py")
    write(workspace / "skip.log")
    write(workspace / "node_modules" / "dep" / "index.js")
    write(workspace / ".git" / "config")
    (workspace / ".gitignore").write_text("*.log\n", encoding="utf-8")
    tool = create_find_tool(str(workspace))

    body = text_of(await call(tool, pattern="*"))

    assert body.splitlines() == [".gitignore", "keep.py"]


async def test_limit_notice(workspace: Path, call: Call) -> None:
    for index in range(5):
        write(workspace / f"f{index}.py")
    tool = create_find_tool(str(workspace))

    body = text_of(await call(tool, pattern="*.py", limit=2))

    assert body.splitlines()[:2] == ["f0.py", "f1.py"]
    assert "2 results limit reached. Use limit=4 for more, or refine pattern" in body


async def test_no_results(workspace: Path, call: Call) -> None:
    write(workspace / "a.py")
    tool = create_find_tool(str(workspace))

    assert text_of(await call(tool, pattern="*.rs")) == "No files found matching pattern"


async def test_missing_path_is_reported(workspace: Path, call: Call) -> None:
    tool = create_find_tool(str(workspace))

    with pytest.raises(ValueError, match="Path not found"):
        await call(tool, pattern="*.py", path="nope")
