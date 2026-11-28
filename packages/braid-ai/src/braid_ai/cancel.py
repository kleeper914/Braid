"""协作式取消：一个只读标志、一个可等待的事件、一个"等数据时也响应取消"的迭代器。

Python 的 `asyncio` 只有两种取消手段——`Task.cancel()`（抛 `CancelledError`，穿透所有
`await`，包括不该被打断的清理路径）和"自己传一个标志位"。Harness 需要后者：

1. **取消是数据，不是异常**。Provider 流在取消时要发一条 `stopReason="aborted"` 的
   消息，Agent 循环要把它写进转录。如果取消表现为异常穿透，中间每一层都得 try/except，
   漏一层就丢掉这条消息。
2. **取消点由被取消方决定**。网络读取、工具执行、退避等待的"安全中断位置"各不相同；
   标志位让对方在检查点主动退出，而不是在任意 `await` 上被撕开。
3. **可区分原因**。用户按 Ctrl+C 和超时都要终止，但上层处理不同（前者不重试，
   后者可能重试）。`reason` 只做诊断，不参与控制流。

只读标志有两种读法，对应两类等待：

- **检查点**：``while`` 循环每跑一圈看一次 ``cancelled``。工具执行、退避等待用这种。
- **阻塞等待**：等待本身没有循环（一次网络读取可能几分钟不返回），检查点只能在读取
  返回后才轮到。这类等待必须用 :meth:`CancelToken.wait` 或
  :func:`iter_until_cancelled` 与数据竞争，先到先处理——否则"取消"要等下一次读取
  返回才生效，端点卡住时用户按 Ctrl+C 之后还得等读超时。

:class:`RequestAborted` 是"等待期间观察到取消"的唯一出口。它继承 ``Exception`` 而不是
``CancelledError``：取消在这里是一次**可预期的终止**，Provider 要把它翻译成 ``aborted``
终态消息，而不是让异常穿透整条调用链。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, AsyncIterator


class RequestAborted(Exception):
    """观察到取消。Provider 捕获它并产出 ``stop_reason="aborted"`` 的消息。

    不从 ``asyncio.CancelledError`` 派生：那个类型是 ``BaseException``，语义是"任务被
    外部取消"，会跳过普通 ``except Exception``，连"发一条 aborted 消息"这种收尾都做不了。
    """


class CancelToken:
    """一次性取消标志。

    只能从"未取消"变为"已取消"，反过来不行：取消表达的是一次请求的终止，复位等于
    让已经发出的 `aborted` 消息变得可疑。需要新请求就新建一个 token。

    ``reason`` 采用**首次取消生效**：后到的取消请求不覆盖先到的原因，否则诊断信息
    会取决于哪个取消者先跑到（并发下的典型噪音）。
    """

    __slots__ = ("_cancelled", "_event", "_reason")

    def __init__(self, *, cancelled: bool = False, reason: str | None = None) -> None:
        self._cancelled = cancelled
        self._reason = reason if cancelled else None
        # 构造不绑定事件循环（3.10 之后的 asyncio.Event 不绑定），所以同步上下文里
        # 建 token 是安全的；真正等待时才需要循环。
        self._event = asyncio.Event()
        if cancelled:
            self._event.set()

    @property
    def cancelled(self) -> bool:
        """是否已取消。检查点应当只读这个属性，不要依赖异常。"""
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
        self._event.set()

    async def wait(self) -> None:
        """等到取消发生。

        已取消时立刻返回，不经过事件循环的一次完整调度。用于"与阻塞读取赛跑"：
        两个 awaitable 一起 ``asyncio.wait``，这个先完成就说明该终止了。
        """
        if self._cancelled:
            return
        await self._event.wait()

    def __repr__(self) -> str:
        return f"CancelToken(cancelled={self._cancelled}, reason={self._reason!r})"


async def iter_until_cancelled[T](
    source: AsyncIterator[T], signal: CancelToken | None
) -> AsyncGenerator[T, None]:
    """逐项转发 ``source``，取消先到就抛 :class:`RequestAborted`。

    直接写 ``async for item in source`` 的取消点只在"每一项返回之后"，一次读取卡住
    多久就要等多久。这里把**下一次读取**与**取消事件**放进同一个 ``asyncio.wait``：

    - 读取先完成 → 交付这一项，继续读下一项；
    - 取消先完成 → 抛 :class:`RequestAborted`，``finally`` 里取消那次读取（连接随之关闭）。

    读取任务跨轮次复用：每轮新建一个任务会让"读取进行中"这个状态丢失，取消时也无法
    取消到真正在阻塞的那次读。

    调用方在 ``break`` 或异常退出时应当 ``await`` 这个生成器的 ``aclose()``：读取任务
    留在后台不清理，它稍后的异常（连接已关）会变成一条没人取的
    "Task exception was never retrieved"。
    """
    if signal is None:
        async for item in source:
            yield item
        return

    iterator = source.__aiter__()
    reader: asyncio.Task[T] | None = None
    cancel_waiter: asyncio.Task[None] | None = None
    try:
        while True:
            if signal.cancelled:
                raise RequestAborted
            if reader is None:
                reader = asyncio.ensure_future(anext(iterator))
            if cancel_waiter is None:
                cancel_waiter = asyncio.ensure_future(signal.wait())
            await asyncio.wait({reader, cancel_waiter}, return_when=asyncio.FIRST_COMPLETED)
            if cancel_waiter.done():
                raise RequestAborted
            if not reader.done():  # pragma: no cover - FIRST_COMPLETED 至少完成一个
                continue
            finished, reader = reader, None
            try:
                item = finished.result()
            except StopAsyncIteration:
                return
            yield item
    finally:
        for pending in (reader, cancel_waiter):
            if pending is not None and not pending.done():
                pending.cancel()
                with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
                    await pending
        # 关闭自己时一并关闭数据源：上层只持有这一个生成器，它必须能把"停止"
        # 传到真正在做 IO 的那一层（SSE 字节流）。
        if isinstance(source, AsyncGenerator):
            with contextlib.suppress(StopAsyncIteration):
                await source.aclose()


__all__ = ["CancelToken", "RequestAborted", "iter_until_cancelled"]
