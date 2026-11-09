"""``write`` 的行为测试：建父目录、整篇覆盖、只读文件失败。"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from braid_agent.tools import AgentToolResult
from braid_coding_agent.tools.write import create_write_tool

Call = Callable[..., Awaitable[AgentToolResult]]


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content)


async def test_creates_parent_directories(workspace: Path, call: Call) -> None:
    tool = create_write_tool(str(workspace))

    result = await call(tool, path="a/b/c.txt", content="hi")

    assert text_of(result) == "Successfully wrote to a/b/c.txt"
    assert (workspace / "a" / "b" / "c.txt").read_text(encoding="utf-8") == "hi"


async def test_overwrites_existing_content(workspace: Path, call: Call) -> None:
    target = workspace / "note.txt"
    target.write_text("old content that is longer", encoding="utf-8")
    tool = create_write_tool(str(workspace))

    await call(tool, path="note.txt", content="new")

    assert target.read_text(encoding="utf-8") == "new"


async def test_preserves_content_byte_for_byte(workspace: Path, call: Call) -> None:
    tool = create_write_tool(str(workspace))
    content = "第一行\r\n第二行\n\ttabbed\n"

    await call(tool, path="mixed.txt", content=content)

    # 写入不做换行转换：工具拿到的就是写下去的。
    assert (workspace / "mixed.txt").read_bytes() == content.encode("utf-8")


async def test_reports_byte_count_in_details(workspace: Path, call: Call) -> None:
    tool = create_write_tool(str(workspace))

    result = await call(tool, path="cn.txt", content="中文")

    assert result.details is not None
    assert result.details["bytes"] == 6


@pytest.mark.skipif(os.geteuid() == 0, reason="root 无视文件权限位")
async def test_read_only_file_raises(workspace: Path, call: Call) -> None:
    target = workspace / "locked.txt"
    target.write_text("x", encoding="utf-8")
    target.chmod(0o444)
    tool = create_write_tool(str(workspace))

    with pytest.raises(PermissionError):
        await call(tool, path="locked.txt", content="y")


async def test_parameters_match_the_declared_schema(workspace: Path) -> None:
    tool = create_write_tool(str(workspace))
    assert tool.parameters["required"] == ["path", "content"]
    properties = tool.parameters["properties"]
    assert isinstance(properties, dict)
    assert set(properties) == {"path", "content"}
