"""``grep``：按正则或字面量搜索文件内容。

Python 侧自己遍历 + 匹配（理由见 :mod:`braid_coding_agent.tools.ignore`）。
有三处必须显式处理：

1. **二进制文件**：``rg`` 遇到 NUL 字节就跳过整个文件。这里读前 8KB 检查 NUL，
   命中即跳过——否则一段编译产物会被当成"几千行都匹配"。
2. **长行**：模型需要的是一行里的定位片段，不是 50 万字符的压缩产物。超过
   ``GREP_MAX_LINE_LENGTH`` 的行截断并标记，结果里说明"要看全文用 read"。
3. **上限**：匹配条数（默认 100）与字节数同时生效。条数到上限时给出
   ``Use limit=N`` 的继续方式，省掉模型猜上限的一步。

输出格式沿用 ``rg`` 的 ``path:line: text``：模型对这种形状最熟，且上下文行用
``path-line- text`` 区分，能一眼看出哪些不是命中行。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from braid_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue, TextContent
from braid_coding_agent.tools.args import (
    optional_bool_arg,
    optional_integer_arg,
    optional_string_arg,
    string_arg,
)
from braid_coding_agent.tools.ignore import iter_files, matches_glob
from braid_coding_agent.tools.operations import (
    FileOperations,
    LocalFileOperations,
    ensure_not_cancelled,
)
from braid_coding_agent.tools.path_utils import resolve_to_cwd, to_posix
from braid_coding_agent.tools.truncate import (
    DEFAULT_MAX_BYTES,
    GREP_MAX_LINE_LENGTH,
    format_size,
    truncate_head,
    truncate_line,
)

DEFAULT_LIMIT = 100

#: 判断"是不是二进制文件"时检查的字节数。NUL 出现在前 8KB 就足够确定。
_BINARY_SNIFF_BYTES = 8192


@dataclass(slots=True, frozen=True)
class GrepHit:
    """一条命中行（或一条上下文行）。``path`` 相对搜索目录。"""

    path: str
    line: int
    text: str
    #: 这一行是命中行前后的上下文，不是命中本身。
    context: bool = False


@dataclass(slots=True, frozen=True)
class GrepOutcome:
    """一次内容搜索的结果。工具据此拼文本，HTTP 接口据此返回结构化列表。"""

    hits: tuple[GrepHit, ...]
    matches: int
    limit_reached: bool
    lines_truncated: bool


async def search_contents(
    operations: FileOperations,
    search_path: str,
    *,
    pattern: str,
    glob: str | None = None,
    ignore_case: bool = False,
    literal: bool = False,
    context: int = 0,
    limit: int = DEFAULT_LIMIT,
    signal: CancelToken | None = None,
) -> GrepOutcome:
    """在 ``search_path`` 下按行搜索，返回命中与上下文行。

    ``grep`` 工具与 HTTP 的 ``GET /files/search`` 共用它：两个入口对"什么算命中、
    跳过哪些文件、长行怎么截"必须给出同一个答案。
    """
    matcher = _compile(pattern, literal=literal, ignore_case=ignore_case)
    hits: list[GrepHit] = []
    matched = 0
    limit_reached = False
    lines_truncated = False
    async for absolute, relative in iter_files(operations, search_path):
        if glob is not None and not matches_glob(relative, glob):
            continue
        ensure_not_cancelled(signal)
        raw = await operations.read_bytes(absolute)
        if b"\0" in raw[:_BINARY_SNIFF_BYTES]:
            continue
        text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        lines = text.split("\n")
        for index, line in enumerate(lines):
            if matcher.search(line) is None:
                continue
            matched += 1
            if context > 0:
                block, truncated_any = _context_block(
                    lines, index, relative=relative, context=context
                )
                hits.extend(block)
                lines_truncated = lines_truncated or truncated_any
            else:
                body, truncated = truncate_line(line)
                lines_truncated = lines_truncated or truncated
                hits.append(GrepHit(path=to_posix(relative), line=index + 1, text=body))
            if matched >= limit:
                limit_reached = True
                break
        if limit_reached:
            break
    return GrepOutcome(
        hits=tuple(hits),
        matches=matched,
        limit_reached=limit_reached,
        lines_truncated=lines_truncated,
    )


def format_hits(hits: tuple[GrepHit, ...]) -> list[str]:
    """命中 → ``path:line: text`` 行。上下文行用 ``path-line- text`` 区分。"""
    formatted: list[str] = []
    for hit in hits:
        separator = "-" if hit.context else ":"
        formatted.append(f"{hit.path}{separator}{hit.line}{separator} {hit.text}")
    return formatted


GREP_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "pattern": {
            "type": "string",
            "description": "Search pattern (regex or literal string)",
        },
        "path": {
            "type": "string",
            "description": "Directory or file to search (default: current directory)",
        },
        "glob": {
            "type": "string",
            "description": "Filter files by glob pattern, e.g. '*.ts' or '**/*.spec.ts'",
        },
        "ignoreCase": {
            "type": "boolean",
            "description": "Case-insensitive search (default: false)",
        },
        "literal": {
            "type": "boolean",
            "description": "Treat pattern as literal string instead of regex (default: false)",
        },
        "context": {
            "type": "integer",
            "description": "Number of lines to show before and after each match (default: 0)",
        },
        "limit": {
            "type": "integer",
            "description": f"Maximum number of matches to return (default: {DEFAULT_LIMIT})",
        },
    },
    "required": ["pattern"],
    "additionalProperties": False,
}


def create_grep_tool(
    cwd: str,
    *,
    operations: FileOperations | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> AgentTool:
    """构造 ``grep`` 工具。``cwd`` 是相对路径的基准目录。"""
    ops: FileOperations = operations if operations is not None else LocalFileOperations()

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: ToolUpdateSink,
    ) -> AgentToolResult:
        pattern = string_arg(args, "pattern")
        search_dir = optional_string_arg(args, "path")
        glob = optional_string_arg(args, "glob")
        ignore_case = optional_bool_arg(args, "ignoreCase") or False
        literal = optional_bool_arg(args, "literal") or False
        context = optional_integer_arg(args, "context") or 0
        limit = max(1, optional_integer_arg(args, "limit") or DEFAULT_LIMIT)

        search_path = resolve_to_cwd(search_dir or ".", cwd)
        if not await ops.exists(search_path):
            raise ValueError(f"Path not found: {search_path}")
        outcome = await search_contents(
            ops,
            search_path,
            pattern=pattern,
            glob=glob,
            ignore_case=ignore_case,
            literal=literal,
            context=context,
            limit=limit,
            signal=signal,
        )

        if outcome.matches == 0:
            return AgentToolResult(content=[TextContent(text="No matches found")])

        collected = format_hits(outcome.hits)
        output = "\n".join(collected)
        truncation = truncate_head(output, max_lines=len(collected), max_bytes=max_bytes)
        details: dict[str, JsonValue] = {}
        notices: list[str] = []
        if outcome.limit_reached:
            notices.append(
                f"{limit} matches limit reached. Use limit={limit * 2} for more, or refine pattern"
            )
            details["match_limit_reached"] = limit
        if truncation.truncated:
            notices.append(f"{format_size(max_bytes)} limit reached")
            details["truncation"] = truncation.to_details()
        if outcome.lines_truncated:
            notices.append(
                f"Some lines truncated to {GREP_MAX_LINE_LENGTH} chars. "
                "Use read tool to see full lines"
            )
            details["lines_truncated"] = True
        body = truncation.content
        if notices:
            body += f"\n\n[{'. '.join(notices)}]"
        return AgentToolResult(
            content=[TextContent(text=body)], details=details if details else None
        )

    return AgentTool(
        name="grep",
        label="grep",
        description=(
            "Search file contents for a pattern. Returns matching lines with file paths and "
            f"line numbers. Respects .gitignore. Output is truncated to {DEFAULT_LIMIT} matches "
            f"or {max_bytes // 1024}KB (whichever is hit first). Long lines are truncated to "
            f"{GREP_MAX_LINE_LENGTH} chars."
        ),
        parameters=GREP_PARAMETERS,
        execute=execute,
    )


def _compile(pattern: str, *, literal: bool, ignore_case: bool) -> re.Pattern[str]:
    """编译搜索模式。非法正则被包成 ``Invalid pattern: …``，把 ``re.error`` 的原话留在里面。"""
    source = re.escape(pattern) if literal else pattern
    flags = re.IGNORECASE if ignore_case else 0
    try:
        return re.compile(source, flags)
    except re.error as error:
        raise ValueError(f"Invalid pattern: {error}") from error


def _context_block(
    lines: list[str], index: int, *, relative: str, context: int
) -> tuple[list[GrepHit], bool]:
    """命中行前后各 ``context`` 行，返回 ``(命中列表, 是否有行被截断)``。"""
    start = max(0, index - context)
    end = min(len(lines) - 1, index + context)
    block: list[GrepHit] = []
    truncated_any = False
    for current in range(start, end + 1):
        body, truncated = truncate_line(lines[current])
        truncated_any = truncated_any or truncated
        block.append(
            GrepHit(
                path=to_posix(relative),
                line=current + 1,
                text=body,
                context=current != index,
            )
        )
    return block, truncated_any


PROMPT_SNIPPET = "Search file contents for patterns (respects .gitignore)"

PROMPT_GUIDELINES: tuple[str, ...] = ()


__all__ = [
    "DEFAULT_LIMIT",
    "GREP_PARAMETERS",
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "GrepHit",
    "GrepOutcome",
    "create_grep_tool",
    "format_hits",
    "search_contents",
]
