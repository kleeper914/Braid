"""pi_coding_agent：Pi 的产品组装层。

把模型边界（pi_ai）与 Agent 内核（pi_agent）组装成会话、编码工具与 CLI。
只允许依赖前两者，不允许被它们反向依赖（PLAN §3.2）。
"""

from __future__ import annotations

from typing import Final

__version__: Final[str] = "0.1.0"

__all__ = ["__version__"]
