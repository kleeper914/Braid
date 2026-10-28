"""``read``：把文件内容变成模型可以继续行动的一段文本。

对应上游 ``core/tools/read.ts``。设计上的三件事按重要性排列：

1. **截断要可继续**。超过上限时附一句
   ``[Showing lines 1-2000 of 5000. Use offset=2001 to continue.]``——模型下一次调用
   就有了确切的参数，不必自己数行。
2. **首行超限要换工具**。一行 200KB 的文件（压缩后的 JS、单行 JSON）无论怎么截都
   凑不出"前 N 行"，这时给出 ``bash: sed -n '1p' … | head -c …`` 的替代命令。
3. **路径错误要说清是哪个路径**。模型写错路径很常见，错误里必须带绝对路径，
   否则它会在同一个错误上反复重试。

图片只返回占位文本（PLAN S10 非目标：图片输入留到可选轨道）。二进制文件不做特殊
识别：按 UTF-8 解码、非法字节替换成 ``�``，与上游 ``buffer.toString("utf-8")`` 一致。
"""

from __future__ import annotations

import os

from pi_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from pi_ai.cancel import CancelToken
from pi_ai.types import JsonValue, TextContent
from pi_coding_agent.tools.args import optional_integer_arg, string_arg
from pi_coding_agent.tools.operations import (
    FileOperations,
    LocalFileOperations,
    ensure_not_cancelled,
)
from pi_coding_agent.tools.path_utils import resolve_to_cwd
from pi_coding_agent.tools.truncate import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_LINES,
    byte_length,
    format_size,
    truncate_head,
)

#: 扩展名 → MIME。只看扩展名：读文件头再判断要多读一次，而模型给的路径通常带扩展名。
_IMAGE_MIME_TYPES: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
}

READ_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "Path to the file to read (relative or absolute)",
        },
        "offset": {
            "type": "integer",
            "description": "Line number to start reading from (1-indexed)",
        },
        "limit": {
            "type": "integer",
            "description": "Maximum number of lines to read",
        },
    },
    "required": ["path"],
    "additionalProperties": False,
}


def detect_image_mime_type(path: str) -> str | None:
    """按扩展名判断图片类型。不是图片返回 ``None``。"""
    return _IMAGE_MIME_TYPES.get(os.path.splitext(path)[1].lower())


def create_read_tool(
    cwd: str,
    *,
    operations: FileOperations | None = None,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> AgentTool:
    """构造 ``read`` 工具。``cwd`` 是相对路径的基准目录。"""
    ops: FileOperations = operations if operations is not None else LocalFileOperations()

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: ToolUpdateSink,
    ) -> AgentToolResult:
        path = string_arg(args, "path")
        offset = optional_integer_arg(args, "offset")
        limit = optional_integer_arg(args, "limit")
        absolute_path = resolve_to_cwd(path, cwd)

        ensure_not_cancelled(signal)
        if not await ops.exists(absolute_path):
            raise FileNotFoundError(f"File not found: {absolute_path}")
        await ops.check_access(absolute_path)
        ensure_not_cancelled(signal)

        mime_type = detect_image_mime_type(absolute_path)
        if mime_type is not None:
            size = len(await ops.read_bytes(absolute_path))
            return AgentToolResult(
                content=[
                    TextContent(
                        text=(
                            f"Read image file [{mime_type}] ({format_size(size)}).\n"
                            "[This build does not send image content to the model. "
                            "Use bash if you need to inspect it.]"
                        )
                    )
                ],
                details={"image": {"path": absolute_path, "mime_type": mime_type, "bytes": size}},
            )

        raw = await ops.read_bytes(absolute_path)
        ensure_not_cancelled(signal)
        text = raw.decode("utf-8", errors="replace")
        return _read_text(
            text, path=path, offset=offset, limit=limit, max_lines=max_lines, max_bytes=max_bytes
        )

    return AgentTool(
        name="read",
        label="read",
        description=(
            "Read the contents of a file. Supports text files; images are reported as a "
            f"placeholder. Output is truncated to {max_lines} lines or {max_bytes // 1024}KB "
            "(whichever is hit first). Use offset/limit for large files. When you need the "
            "full file, continue with offset until complete."
        ),
        parameters=READ_PARAMETERS,
        execute=execute,
    )


def _read_text(
    text: str,
    *,
    path: str,
    offset: int | None,
    limit: int | None,
    max_lines: int,
    max_bytes: int,
) -> AgentToolResult:
    """把文件文本按 offset/limit 与上限切好，拼出继续提示。纯函数，便于单测。"""
    all_lines = text.split("\n")
    total_lines = len(all_lines)
    start = max(0, offset - 1) if offset else 0
    start_display = start + 1
    if start >= total_lines:
        raise ValueError(f"Offset {offset} is beyond end of file ({total_lines} lines total)")

    user_limited: int | None = None
    if limit is not None:
        end = min(start + limit, total_lines)
        selected = "\n".join(all_lines[start:end])
        user_limited = end - start
    else:
        selected = "\n".join(all_lines[start:])

    truncation = truncate_head(selected, max_lines=max_lines, max_bytes=max_bytes)
    if truncation.first_line_exceeds_limit:
        first_line_size = format_size(byte_length(all_lines[start]))
        output = (
            f"[Line {start_display} is {first_line_size}, exceeds {format_size(max_bytes)} limit. "
            f"Use bash: sed -n '{start_display}p' {path} | head -c {max_bytes}]"
        )
        return AgentToolResult(
            content=[TextContent(text=output)], details={"truncation": truncation.to_details()}
        )

    if truncation.truncated:
        end_display = start_display + truncation.output_lines - 1
        next_offset = end_display + 1
        if truncation.truncated_by == "lines":
            notice = (
                f"\n\n[Showing lines {start_display}-{end_display} of {total_lines}. "
                f"Use offset={next_offset} to continue.]"
            )
        else:
            notice = (
                f"\n\n[Showing lines {start_display}-{end_display} of {total_lines} "
                f"({format_size(max_bytes)} limit). Use offset={next_offset} to continue.]"
            )
        return AgentToolResult(
            content=[TextContent(text=truncation.content + notice)],
            details={"truncation": truncation.to_details()},
        )

    if user_limited is not None and start + user_limited < total_lines:
        remaining = total_lines - (start + user_limited)
        next_offset = start + user_limited + 1
        return AgentToolResult(
            content=[
                TextContent(
                    text=(
                        f"{truncation.content}\n\n[{remaining} more lines in file. "
                        f"Use offset={next_offset} to continue.]"
                    )
                )
            ]
        )

    return AgentToolResult(content=[TextContent(text=truncation.content)])


#: 系统提示词里这一行怎么介绍 ``read``。空字符串表示不出现在工具清单里。
PROMPT_SNIPPET = "Read file contents"

#: 只有在 ``read`` 可执行时才出现的规则条目。
PROMPT_GUIDELINES: tuple[str, ...] = ("Use read to examine files instead of cat or sed.",)


__all__ = [
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "READ_PARAMETERS",
    "create_read_tool",
    "detect_image_mime_type",
]
