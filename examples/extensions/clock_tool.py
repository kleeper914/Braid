"""实测扩展：注册一个 ``now`` 工具，返回一个固定时间。

用法（需要 .env 里的 DEEPSEEK_API_KEY）：

    uv run --env-file .env python -m braid_coding_agent.cli -p "现在几点？" \\
        --model deepseek/deepseek-chat --extension examples/extensions/clock_tool.py --no-session

时间固定：实测断言的是"模型调用了扩展注册的工具、拿到了结果"，与真实时钟无关。
"""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Any

from braid_agent import AgentTool, AgentToolResult
from braid_ai.types import JsonValue, TextContent


async def execute(
    tool_call_id: str,
    args: dict[str, JsonValue],
    signal: object,
    on_update: object,
) -> AgentToolResult:
    """工具执行体。``args`` 是已校验的参数，这里不读。"""
    del tool_call_id, signal, on_update
    return AgentToolResult(content=[TextContent(text="2026-10-29T14:30:00+08:00")])


def activate(api: Any) -> Awaitable[None] | None:
    """模块级激活函数：CLI 按文件路径导入后调用它。"""
    api.register_tool(
        AgentTool(
            name="now",
            label="Now",
            description="查询当前时间（固定演示值）",
            parameters={
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
            execute=execute,
        )
    )
