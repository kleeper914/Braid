"""``ls``：列出目录内容。

对应上游 ``core/tools/ls.ts``。三条与上游一致的行为值得记住：

- **目录带 ``/`` 后缀**。模型据此知道下一步该 ``ls`` 还是该 ``read``，不必再试探一次；
- **包含点文件**。``.gitignore``、``.github/`` 这类路径经常就是任务对象；
- **按名字排序且忽略大小写**。同一个目录两次列出的顺序一致，模型引用"第 3 个"才成立。

无法判断类型的条目（竞态删除、坏链接）按普通文件列出：``isdir`` 对它们返回假，
而列目录的目的不是审计，一个坏条目不该让整次调用失败。
"""

from __future__ import annotations

import os

from pi_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from pi_ai.cancel import CancelToken
from pi_ai.types import JsonValue, TextContent
from pi_coding_agent.tools.args import optional_integer_arg, optional_string_arg
from pi_coding_agent.tools.operations import (
    FileOperations,
    LocalFileOperations,
    ensure_not_cancelled,
)
from pi_coding_agent.tools.path_utils import resolve_to_cwd
from pi_coding_agent.tools.truncate import DEFAULT_MAX_BYTES, format_size, truncate_head

#: 默认条目数上限。与上游一致。
DEFAULT_LIMIT = 500

LS_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "Directory to list (default: current directory)",
        },
        "limit": {
            "type": "integer",
            "description": f"Maximum number of entries to return (default: {DEFAULT_LIMIT})",
        },
    },
    "additionalProperties": False,
}


def create_ls_tool(
    cwd: str,
    *,
    operations: FileOperations | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> AgentTool:
    """构造 ``ls`` 工具。``cwd`` 是相对路径的基准目录。"""
    ops: FileOperations = operations if operations is not None else LocalFileOperations()

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: ToolUpdateSink,
    ) -> AgentToolResult:
        target = optional_string_arg(args, "path")
        limit = max(1, optional_integer_arg(args, "limit") or DEFAULT_LIMIT)
        dir_path = resolve_to_cwd(target or ".", cwd)

        ensure_not_cancelled(signal)
        if not await ops.exists(dir_path):
            raise ValueError(f"Path not found: {dir_path}")
        if not await ops.is_dir(dir_path):
            raise ValueError(f"Not a directory: {dir_path}")

        entries = sorted(await ops.readdir(dir_path), key=str.lower)
        results: list[str] = []
        limit_reached = False
        for entry in entries:
            if len(results) >= limit:
                limit_reached = True
                break
            entry_path = os.path.join(dir_path, entry)
            is_dir = await ops.is_dir(entry_path)
            results.append(f"{entry}/" if is_dir else entry)

        if not results:
            return AgentToolResult(content=[TextContent(text="(empty directory)")])

        raw_output = "\n".join(results)
        truncation = truncate_head(raw_output, max_lines=len(results), max_bytes=max_bytes)
        details: dict[str, JsonValue] = {}
        notices: list[str] = []
        if limit_reached:
            notices.append(f"{limit} entries limit reached. Use limit={limit * 2} for more")
            details["entry_limit_reached"] = limit
        if truncation.truncated:
            notices.append(f"{format_size(max_bytes)} limit reached")
            details["truncation"] = truncation.to_details()
        output = truncation.content
        if notices:
            output += f"\n\n[{'. '.join(notices)}]"
        return AgentToolResult(
            content=[TextContent(text=output)], details=details if details else None
        )

    return AgentTool(
        name="ls",
        label="ls",
        description=(
            "List directory contents. Returns entries sorted alphabetically, with '/' suffix "
            f"for directories. Includes dotfiles. Output is truncated to {DEFAULT_LIMIT} entries "
            f"or {max_bytes // 1024}KB (whichever is hit first)."
        ),
        parameters=LS_PARAMETERS,
        execute=execute,
    )


PROMPT_SNIPPET = "List directory contents"

PROMPT_GUIDELINES: tuple[str, ...] = ()


__all__ = [
    "DEFAULT_LIMIT",
    "LS_PARAMETERS",
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "create_ls_tool",
]
