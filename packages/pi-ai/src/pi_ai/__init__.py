"""pi_ai：Pi 的模型边界层。

只认识消息、事件流和 Provider，不知道 Agent、会话、工具的存在。
契约：不得导入 pi_agent / pi_coding_agent（PLAN §3.2）。
"""

from __future__ import annotations

from typing import Final

__version__: Final[str] = "0.1.0"

__all__ = ["__version__"]
