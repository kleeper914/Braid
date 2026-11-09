"""实测扩展：把 ``now`` 工具的调用全部拦下（``before_tool_call`` fail closed 的演示）。

用法（需要 .env 里的 DEEPSEEK_API_KEY，与 clock_tool.py 一起加载）：

    uv run --env-file .env python -m braid_coding_agent.cli -p "现在几点？" \\
        --model deepseek/deepseek-chat --extension examples/extensions/clock_tool.py \\
        --extension examples/extensions/block_now.py --no-session

模型会调用 ``now``、收到"被拦下"的失败结果，然后向用户解释。
"""

from __future__ import annotations

from typing import Any

from braid_agent.types import BeforeToolCallResult


def activate(api: Any) -> None:
    """模块级激活函数。"""

    def handler(event: object) -> BeforeToolCallResult | None:
        tool_name = getattr(event, "tool_name", "")
        if tool_name == "now":
            return BeforeToolCallResult(block=True, reason="现在禁止查询时间（演示拦截）")
        return None

    api.on("before_tool_call", handler)
