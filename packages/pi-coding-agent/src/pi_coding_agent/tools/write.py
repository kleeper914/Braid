"""``write``：创建或整篇覆盖一个文件。

对应上游 ``core/tools/write.ts``。这个工具故意做得很笨——没有追加、没有补丁、
没有"保留原格式"：整篇覆盖是唯一语义，所以它只适合**新文件**和**完整重写**。
想改几行请用 ``edit``：``write`` 会把模型没重写到的内容全部丢掉。

两条与上游一致的行为：

- **自动创建父目录**。模型经常写 ``src/new/module.py`` 而目录还不存在，
  让它先调一次 ``bash mkdir -p`` 只是多一次往返。
- **成功后返回给定的路径原文**（不是绝对路径）。模型用它自己的写法确认"我写的是
  这个文件"，换成绝对路径会让它在后续调用里混用两种写法。
"""

from __future__ import annotations

import os

from pi_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from pi_ai.cancel import CancelToken
from pi_ai.types import JsonValue, TextContent
from pi_coding_agent.tools.args import string_arg
from pi_coding_agent.tools.mutation_queue import (
    DEFAULT_MUTATION_QUEUE,
    FileMutationQueue,
)
from pi_coding_agent.tools.operations import (
    FileOperations,
    LocalFileOperations,
    ensure_not_cancelled,
)
from pi_coding_agent.tools.path_utils import resolve_to_cwd

WRITE_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "Path to the file to write (relative or absolute)",
        },
        "content": {"type": "string", "description": "Content to write to the file"},
    },
    "required": ["path", "content"],
    "additionalProperties": False,
}


def create_write_tool(
    cwd: str,
    *,
    operations: FileOperations | None = None,
    queue: FileMutationQueue | None = None,
) -> AgentTool:
    """构造 ``write`` 工具。``queue`` 决定与谁互斥：默认是进程级队列。"""
    ops: FileOperations = operations if operations is not None else LocalFileOperations()
    mutations = queue if queue is not None else DEFAULT_MUTATION_QUEUE

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: ToolUpdateSink,
    ) -> AgentToolResult:
        path = string_arg(args, "path")
        content = string_arg(args, "content")
        absolute_path = resolve_to_cwd(path, cwd)

        async def write() -> AgentToolResult:
            # 取消检查放在队列**内部**：在队列外检查完再排队，等锁期间可能被取消，
            # 于是"检查通过"变成一句过期的话。放在里面则与写入同一临界区。
            ensure_not_cancelled(signal)
            await ops.mkdir(os.path.dirname(absolute_path))
            ensure_not_cancelled(signal)
            await ops.write_text(absolute_path, content)
            ensure_not_cancelled(signal)
            return AgentToolResult(
                content=[TextContent(text=f"Successfully wrote to {path}")],
                details={"path": absolute_path, "bytes": len(content.encode("utf-8"))},
            )

        return await mutations.run(absolute_path, write)

    return AgentTool(
        name="write",
        label="write",
        description=(
            "Write content to a file. Creates the file if it doesn't exist, overwrites if it "
            "does. Automatically creates parent directories."
        ),
        parameters=WRITE_PARAMETERS,
        execute=execute,
    )


PROMPT_SNIPPET = "Create or overwrite files"

PROMPT_GUIDELINES: tuple[str, ...] = ("Use write only for new files or complete rewrites.",)


__all__ = ["PROMPT_GUIDELINES", "PROMPT_SNIPPET", "WRITE_PARAMETERS", "create_write_tool"]
