"""两套时钟：墙上时间与单调时间。

为什么必须是两个而不是一个：

- **消息时间戳**要能和磁盘上的会话、外部日志对上，只能是墙上时间（``time.time``）。
  墙上时间会被 NTP 校正、被用户改表、在容器里从宿主机同步——它可能倒退。
- **耗时**只能是单调时间（``time.monotonic``）。用墙上时间算时长，系统时钟往回跳
  就会得到负值，于是 ``duration_ms`` 变成负数，再被写进会话文件。

上游同样区分：``Date.now()`` 填 ``timestamp``，``performance.now()`` 算 ``durationMs``
（``packages/ai/src/utils/event-stream.ts:98``）。

单位统一为**整数毫秒**，与消息协议一致（S01 契约：时间戳是毫秒整数，不是浮点）。
上游 `performance.now()` 返回浮点、靠 `Math.round` 收敛；这里干脆让时钟只产出整数，
下游不需要再舍入，也就没有"两种舍入规则"的隐患。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    """时间来源。Provider、事件流、工具执行都从这里取时间。"""

    def now_ms(self) -> int:
        """当前墙上时间，Unix 毫秒整数。"""
        ...

    def monotonic_ms(self) -> int:
        """单调时钟的毫秒读数。只用于计算时长，不写入任何持久化字段。"""
        ...


class SystemClock:
    """真实时钟。默认实现，除测试外的所有代码都用它。"""

    __slots__ = ()

    def now_ms(self) -> int:
        return time.time_ns() // 1_000_000

    def monotonic_ms(self) -> int:
        return int(time.monotonic() * 1000)

    def __repr__(self) -> str:
        return "SystemClock()"


@dataclass(slots=True)
class FakeClock:
    """可手动推进的时钟，用于 golden 与计时断言。

    两个读数**默认同步推进**，因为绝大多数场景只想说"过了 20 毫秒"。需要模拟
    "墙上时间倒退"这类异常时，直接改 ``now`` 字段即可，``monotonic`` 不受影响——
    这正是两套时钟必须分开的理由，测试里能一眼看出来。
    """

    now: int = 0
    monotonic: int = 0

    def now_ms(self) -> int:
        return self.now

    def monotonic_ms(self) -> int:
        return self.monotonic

    def advance(self, ms: int) -> None:
        """把两个读数同时前进 ``ms`` 毫秒。"""
        self.now += ms
        self.monotonic += ms


__all__ = ["Clock", "FakeClock", "SystemClock"]
