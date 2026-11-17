"""格式化：按扩展名跑项目自己的格式化命令。

- :mod:`.settings` —— ``[format]`` 的形状与占位符替换（纯数据）；
- :mod:`.tool` —— 模型看到的 ``format`` 工具。

导入包本身不执行任何命令。
"""

from __future__ import annotations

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
