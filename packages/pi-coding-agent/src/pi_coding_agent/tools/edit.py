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
"""

from __future__ import annotations

import json

from pi_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from pi_ai.cancel import CancelToken
from pi_ai.types import JsonValue, TextContent
from pi_coding_agent.tools.args import object_list_arg, string_arg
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

EDIT_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "Path to the file to edit (relative or absolute)",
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
        absolute_path = resolve_to_cwd(path, cwd)

        async def edit() -> AgentToolResult:
            ensure_not_cancelled(signal)
            try:
                await ops.check_access(absolute_path, write=True)
            except OSError as error:
                raise EditError(f"Could not edit file: {path}. {error}.") from error

            raw = (await ops.read_bytes(absolute_path)).decode("utf-8", errors="replace")
            ensure_not_cancelled(signal)

            bom, content = split_bom(raw)
            ending = detect_line_ending(content)
            applied = apply_edits(normalize_to_lf(content), edits, path)
            final_content = bom + restore_line_endings(applied.new_content, ending)

            await ops.write_text(absolute_path, final_content)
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
            "changes."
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
    "EDIT_PARAMETERS",
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "create_edit_tool",
    "is_single_edit",
    "prepare_edit_arguments",
]
