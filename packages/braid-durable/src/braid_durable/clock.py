"""时间来源。

只依赖标准库的 Protocol：Braid 的 ``Clock`` 与测试里的假时钟都按结构满足它，
Durable 不需要导入任何内部包。
"""

from __future__ import annotations

import time
from typing import Protocol

__all__ = ["Clock", "SystemClock"]


class Clock(Protocol):
    """毫秒时间来源。"""

    def now_ms(self) -> int: ...


class SystemClock:
    """真实时钟。"""

    __slots__ = ()

    def now_ms(self) -> int:
        return time.time_ns() // 1_000_000
