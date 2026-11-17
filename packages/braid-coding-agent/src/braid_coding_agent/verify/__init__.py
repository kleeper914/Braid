"""验证闭环：把项目自己的检查命令变成模型必须经过的一道门。

- :mod:`.settings` —— ``[verify]`` 的形状（纯数据）；
- :mod:`.runner` —— 顺序执行、输出截断、连续失败预算；
- :mod:`.tool` —— 模型看到的 ``verify`` 工具与"三次之后停下"的硬边界。

导入包本身不执行任何命令。
"""

from __future__ import annotations

from braid_coding_agent.verify.runner import (
    StepOutcome,
    VerifyBudget,
    VerifyReport,
    VerifyRunner,
    format_report,
)
from braid_coding_agent.verify.settings import (
    DEFAULT_MAX_CONSECUTIVE_FAILURES,
    DEFAULT_VERIFY_TIMEOUT_SECONDS,
    VerifyCommand,
    VerifySettings,
)
from braid_coding_agent.verify.tool import (
    PROMPT_GUIDELINES,
    PROMPT_SNIPPET,
    VERIFY_PARAMETERS,
    create_verify_tool,
)

__all__ = [
    "DEFAULT_MAX_CONSECUTIVE_FAILURES",
    "DEFAULT_VERIFY_TIMEOUT_SECONDS",
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "VERIFY_PARAMETERS",
    "StepOutcome",
    "VerifyBudget",
    "VerifyCommand",
    "VerifyReport",
    "VerifyRunner",
    "VerifySettings",
    "create_verify_tool",
    "format_report",
]
