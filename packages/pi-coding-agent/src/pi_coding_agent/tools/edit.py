"""``edit``：对单个文件做一处或多处精确文本替换。

对应上游 ``core/tools/edit.ts``。工具本身只负责 I/O 与形态还原，匹配与替换在
:mod:`pi_coding_agent.tools.edit_diff`。

## 为什么一次调用可以带多段替换

模型改一个文件的三处内容时，如果拆成三次调用，每次都要重读文件、每次都可能因为
中间状态而失配；更糟的是第二次的 ``oldText`` 可能被第一次的替换改掉了。一次调用带
多段、全部对**同一份原文**匹配，把"多段编辑"变成一个原子操作。

## 参数修补（``prepare_arguments``）

真实模型有两种常见写法与声明的 schema 不符：

- 把 ``edits`` 写成 JSON **字符串**（Opus 4.6 / GLM-5.1 有这种行为）；
- 把单段编辑写成顶层 ``oldText``/``newText``（旧版工具声明的形状）。

这两类都在校验**之前**修好。它们属于"这一个工具的参数历史"，与厂商无关，因此放在
工具里；修好之后仍要走完整的 schema 校验，执行代码不再自己判一遍。

## 换行、BOM 与写回

匹配在 LF 归一化、无 BOM 的文本上做；写回时按**原文件**的换行风格与 BOM 还原。
一个 CRLF 文件不能因为一次编辑变成混合换行——那样整篇文件的 diff 都会变脏，
后续的 ``git diff`` 也看不出真实改动。

## 编码与二进制保护

读到的字节按 ``encoding``（默认 ``utf-8``）严格解码，写回用同一个编码。宽松解码会把
无法识别的字节变成 ``U+FFFD``，一次成功报告背后是整篇文件被改写。解码、编码两步都在
**打开写句柄之前**完成：任何一步失败都抛 :class:`EditError`，文件字节保持原样。含 NUL
字节的文件按二进制拒绝，避免把编译产物、UTF-16 数据当文本重写。
"""

from __future__ import annotations

import json
from typing import Final

from pi_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from pi_ai.cancel import CancelToken
from pi_ai.types import JsonValue, TextContent
from pi_coding_agent.tools.args import object_list_arg, optional_string_arg, string_arg
from pi_coding_agent.tools.edit_diff import (
    Edit,
    EditError,
    apply_edits,
    detect_line_ending,
    normalize_to_lf,
    restore_line_endings,
    split_bom,
)
from pi_coding_agent.tools.mutation_queue import DEFAULT_MUTATION_QUEUE, FileMutationQueue
from pi_coding_agent.tools.operations import (
    FileOperations,
    LocalFileOperations,
    ensure_not_cancelled,
)
from pi_coding_agent.tools.path_utils import resolve_to_cwd

#: 不传 ``encoding`` 时使用的文本编码。写回时用同一个值。
DEFAULT_EDIT_ENCODING: Final[str] = "utf-8"

