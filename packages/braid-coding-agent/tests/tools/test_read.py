"""``read`` 的行为测试：截断可继续、首行超限给回退命令、图片占位、错误可读。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from braid_agent.tools import AgentTool, AgentToolResult
from braid_ai.cancel import CancelToken
from braid_coding_agent.tools.operations import OperationAborted
from braid_coding_agent.tools.read import create_read_tool

Call = Callable[..., Awaitable[AgentToolResult]]


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content)


async def _ignore(_result: AgentToolResult) -> None:
    return None


async def test_reads_a_small_text_file(workspace: Path, call: Call) -> None:
    (workspace / "note.txt").write_text("hello\nworld\n", encoding="utf-8")
    tool = create_read_tool(str(workspace))

    result = await call(tool, path="note.txt")

    assert result.is_error is False
    assert text_of(result) == "hello\nworld\n"
    assert result.details is None


async def test_offset_and_limit_produce_a_continuation_notice(workspace: Path, call: Call) -> None:
    (workspace / "many.txt").write_text("\n".join(f"line{i}" for i in range(1, 11)))
    tool = create_read_tool(str(workspace))

    result = await call(tool, path="many.txt", offset=3, limit=2)

    body = text_of(result)
    assert body.startswith("line3\nline4")
    assert "[6 more lines in file. Use offset=5 to continue.]" in body


async def test_truncation_notice_points_at_the_next_offset(workspace: Path, call: Call) -> None:
    (workspace / "long.txt").write_text("\n".join(f"line{i}" for i in range(1, 30)))
    tool = create_read_tool(str(workspace), max_lines=5)

    result = await call(tool, path="long.txt")

    body = text_of(result)
    assert body.endswith("[Showing lines 1-5 of 29. Use offset=6 to continue.]")
    assert result.details is not None
    assert result.details["truncation"]["truncated_by"] == "lines"


async def test_first_line_over_the_byte_limit_suggests_bash(workspace: Path, call: Call) -> None:
    (workspace / "one-line.json").write_text("x" * 200)
    tool = create_read_tool(str(workspace), max_bytes=50)

    result = await call(tool, path="one-line.json")

    body = text_of(result)
    assert body.startswith("[Line 1 is 200B, exceeds 50B limit. Use bash: sed -n '1p'")
    assert "head -c 50]" in body


async def test_offset_beyond_end_is_an_error(workspace: Path, call: Call) -> None:
    (workspace / "short.txt").write_text("a\nb\n")
    tool = create_read_tool(str(workspace))

    with pytest.raises(ValueError, match=r"Offset 99 is beyond end of file \(3 lines total\)"):
        await call(tool, path="short.txt", offset=99)


async def test_missing_file_names_the_absolute_path(workspace: Path, call: Call) -> None:
    tool = create_read_tool(str(workspace))

    with pytest.raises(FileNotFoundError, match=r"missing\.txt"):
        await call(tool, path="missing.txt")


async def test_image_returns_a_placeholder_instead_of_bytes(workspace: Path, call: Call) -> None:
    (workspace / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
    tool = create_read_tool(str(workspace))

    result = await call(tool, path="shot.png")

    body = text_of(result)
    assert body.startswith("Read image file [image/png]")
    assert "does not send image content" in body
    assert result.details == {
        "image": {"path": str(workspace / "shot.png"), "mime_type": "image/png", "bytes": 40}
    }


async def test_binary_content_is_decoded_with_replacement_characters(
    workspace: Path, call: Call
) -> None:
    (workspace / "blob.bin").write_bytes(b"head\xff\xfetail")
    tool = create_read_tool(str(workspace))

    result = await call(tool, path="blob.bin")

    assert text_of(result) == "head" + "\ufffd" * 2 + "tail"


async def test_relative_paths_resolve_against_the_tool_cwd(workspace: Path, call: Call) -> None:
    nested = workspace / "sub"
    nested.mkdir()
    (nested / "a.txt").write_text("nested")
    tool = create_read_tool(str(workspace))

    assert text_of(await call(tool, path="sub/a.txt")) == "nested"
    assert text_of(await call(tool, path=str(nested / "a.txt"))) == "nested"


async def test_parameters_reject_unknown_fields(workspace: Path) -> None:
    tool: AgentTool = create_read_tool(str(workspace))
    assert tool.parameters["additionalProperties"] is False
    properties = tool.parameters["properties"]
    assert isinstance(properties, dict)
    assert set(properties) == {"path", "offset", "limit"}
    assert tool.parameters["required"] == ["path"]


async def test_cancelled_before_start_raises(workspace: Path) -> None:
    (workspace / "a.txt").write_text("x")
    tool = create_read_tool(str(workspace))
    token = CancelToken()
    token.cancel("user")

    with pytest.raises(OperationAborted, match="Operation aborted"):
        await tool.execute("call_1", {"path": "a.txt"}, token, _ignore)
