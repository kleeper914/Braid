"""格式化：按扩展名跑项目自己的格式化命令。

- :mod:`.settings` —— ``[format]`` 的形状与占位符替换（纯数据）；
- :mod:`.tool` —— 模型看到的 ``format`` 工具。

导入包本身不执行任何命令。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from braid_coding_agent.formatting.settings import (
        DEFAULT_FORMAT_TIMEOUT_SECONDS,
        PATH_PLACEHOLDER,
        FormatSettings,
        build_argv,
        build_shell_command,
    )
    from braid_coding_agent.formatting.tool import (
        FORMAT_PARAMETERS,
        PROMPT_GUIDELINES,
        PROMPT_SNIPPET,
        create_format_tool,
    )

_LAZY_EXPORTS: dict[str, str] = {
    "DEFAULT_FORMAT_TIMEOUT_SECONDS": "braid_coding_agent.formatting.settings",
    "PATH_PLACEHOLDER": "braid_coding_agent.formatting.settings",
    "FormatSettings": "braid_coding_agent.formatting.settings",
    "build_argv": "braid_coding_agent.formatting.settings",
    "build_shell_command": "braid_coding_agent.formatting.settings",
    "FORMAT_PARAMETERS": "braid_coding_agent.formatting.tool",
    "PROMPT_GUIDELINES": "braid_coding_agent.formatting.tool",
    "PROMPT_SNIPPET": "braid_coding_agent.formatting.tool",
    "create_format_tool": "braid_coding_agent.formatting.tool",
}


def __getattr__(name: str) -> object:
    """按需导入导出名。配置层只需要 ``[format]`` 的形状。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(module_name), name)
    globals()[name] = value
    return value


__all__ = [
    "DEFAULT_FORMAT_TIMEOUT_SECONDS",
    "FORMAT_PARAMETERS",
    "PATH_PLACEHOLDER",
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "FormatSettings",
    "build_argv",
    "build_shell_command",
    "create_format_tool",
]
