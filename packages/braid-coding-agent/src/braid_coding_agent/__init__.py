"""braid_coding_agent：产品组装层。

把模型边界（braid_ai）与 Agent 内核（braid_agent）组装成会话、编码工具与 CLI。
只允许依赖前两者，不允许被它们反向依赖。
"""

from __future__ import annotations

from typing import Final

__version__: Final[str] = "0.1.1"

__all__ = ["__version__"]
