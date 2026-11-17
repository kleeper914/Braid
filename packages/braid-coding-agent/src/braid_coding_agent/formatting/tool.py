"""``format`` 工具：按项目配置跑一次格式化，并如实报告文件有没有变。

工具只做三件事：找到这个扩展名对应的命令、执行、比较执行前后的内容。它不判断
"格式对不对"——那是格式化工具自己的事；也不在失败时回退到别的命令——项目配了哪条
就只跑哪条，换个工具重排一遍会让 diff 变成两种风格的混合。

结果里必须包含 ``changed``：模型经常在格式化之后继续 ``edit`` 同一个文件，它需要
知道自己手上那份内容是不是已经被重排过。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import time

from braid_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue, TextContent
from braid_coding_agent.formatting.settings import (
    FormatSettings,
    build_argv,
    build_shell_command,
)
from braid_coding_agent.tools.args import string_arg
from braid_coding_agent.tools.operations import (
    CommandTimedOut,
    LocalShellOperations,
    ShellOperations,
)
from braid_coding_agent.tools.path_utils import relative_posix, resolve_to_cwd
from braid_coding_agent.tools.prompt_notes import FORMAT_GUIDELINES, FORMAT_SNIPPET
from braid_coding_agent.tools.truncate import clip_tail

#: 展示的命令输出上限。格式化工具的报错通常只有几行。
OUTPUT_MAX_LINES = 20
OUTPUT_MAX_BYTES = 4 * 1024

FORMAT_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "path": {
            "type": "string",
            "description": "File to format (relative or absolute)",
        }
    },
    "required": ["path"],
    "additionalProperties": False,
}


def create_format_tool(
    settings: FormatSettings,
    *,
    cwd: str,
    shell: ShellOperations | None = None,
    env: dict[str, str] | None = None,
) -> AgentTool:
    """构造 ``format``。``shell`` 决定命令在哪里跑（本机或沙箱）。"""
    ops: ShellOperations = shell if shell is not None else LocalShellOperations()

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: ToolUpdateSink,
    ) -> AgentToolResult:
        del tool_call_id, on_update
        path = resolve_to_cwd(string_arg(args, "path"), cwd)
        if not os.path.isfile(path):
            return _failure(f"文件不存在或不是普通文件：{path}", {"path": path})
        template = settings.command_for(path)
        if template is None:
            configured = ", ".join(settings.extensions()) or "（无）"
            return _failure(
                f"没有为 {os.path.splitext(path)[1] or '无扩展名文件'} 配置格式化命令"
                f"（已配置：{configured}）。可以用 bash 跑项目自己的格式化命令，"
                "或在 [format.commands] 里加一条。",
                {"path": path, "error": "no_formatter"},
            )

        before = await asyncio.to_thread(_digest, path)
        command = build_shell_command(template, path)
        chunks: list[bytes] = []
        started = time.monotonic()
        try:
            exit_code = await ops.exec(
                command,
                cwd,
                on_data=chunks.append,
                timeout=settings.timeout_seconds,
                signal=signal,
                env=env,
            )
            timed_out = False
        except CommandTimedOut:
            exit_code = None
            timed_out = True
        duration = round(time.monotonic() - started, 1)
        after = await asyncio.to_thread(_digest, path)
        changed = before != after
        output = clip_tail(
            b"".join(chunks).decode("utf-8", errors="replace"),
            max_lines=OUTPUT_MAX_LINES,
            max_bytes=OUTPUT_MAX_BYTES,
        )
        relative = relative_posix(path, cwd)
        if timed_out:
            return _failure(
                f"format: {relative} — {build_argv(template, path)[0]} 在 "
                f"{settings.timeout_seconds:g} 秒后超时，文件内容未确认",
                {"path": path, "error": "timeout", "changed": changed},
            )
        status = "changed" if changed else "unchanged"
        head = f"format: {relative} — {command} → exit {exit_code} ({duration:g}s), {status}"
        text = head if not output else f"{head}\n{output}"
        structured: dict[str, JsonValue] = {
            "path": path,
            "command": command,
            "exit_code": exit_code,
            "changed": changed,
            "duration_seconds": duration,
        }
        if exit_code != 0:
            return AgentToolResult(
                content=[TextContent(text=text)],
                details={"path": path, "changed": changed, "exit_code": exit_code},
                structured_content=structured,
                is_error=True,
            )
        return AgentToolResult(
            content=[TextContent(text=text)],
            details={"path": path, "changed": changed, "exit_code": exit_code},
            structured_content=structured,
        )

    description = (
        "Format one file with the project's configured formatter "
        f"({settings.describe()}). Reports the command, its exit code and whether the file "
        "changed. Run it after editing a file when the project has a formatter configured."
    )
    return AgentTool(
        name="format",
        label="format",
        description=description,
        parameters=FORMAT_PARAMETERS,
        execute=execute,
    )


def _digest(path: str) -> str:
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def _failure(text: str, details: dict[str, JsonValue]) -> AgentToolResult:
    return AgentToolResult(
        content=[TextContent(text=text)],
        details=details,
        is_error=True,
    )


#: 系统提示词里这一行怎么介绍 ``format``。
PROMPT_SNIPPET = FORMAT_SNIPPET

#: 只有 ``format`` 可执行时才出现的规则条目。
PROMPT_GUIDELINES: tuple[str, ...] = FORMAT_GUIDELINES


__all__ = [
    "FORMAT_PARAMETERS",
    "OUTPUT_MAX_BYTES",
    "OUTPUT_MAX_LINES",
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "create_format_tool",
]
