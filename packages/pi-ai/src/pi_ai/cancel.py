"""协作式取消。

上游用 `AbortSignal`：一旦 abort，signal 上的 `aborted` 永远为真，监听器被同步调用。
Python 的 `asyncio` 只有两种取消手段——`Task.cancel()`（抛 `CancelledError`，穿透所有
`await`，包括不该被打断的清理路径）和"自己传一个标志位"。Harness 需要后者：

1. **取消是数据，不是异常**。Provider 流在取消时要发一条 `stopReason="aborted"` 的
   消息，Agent 循环要把它写进转录。如果取消表现为异常穿透，中间每一层都得 try/except，
   漏一层就丢掉这条消息（PLAN §1.3 不变量 2）。
2. **取消点由被取消方决定**。网络读取、工具执行、退避等待的"安全中断位置"各不相同；
   标志位让对方在检查点主动退出，而不是在任意 `await` 上被撕开。
3. **可区分原因**。用户按 Ctrl+C 和上游超时都要终止，但上层处理不同（前者不重试，
   后者可能重试，见 S14）。`reason` 只做诊断，不参与控制流。

因此这里只提供最小能力：一个只读的 `cancelled` 标志、一个 `reason`、一个幂等的
`cancel()`。没有回调、没有 `await`——需要等待的地方自己轮询，或者由持有者提供事件。
"""

from __future__ import annotations


class CancelToken:
    """一次性取消标志。

    只能从"未取消"变为"已取消"，反过来不行：取消表达的是一次请求的终止，复位等于
    让已经发出的 `aborted` 消息变得可疑。需要新请求就新建一个 token。

    ``reason`` 采用**首次取消生效**：后到的取消请求不覆盖先到的原因，否则诊断信息
    会取决于哪个取消者先跑到（并发下的典型噪音）。
    """

    __slots__ = ("_cancelled", "_reason")

    def __init__(self, *, cancelled: bool = False, reason: str | None = None) -> None:
        self._cancelled = cancelled
        self._reason = reason if cancelled else None

    @property
    def cancelled(self) -> bool:
        """是否已取消。取消点应当只读这个属性，不要依赖异常。"""
        return self._cancelled

    @property
    def reason(self) -> str | None:
        """首次取消时给出的原因，未取消时为 ``None``。"""
        return self._reason

    def cancel(self, reason: str | None = None) -> None:
        """请求取消。幂等：已取消时什么都不做，也不会覆盖先到的 ``reason``。"""
        if self._cancelled:
            return
        self._cancelled = True
        self._reason = reason

    def __repr__(self) -> str:
        return f"CancelToken(cancelled={self._cancelled}, reason={self._reason!r})"


__all__ = ["CancelToken"]
