"""``find``：按 glob 模式找文件。

对应上游 ``core/tools/find.ts``（上游用 ``fd`` 子进程）。输出是**相对搜索目录**的
路径：模型拿到 ``src/app.ts`` 就能直接把它喂给 ``read``/``edit``，而绝对路径既长
又在换机器后失效。

结果条数默认上限 1000：一次列出十万个文件对模型没有价值，反而挤掉它真正需要的上下文。
到上限时给出 ``Use limit=2000`` 的继续方式。
"""

from __future__ import annotations

from pi_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from pi_ai.cancel import CancelToken
from pi_ai.types import JsonValue, TextContent
from pi_coding_agent.tools.args import optional_integer_arg, optional_string_arg, string_arg
from pi_coding_agent.tools.ignore import iter_files, matches_glob
from pi_coding_agent.tools.operations import (
    FileOperations,
    LocalFileOperations,
    ensure_not_cancelled,
)
from pi_coding_agent.tools.path_utils import resolve_to_cwd, to_posix
from pi_coding_agent.tools.truncate import DEFAULT_MAX_BYTES, format_size, truncate_head

#: 默认结果条数上限。与上游一致。
DEFAULT_LIMIT = 1000

FIND_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "pattern": {
            "type": "string",
            "description": (
                "Glob pattern to match files, e.g. '*.ts', '**/*.json', or 'src/**/*.spec.ts'"
            ),
        },
        "path": {
            "type": "string",
            "description": "Directory to search in (default: current directory)",
        },
        "limit": {
            "type": "integer",
            "description": f"Maximum number of results (default: {DEFAULT_LIMIT})",
        },
    },
    "required": ["pattern"],
    "additionalProperties": False,
}


def create_find_tool(
    cwd: str,
    *,
    operations: FileOperations | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> AgentTool:
    """构造 ``find`` 工具。``cwd`` 是相对路径的基准目录。"""
    ops: FileOperations = operations if operations is not None else LocalFileOperations()

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: ToolUpdateSink,
    ) -> AgentToolResult:
        pattern = string_arg(args, "pattern")
        search_dir = optional_string_arg(args, "path")
        limit = max(1, optional_integer_arg(args, "limit") or DEFAULT_LIMIT)

        search_path = resolve_to_cwd(search_dir or ".", cwd)
        if not await ops.exists(search_path):
            raise ValueError(f"Path not found: {search_path}")

        results: list[str] = []
        limit_reached = False
        async for _absolute, relative in iter_files(ops, search_path):
            ensure_not_cancelled(signal)
            if not matches_glob(relative, pattern):
                continue
            results.append(to_posix(relative))
            if len(results) >= limit:
                limit_reached = True
                break

        if not results:
            return AgentToolResult(content=[TextContent(text="No files found matching pattern")])

        raw_output = "\n".join(results)
        truncation = truncate_head(raw_output, max_lines=len(results), max_bytes=max_bytes)
        details: dict[str, JsonValue] = {}
        notices: list[str] = []
        if limit_reached:
            notices.append(
                f"{limit} results limit reached. Use limit={limit * 2} for more, or refine pattern"
            )
            details["result_limit_reached"] = limit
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
        name="find",
        label="find",
        description=(
            "Search for files by glob pattern. Returns matching file paths relative to the "
            f"search directory. Respects .gitignore. Output is truncated to {DEFAULT_LIMIT} "
            f"results or {max_bytes // 1024}KB (whichever is hit first)."
        ),
        parameters=FIND_PARAMETERS,
        execute=execute,
    )


PROMPT_SNIPPET = "Find files by glob pattern (respects .gitignore)"

PROMPT_GUIDELINES: tuple[str, ...] = ()


__all__ = [
    "DEFAULT_LIMIT",
    "FIND_PARAMETERS",
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "create_find_tool",
]
