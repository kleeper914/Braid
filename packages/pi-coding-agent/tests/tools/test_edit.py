"""``edit`` 的行为测试：精确匹配、多段、重叠、CRLF/BOM、diff/patch、参数修补。

重点是"失败时不能写文件"：替换前的每一步校验都必须让磁盘保持不变，否则模型会拿到
一个"报错但文件已经改了"的状态，后面的推理全部建立在错误前提上。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from pi_agent.tools import AgentToolResult
from pi_ai.types import ToolCall
from pi_ai.validation import ToolArgumentsError, validate_tool_arguments
from pi_coding_agent.tools.edit import create_edit_tool, prepare_edit_arguments
from pi_coding_agent.tools.edit_diff import Edit, EditError, apply_edits

Call = Callable[..., Awaitable[AgentToolResult]]


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content)


def write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="")
    return path


# ------------------------------------------------------------------ 正常路径


async def test_replaces_one_block(workspace: Path, call: Call) -> None:
    target = write(workspace / "a.txt", "alpha\nbeta\ngamma\n")
    tool = create_edit_tool(str(workspace))

    result = await call(tool, path="a.txt", edits=[{"oldText": "beta", "newText": "BETA"}])

    assert text_of(result) == "Successfully replaced 1 block(s) in a.txt."
    assert target.read_text(encoding="utf-8") == "alpha\nBETA\ngamma\n"


async def test_multiple_edits_match_the_original_not_each_other(
    workspace: Path, call: Call
) -> None:
    target = write(workspace / "a.txt", "one\ntwo\nthree\n")
    tool = create_edit_tool(str(workspace))

    await call(
        tool,
        path="a.txt",
        edits=[
            {"oldText": "one", "newText": "two"},
            {"oldText": "two", "newText": "three"},
        ],
    )

    # 两段都对着原文匹配：第一段把 one→two，第二段把（原文的）two→three。
    assert target.read_text(encoding="utf-8") == "two\nthree\nthree\n"


async def test_diff_and_patch_are_reported_in_details(workspace: Path, call: Call) -> None:
    write(workspace / "a.txt", "keep\ndrop\nkeep\n")
    tool = create_edit_tool(str(workspace))

    result = await call(tool, path="a.txt", edits=[{"oldText": "drop", "newText": "kept"}])

    details = result.details
    assert details is not None
    diff = details["diff"]
    patch = details["patch"]
    assert isinstance(diff, str)
    assert isinstance(patch, str)
    assert "-2 drop" in diff
    assert "+2 kept" in diff
    assert patch.startswith("--- a.txt\n+++ a.txt\n@@")
    assert details["first_changed_line"] == 2


async def test_crlf_line_endings_survive(workspace: Path, call: Call) -> None:
    target = write(workspace / "win.txt", "alpha\r\nbeta\r\ngamma\r\n")
    tool = create_edit_tool(str(workspace))

    await call(tool, path="win.txt", edits=[{"oldText": "beta", "newText": "BETA"}])

    assert target.read_bytes() == b"alpha\r\nBETA\r\ngamma\r\n"


async def test_bom_survives_and_is_not_part_of_the_match(workspace: Path, call: Call) -> None:
    target = write(workspace / "bom.txt", "\ufeffalpha\nbeta\n")
    tool = create_edit_tool(str(workspace))

    await call(tool, path="bom.txt", edits=[{"oldText": "alpha", "newText": "ALPHA"}])

    assert target.read_bytes() == "\ufeffALPHA\nbeta\n".encode()


# ------------------------------------------------------------------ 失败路径


async def test_missing_text_is_reported_and_file_untouched(workspace: Path, call: Call) -> None:
    target = write(workspace / "a.txt", "alpha\n")
    tool = create_edit_tool(str(workspace))

    with pytest.raises(EditError, match=r"Could not find the exact text in a\.txt"):
        await call(tool, path="a.txt", edits=[{"oldText": "nope", "newText": "x"}])

    assert target.read_text(encoding="utf-8") == "alpha\n"


async def test_ambiguous_text_is_rejected(workspace: Path, call: Call) -> None:
    write(workspace / "a.txt", "same\nsame\n")
    tool = create_edit_tool(str(workspace))

    with pytest.raises(EditError, match=r"Found 2 occurrences of the text in a\.txt"):
        await call(tool, path="a.txt", edits=[{"oldText": "same", "newText": "once"}])


async def test_overlapping_edits_are_rejected(workspace: Path, call: Call) -> None:
    write(workspace / "a.txt", "abcdef\n")
    tool = create_edit_tool(str(workspace))

    with pytest.raises(EditError, match=r"edits\[0\] and edits\[1\] overlap in a.txt"):
        await call(
            tool,
            path="a.txt",
            edits=[
                {"oldText": "abcd", "newText": "x"},
                {"oldText": "cdef", "newText": "y"},
            ],
        )


async def test_identical_replacement_is_rejected(workspace: Path, call: Call) -> None:
    write(workspace / "a.txt", "abc\n")
    tool = create_edit_tool(str(workspace))

    with pytest.raises(EditError, match=r"No changes made to a\.txt"):
        await call(tool, path="a.txt", edits=[{"oldText": "abc", "newText": "abc"}])


async def test_missing_file_is_reported_as_could_not_edit(workspace: Path, call: Call) -> None:
    tool = create_edit_tool(str(workspace))

    with pytest.raises(EditError, match=r"Could not edit file: nope\.txt"):
        await call(tool, path="nope.txt", edits=[{"oldText": "a", "newText": "b"}])


async def test_empty_old_text_is_rejected(workspace: Path, call: Call) -> None:
    write(workspace / "a.txt", "abc")
    tool = create_edit_tool(str(workspace))

    with pytest.raises(EditError, match=r"oldText must not be empty in a\.txt"):
        await call(tool, path="a.txt", edits=[{"oldText": "", "newText": "x"}])


# --------------------------------------------------------------- 参数修补


def test_edits_as_json_string_is_parsed() -> None:
    prepared = prepare_edit_arguments(
        {"path": "a.txt", "edits": '[{"oldText": "a", "newText": "b"}]'}
    )
    assert prepared["edits"] == [{"oldText": "a", "newText": "b"}]


def test_single_edit_object_is_wrapped_in_a_list() -> None:
    prepared = prepare_edit_arguments({"path": "a.txt", "edits": {"oldText": "a", "newText": "b"}})
    assert prepared["edits"] == [{"oldText": "a", "newText": "b"}]


def test_legacy_top_level_old_text_is_merged_into_edits() -> None:
    prepared = prepare_edit_arguments(
        {
            "path": "a.txt",
            "oldText": "a",
            "newText": "b",
            "edits": [{"oldText": "c", "newText": "d"}],
        }
    )
    assert prepared["edits"] == [
        {"oldText": "c", "newText": "d"},
        {"oldText": "a", "newText": "b"},
    ]
    assert "oldText" not in prepared
    assert "newText" not in prepared


def test_prepare_does_not_mutate_the_input() -> None:
    original = {"path": "a.txt", "edits": [{"oldText": "a", "newText": "b"}]}
    prepare_edit_arguments(original)
    assert original == {"path": "a.txt", "edits": [{"oldText": "a", "newText": "b"}]}


def test_invalid_edits_string_reports_the_json_problem() -> None:
    with pytest.raises(ValueError, match="edits was a string but not valid JSON"):
        prepare_edit_arguments({"path": "a.txt", "edits": "[{oops}]"})


def test_tool_validates_the_patched_arguments(workspace: Path) -> None:
    """修补之后仍要走 schema 校验：漏掉 edits 的调用不会进到执行代码。"""
    tool = create_edit_tool(str(workspace))
    assert tool.prepare_arguments is not None
    call = ToolCall(
        id="call_1",
        name="edit",
        arguments={"path": "a.txt", "oldText": "a", "newText": "b"},
    )
    patched = ToolCall(
        id=call.id,
        name=call.name,
        arguments=tool.prepare_arguments(call.arguments),
    )
    assert validate_tool_arguments(tool.parameters, patched) == {
        "path": "a.txt",
        "edits": [{"oldText": "a", "newText": "b"}],
    }

    with pytest.raises(ToolArgumentsError, match="edits"):
        validate_tool_arguments(
            tool.parameters, ToolCall(id="c", name="edit", arguments={"path": "a.txt"})
        )


# ----------------------------------------------------------- 纯函数补充


def test_apply_edits_reports_first_changed_line_on_append() -> None:
    applied = apply_edits("a\nb\n", [Edit("b", "b\nc")], "x.txt")
    assert applied.new_content == "a\nb\nc\n"
    # 新增的 "c" 在新文件里是第 3 行；第 2 行的 "b" 本身没变。
    assert applied.first_changed_line == 3
