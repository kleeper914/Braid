"""``edit`` 的行为测试：精确匹配、多段、重叠、CRLF/BOM、diff/patch、参数修补、编码边界。

重点是"失败时不能写文件"：替换前的每一步校验都必须让磁盘保持不变，否则模型会拿到
一个"报错但文件已经改了"的状态，后面的推理全部建立在错误前提上。编码失败也一样，
严格解码与写回编码都要发生在打开写句柄之前。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from braid_agent.tools import AgentToolResult
from braid_ai.types import ToolCall
from braid_ai.validation import ToolArgumentsError, validate_tool_arguments
from braid_coding_agent.tools.edit import (
    DEFAULT_EDIT_ENCODING,
    create_edit_tool,
    decode_edit_source,
    encode_edit_content,
    prepare_edit_arguments,
)
from braid_coding_agent.tools.edit_diff import Edit, EditError, apply_edits

Call = Callable[..., Awaitable[AgentToolResult]]


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content)


def write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="")
    return path


def write_raw(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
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


async def test_valid_utf8_multibyte_content_round_trips_byte_for_byte(
    workspace: Path, call: Call
) -> None:
    """合法 UTF-8 文件不会因为严格解码改动任何未触及的字节。"""
    target = write(workspace / "zh.txt", "状态：待办\n编号：A1\n")
    tool = create_edit_tool(str(workspace))

    result = await call(tool, path="zh.txt", edits=[{"oldText": "A1", "newText": "A2"}])

    assert target.read_bytes() == "状态：待办\n编号：A2\n".encode(DEFAULT_EDIT_ENCODING)
    assert result.details is not None
    assert result.details["encoding"] == DEFAULT_EDIT_ENCODING


async def test_explicit_utf8_keeps_bom_and_crlf(workspace: Path, call: Call) -> None:
    target = write(workspace / "win.txt", "\ufeffalpha\r\nbeta\r\n")
    tool = create_edit_tool(str(workspace))

    await call(
        tool,
        path="win.txt",
        encoding="utf-8",
        edits=[{"oldText": "beta", "newText": "BETA"}],
    )

    assert target.read_bytes() == "\ufeffalpha\r\nBETA\r\n".encode(DEFAULT_EDIT_ENCODING)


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


# --------------------------------------------------------- 编码与二进制边界


async def test_gbk_file_is_rejected_by_default_and_bytes_are_unchanged(
    workspace: Path, call: Call
) -> None:
    """默认路径严格解码：不把 GBK 字节替换成 U+FFFD 再整篇写回。"""
    original = "状态：待办\n编号：A1\n".encode("gbk")
    target = write_raw(workspace / "gbk.txt", original)
    tool = create_edit_tool(str(workspace))

    with pytest.raises(EditError) as caught:
        await call(tool, path="gbk.txt", edits=[{"oldText": "A1", "newText": "A2"}])

    message = str(caught.value)
    assert "gbk.txt" in message
    assert "not valid utf-8" in message
    assert "offset" in message
    assert "left unchanged" in message
    assert 'encoding="gbk"' in message
    assert target.read_bytes() == original


async def test_invalid_utf8_byte_reports_its_offset_and_leaves_file_untouched(
    workspace: Path, call: Call
) -> None:
    original = b"alpha\n\xffbeta\n"
    target = write_raw(workspace / "broken.txt", original)
    tool = create_edit_tool(str(workspace))

    with pytest.raises(EditError) as caught:
        await call(tool, path="broken.txt", edits=[{"oldText": "beta", "newText": "BETA"}])

    message = str(caught.value)
    assert "0xff at offset 6" in message
    assert "invalid start byte" in message
    assert target.read_bytes() == original


async def test_nul_byte_file_is_rejected_as_binary(workspace: Path, call: Call) -> None:
    original = b"id=A1\x00\x01\x02"
    target = write_raw(workspace / "blob.bin", original)
    tool = create_edit_tool(str(workspace))

    with pytest.raises(EditError, match="NUL bytes"):
        await call(tool, path="blob.bin", edits=[{"oldText": "A1", "newText": "A2"}])

    assert target.read_bytes() == original


async def test_unknown_encoding_is_reported_without_writing(workspace: Path, call: Call) -> None:
    original = b"alpha\n"
    target = write_raw(workspace / "a.txt", original)
    tool = create_edit_tool(str(workspace))

    with pytest.raises(EditError, match="Unknown encoding"):
        await call(
            tool,
            path="a.txt",
            encoding="no-such-codec",
            edits=[{"oldText": "alpha", "newText": "ALPHA"}],
        )

    assert target.read_bytes() == original


async def test_empty_encoding_is_rejected_instead_of_falling_back(
    workspace: Path, call: Call
) -> None:
    original = b"alpha\n"
    target = write_raw(workspace / "a.txt", original)
    tool = create_edit_tool(str(workspace))

    with pytest.raises(EditError, match="Unknown encoding"):
        await call(
            tool, path="a.txt", encoding="", edits=[{"oldText": "alpha", "newText": "ALPHA"}]
        )

    assert target.read_bytes() == original


async def test_replacement_that_cannot_be_encoded_leaves_file_untouched(
    workspace: Path, call: Call
) -> None:
    """写回编码在打开写句柄之前完成：编码失败不能先截断原文件。"""
    original = b"id=A1\n" + "状态".encode("gbk")
    target = write_raw(workspace / "gbk.txt", original)
    tool = create_edit_tool(str(workspace))

    with pytest.raises(EditError, match="cannot be encoded as gbk"):
        await call(
            tool,
            path="gbk.txt",
            encoding="gbk",
            edits=[{"oldText": "A1", "newText": "🚀"}],
        )

    assert target.read_bytes() == original


async def test_gbk_bytes_that_happen_to_be_valid_utf8_are_not_corrupted(
    workspace: Path, call: Call
) -> None:
    """合法 UTF-8 字节序列往返无损；严格解码不负责识别编码，匹配失败也不写盘。"""
    original = "状态".encode("gbk")
    target = write_raw(workspace / "g.txt", original)
    tool = create_edit_tool(str(workspace))

    with pytest.raises(EditError, match="Could not find the exact text"):
        await call(tool, path="g.txt", edits=[{"oldText": "状态", "newText": "完成"}])

    assert target.read_bytes() == original


async def test_explicit_gbk_decodes_and_writes_back_as_gbk(workspace: Path, call: Call) -> None:
    """显式 GBK 同时保留 CRLF：写回字节与原编码一致。"""
    original = "状态：待办\r\n编号：A1\r\n".encode("gbk")
    target = write_raw(workspace / "gbk.txt", original)
    tool = create_edit_tool(str(workspace))

    result = await call(
        tool,
        path="gbk.txt",
        encoding="gbk",
        edits=[{"oldText": "待办", "newText": "完成"}],
    )

    assert target.read_bytes() == "状态：完成\r\n编号：A1\r\n".encode("gbk")
    assert text_of(result) == "Successfully replaced 1 block(s) in gbk.txt."
    assert result.details is not None
    assert result.details["encoding"] == "gbk"


async def test_explicit_shift_jis_decodes_and_writes_back_as_shift_jis(
    workspace: Path, call: Call
) -> None:
    original = "状態：TODO\n".encode("shift_jis")
    target = write_raw(workspace / "sjis.txt", original)
    tool = create_edit_tool(str(workspace))

    await call(
        tool,
        path="sjis.txt",
        encoding="shift_jis",
        edits=[{"oldText": "TODO", "newText": "DONE"}],
    )

    assert target.read_bytes() == "状態：DONE\n".encode("shift_jis")


async def test_explicit_latin1_keeps_every_original_byte(workspace: Path, call: Call) -> None:
    original = b"a\xffb\n"
    target = write_raw(workspace / "latin.txt", original)
    tool = create_edit_tool(str(workspace))

    await call(
        tool,
        path="latin.txt",
        encoding="latin-1",
        edits=[{"oldText": "a", "newText": "z"}],
    )

    assert target.read_bytes() == b"z\xffb\n"


def test_schema_accepts_an_optional_encoding(workspace: Path) -> None:
    tool = create_edit_tool(str(workspace))
    tool_call = ToolCall(
        id="c",
        name="edit",
        arguments={
            "path": "a.txt",
            "encoding": "gbk",
            "edits": [{"oldText": "a", "newText": "b"}],
        },
    )

    assert validate_tool_arguments(tool.parameters, tool_call)["encoding"] == "gbk"


def test_decode_edit_source_uses_the_requested_encoding() -> None:
    raw = "备注：待办".encode("gbk")
    assert decode_edit_source(raw, "a.txt", "gbk") == "备注：待办"
    with pytest.raises(EditError, match="not valid utf-8"):
        decode_edit_source(raw, "a.txt", "utf-8")


def test_encode_edit_content_reports_unrepresentable_characters() -> None:
    with pytest.raises(EditError, match="cannot be encoded as gbk"):
        encode_edit_content("状态🚀", "a.txt", "gbk")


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
