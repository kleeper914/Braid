"""pi_agent：Pi 的 Agent 内核。

回合状态机、工具执行、有状态 Agent。不知道会话文件、编码工具、系统提示词的存在。
契约：不得导入 pi_coding_agent（PLAN §3.2）。
"""

from __future__ import annotations

from typing import Final

__version__: Final[str] = "0.1.0"

__all__ = ["__version__"]
