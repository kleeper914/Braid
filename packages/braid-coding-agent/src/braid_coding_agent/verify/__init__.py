"""验证闭环：把项目自己的检查命令变成模型必须经过的一道门。

- :mod:`.settings` —— ``[verify]`` 的形状（纯数据）；
- :mod:`.runner` —— 顺序执行、输出截断、连续失败预算；
- :mod:`.tool` —— 模型看到的 ``verify`` 工具与"三次之后停下"的硬边界。

导入包本身不执行任何命令。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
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

_LAZY_EXPORTS: dict[str, str] = {
    "StepOutcome": "braid_coding_agent.verify.runner",
    "VerifyBudget": "braid_coding_agent.verify.runner",
    "VerifyReport": "braid_coding_agent.verify.runner",
    "VerifyRunner": "braid_coding_agent.verify.runner",
    "format_report": "braid_coding_agent.verify.runner",
    "DEFAULT_MAX_CONSECUTIVE_FAILURES": "braid_coding_agent.verify.settings",
    "DEFAULT_VERIFY_TIMEOUT_SECONDS": "braid_coding_agent.verify.settings",
    "VerifyCommand": "braid_coding_agent.verify.settings",
    "VerifySettings": "braid_coding_agent.verify.settings",
    "PROMPT_GUIDELINES": "braid_coding_agent.verify.tool",
    "PROMPT_SNIPPET": "braid_coding_agent.verify.tool",
    "VERIFY_PARAMETERS": "braid_coding_agent.verify.tool",
    "create_verify_tool": "braid_coding_agent.verify.tool",
}


def __getattr__(name: str) -> object:
    """按需导入导出名。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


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