EDIT_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "Path to the file to edit (relative or absolute)",
        },
        "encoding": {
            "type": "string",
            "description": (
                "Text encoding of the file (default: utf-8). The file is decoded strictly "
                "with this encoding and written back with the same one. Use gbk, shift_jis "
                "or latin-1 for files that are not UTF-8."
            ),
        },
        "edits": {
            "type": "array",
            "description": (
                "One or more targeted replacements. Each edit is matched against the original "
                "file, not incrementally. Do not include overlapping or nested edits. If two "
                "changes touch the same block or nearby lines, merge them into one edit instead."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "oldText": {
                        "type": "string",
                        "description": (
                            "Exact text for one targeted replacement. It must be unique in the "
                            "original file and must not overlap with any other edits[].oldText "
                            "in the same call."
                        ),
                    },
                    "newText": {
                        "type": "string",
                        "description": "Replacement text for this targeted edit.",
                    },
                },
                "required": ["oldText", "newText"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["path", "edits"],
    "additionalProperties": False,
}


def decode_edit_source(raw: bytes, path: str, encoding: str) -> str:
    """把待编辑的字节严格解码成文本；失败时抛 ``EditError``，调用方不会写文件。"""
    if b"\x00" in raw:
        raise EditError(
            f"Could not edit file: {path}. The file contains NUL bytes and appears to be binary. "
            "edit only writes text files. Convert it to a text encoding before editing."
        )
    try:
        return raw.decode(encoding)
    except UnicodeDecodeError as error:
        bad_byte = raw[error.start : error.start + 1].hex() or "end of file"
        raise EditError(
            f"Could not edit file: {path}. The file is not valid {encoding}: "
            f"byte 0x{bad_byte} at offset {error.start} ({error.reason}). "
            "The file was left unchanged. Pass the matching encoding "
            '(for example encoding="gbk") or convert the file to UTF-8 before editing.'
        ) from error
    except LookupError as error:
        raise EditError(
            f"Could not edit file: {path}. Unknown encoding {encoding!r}. "
            "Use a Python codec name such as utf-8, gbk, shift_jis or latin-1."
        ) from error


def encode_edit_content(content: str, path: str, encoding: str) -> bytes:
    """按读时相同的编码写回；编码失败时抛 ``EditError``，文件保持原样。"""
    try:
        return content.encode(encoding)
    except UnicodeEncodeError as error:
        raise EditError(
            f"Could not edit file: {path}. The replacement text cannot be encoded as "
            f"{encoding} (character {error.object[error.start]!r} at position {error.start}). "
            "The file was left unchanged. Use characters representable in this encoding, "
            "or convert the file to UTF-8 first."
        ) from error


def create_edit_tool(
    cwd: str,
    *,
    operations: FileOperations | None = None,
    queue: FileMutationQueue | None = None,
) -> AgentTool:
    """构造 ``edit`` 工具。``cwd`` 是相对路径的基准目录。"""
    ops: FileOperations = operations if operations is not None else LocalFileOperations()
    mutations = queue if queue is not None else DEFAULT_MUTATION_QUEUE

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: ToolUpdateSink,
    ) -> AgentToolResult:
        path = string_arg(args, "path")
        edits = [
            Edit(string_arg(item, "oldText"), string_arg(item, "newText"))
            for item in object_list_arg(args, "edits")
        ]
        encoding_arg = optional_string_arg(args, "encoding")
        encoding = DEFAULT_EDIT_ENCODING if encoding_arg is None else encoding_arg
        absolute_path = resolve_to_cwd(path, cwd)

        async def edit() -> AgentToolResult:
            ensure_not_cancelled(signal)
            try:
                await ops.check_access(absolute_path, write=True)
            except OSError as error:
                raise EditError(f"Could not edit file: {path}. {error}.") from error

            raw = await ops.read_bytes(absolute_path)
            ensure_not_cancelled(signal)
            source = decode_edit_source(raw, path, encoding)

            bom, content = split_bom(source)
            ending = detect_line_ending(content)
            applied = apply_edits(normalize_to_lf(content), edits, path)
            final_content = bom + restore_line_endings(applied.new_content, ending)
            final_bytes = encode_edit_content(final_content, path, encoding)

            await ops.write_bytes(absolute_path, final_bytes)
            ensure_not_cancelled(signal)
            return AgentToolResult(
                content=[
                    TextContent(text=f"Successfully replaced {len(edits)} block(s) in {path}.")
                ],
                details={
                    "path": absolute_path,
                    "diff": applied.diff,
                    "patch": applied.patch,
                    "first_changed_line": applied.first_changed_line,
                    "encoding": encoding,
                },
            )

        return await mutations.run(absolute_path, edit)

    return AgentTool(
        name="edit",
        label="edit",
        description=(
            "Edit a single file using exact text replacement. Every edits[].oldText must match "
            "a unique, non-overlapping region of the original file. If two changes affect the "
            "same block or nearby lines, merge them into one edit instead of emitting "
            "overlapping edits. Do not include large unchanged regions just to connect distant "
            "changes. Files are decoded strictly as UTF-8 by default; pass encoding for "
            "text files in other encodings."
        ),
        parameters=EDIT_PARAMETERS,
        execute=execute,
        prepare_arguments=prepare_edit_arguments,
    )


def prepare_edit_arguments(args: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """把"JSON 字符串形式的 edits"与"顶层 oldText/newText"修成 schema 认可的形状。

    修补是**幂等**的：已经是正确形状的参数原样返回（复制一份，不改调用方的对象）。
    """
    prepared = dict(args)
    edits = prepared.get("edits")
    if isinstance(edits, str):
        prepared["edits"] = _parse_edits_string(edits)
    elif is_single_edit(edits):
        prepared["edits"] = [edits]

    legacy_old = prepared.get("oldText")
    legacy_new = prepared.get("newText")
    if isinstance(legacy_old, str) and isinstance(legacy_new, str):
        merged = prepared.get("edits")
        collected = list(merged) if isinstance(merged, list) else []
        collected.append({"oldText": legacy_old, "newText": legacy_new})
        prepared["edits"] = collected
        del prepared["oldText"]
        del prepared["newText"]
    return prepared


def is_single_edit(value: JsonValue) -> bool:
    """``{"oldText": str, "newText": str}`` 这样的单个编辑对象。"""
    if not isinstance(value, dict):
        return False
    return isinstance(value.get("oldText"), str) and isinstance(value.get("newText"), str)


def _parse_edits_string(raw: str) -> JsonValue:
    try:
        parsed: JsonValue = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError(
            f"edits was a string but not valid JSON ({error.msg} at position {error.pos}); "
            "pass edits as an array of {oldText, newText} objects."
        ) from error
    if isinstance(parsed, list):
        return parsed
    if is_single_edit(parsed):
        return [parsed]
    return parsed


PROMPT_SNIPPET = (
    "Make precise file edits with exact text replacement, "
    "including multiple disjoint edits in one call"
)

PROMPT_GUIDELINES: tuple[str, ...] = (
    "Use edit for precise changes (edits[].oldText must match exactly)",
    "When changing multiple separate locations in one file, use one edit call with "
    "multiple entries in edits[] instead of multiple edit calls",
    "Each edits[].oldText is matched against the original file, not after earlier edits "
    "are applied. Do not emit overlapping or nested edits. Merge nearby changes into one edit.",
    "Keep edits[].oldText as small as possible while still being unique in the file. "
    "Do not pad with large unchanged regions.",
)


__all__ = [
    "DEFAULT_EDIT_ENCODING",
    "EDIT_PARAMETERS",
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "create_edit_tool",
    "decode_edit_source",
    "encode_edit_content",
    "is_single_edit",
    "prepare_edit_arguments",
]
