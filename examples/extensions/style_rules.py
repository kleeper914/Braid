"""实测扩展：往系统提示词里加一节 ``<team_rules>``。

用法（需要 .env 里的 DEEPSEEK_API_KEY）：

    uv run --env-file .env python -m braid_coding_agent.cli -p "用一句话介绍会话树" \\
        --model deepseek/deepseek-chat --extension examples/extensions/style_rules.py --no-session

规则要求回答以固定一行结尾：断言的是"扩展改过的提示词真的进了这次请求并被遵守"。
"""

from __future__ import annotations

from typing import Any

from braid_coding_agent.extensions import BeforeAgentStartPatch

TEAM_RULES = "<team_rules>\n回答的最后一行必须是固定的四个字：回答完毕。\n</team_rules>"


def activate(api: Any) -> None:
    """模块级激活函数。"""

    def handler(event: object) -> BeforeAgentStartPatch:
        return BeforeAgentStartPatch(sections={"team_rules": TEAM_RULES})

    api.on("before_agent_start", handler)
