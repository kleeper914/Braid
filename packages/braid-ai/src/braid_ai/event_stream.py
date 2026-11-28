"""异步事件流：生产者同步推送，消费者异步迭代。

实现上有几处必须显式处理：

**① 生产者不能等待消费者。**
``push()`` 是普通函数（不是 ``async def``），只往缓冲区里放事件、给已经挂起的
``__anext__`` 置一个结果。如果这里 ``await`` 消费者，一个不读取的 UI 会把整个
Provider 流拖住。

**② 等待者必须被显式放行。**
用 ``asyncio.Queue`` + 单个哨兵的做法，只能唤醒一个消费者，其余永久挂起。
这里维护等待者队列，``end()`` 与终态事件的 ``push()`` 都逐个置哨兵。

**③ 结果只能被解析一次。**
``done`` 事件与 ``end(result)`` 都可能解析最终结果，二者顺序不定，所以要幂等。

**④ 结束但没有结果时不能永久挂起。**
永远 pending 的终值在没有"任务泄漏检测"的 Python 测试里是一次静默死锁，这里改为
抛 :class:`StreamEndedWithoutResult`。

**⑤ 终值通道与事件通道同时定稿。**
Python 侧用 ``asyncio.Event`` 承担终值通道，因此**解析终值时必须一并置真**——
``_settled`` 的语义是"终值已定稿（有结果或确定没有结果）"，不是"迭代已关闭"。

**⑥ 消费者提前退出要通知生产者。**
``async for`` 里 ``break`` 不会关闭迭代器，生产者会继续把整个响应跑完，事件堆在
缓冲区里没人取。:meth:`EventStream.aclose` 是这条路径的出口：关闭流并调用生产者
登记的回调（通常是"取消后台任务"），HTTP 连接随之释放。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Final, cast

from braid_ai.types import (
    AssistantMessage,
    AssistantMessageEvent,
    DoneEvent,
    ErrorEvent,
)
from braid_ai.utils.clock import Clock, SystemClock

#: 关闭哨兵。用对象身份比较，避免与真实事件（尤其 ``None``/``0``）混淆。
_END: Final[object] = object()


class StreamEndedWithoutResult(RuntimeError):
    """流已关闭，但没有产生最终结果。

    典型来源：生产者任务被外部取消、调用方只调了 ``end()`` 忘了给结果，或消费者
    调了 :meth:`EventStream.aclose`。这种情况下选择大声失败，而不是让 ``result()``
    永久挂起。
    """


async def cancel_and_wait(task: asyncio.Task[object]) -> None:
    """取消一个后台任务并等它真的结束。

    只 ``cancel()`` 不等的话，``aclose()`` 返回时连接可能还没关；用 ``asyncio.wait``
    而不是 ``await task``，是因为后者会把 ``CancelledError`` 抛给**当前**协程，
    在"正被取消"的路径上会掩盖外层的取消。
    """
    task.cancel()
    await asyncio.wait({task})


class EventStream[T, R]:
    """单生产者、多消费者的异步事件流。

    用法::

        stream = EventStream[AgentEvent, list[Message]](
            is_complete=lambda e: e.type == "agent_end",
            extract_result=lambda e: e.messages,
        )
        stream.push(event)        # 同步，不阻塞；终态事件顺带定稿终值
        stream.end()              # 可选兜底：没有终态事件时关闭迭代器
        result = await stream.result()

    多个消费者会**分摊**事件（等待者队列里的下一个拿到下一个事件），不是广播。
    需要广播时应当由调用方各自订阅同一个生产者，而不是共享一个流。

    消费者在 ``async for`` 里提前 ``break`` 时必须调 ``await stream.aclose()``：
    ``break`` 不会关闭迭代器，生产者否则会继续把整个响应跑完。
    """

    def __init__(
        self,
        is_complete: Callable[[T], bool],
        extract_result: Callable[[T], R],
    ) -> None:
        self._is_complete = is_complete
        self._extract_result = extract_result
        self._events: deque[T] = deque()
        self._waiters: deque[asyncio.Future[T | object]] = deque()
        self._done = False
        self._closed = False
        self._close_hook: Callable[[], Awaitable[None]] | None = None
        self._result: R | None = None
        self._has_result = False
        # 终值定稿的广播器：有结果或确定没有结果时置真，唤醒全部 result() 等待者。
        # asyncio.Event 在 3.12 里不在构造时绑定事件循环，因此在同步代码里创建是安全的。
        self._settled = asyncio.Event()

    # ------------------------------------------------------------------ 生产侧

    @property
    def closed(self) -> bool:
        """是否已经关闭（``push`` 到终止事件、``end()`` 或 ``aclose()``）。"""
        return self._done

    def push(self, event: T) -> None:
        """投递一个事件。**非阻塞**，且关闭后调用是安全的空操作。

        ``done`` 之后静默丢弃事件：迟到的事件属于"已经结束的响应"，
        报错只会让调用方在每个 finally 里加 try/except。

        终态事件同时承担"定稿"职责：解析终值（唤醒 ``result()``），并让其余已挂起
        的消费者收到哨兵。后者不能省——``_done`` 一旦置真，``push`` 就成了空操作，
        还在等待的消费者永远等不到事件，只能靠哨兵退出。
        """
        if self._done:
            return
        if self._is_complete(event):
            self._done = True
            self._resolve_result(self._extract_result(event))
        self._deliver(event)
        if self._done:
            self._wake_waiters()

    def end(self, result: R | None = None) -> None:
        """关闭流。``result`` 非空时同时解析最终结果（与 ``done`` 事件幂等）。"""
        self._done = True
        if result is not None:
            self._resolve_result(result)
        # 没有结果也要置真：否则挂起的 result() 会一直等到进程结束。
        self._settled.set()
        self._wake_waiters()

    def set_close_hook(self, hook: Callable[[], Awaitable[None]] | None) -> None:
        """登记"关闭流时通知生产者"的回调。

        回调由 :meth:`aclose` 调用，只在生产**还没到终态**时触发：终态已到说明生产者
        正在收尾（关连接、写日志），这时再取消它会把收尾打断。
        """
        self._close_hook = hook

    def close_with(self, task: asyncio.Task[object]) -> None:
        """把"关闭这个流"与"停止那个生产者任务"绑在一起。

        生产者建流的顺序是"先有流，再有跑请求的任务"，所以两者只能事后绑定。
        """
        self.set_close_hook(lambda: cancel_and_wait(task))

    # ------------------------------------------------------------------ 消费侧

    def __aiter__(self) -> AsyncIterator[T]:
        return self

    async def __anext__(self) -> T:
        # 先排空缓冲区再等：保证"已经产生的事件"不会因为
        # 消费者晚到而丢失。
        if self._events:
            return self._events.popleft()
        if self._done:
            raise StopAsyncIteration

        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[T | object] = loop.create_future()
        self._waiters.append(waiter)
        try:
            event = await waiter
        except asyncio.CancelledError:
            # 消费者被取消后，队列里可能留着一个已取消的 future；push 会跳过它，
            # 但留着会让队列无限增长，所以主动摘掉。
            self._discard_waiter(waiter)
            raise
        if event is _END:
            raise StopAsyncIteration
        return cast("T", event)

    async def result(self) -> R:
        """等待并返回最终结果。

        终值通道定稿前挂起；定稿后立刻返回。定稿但没有结果时抛
        :class:`StreamEndedWithoutResult`，而不是永久挂起。

        "定稿"包含两个来源：终态事件被 ``push``（语义终止），或 ``end()`` 被调用
        （兜底关闭）。生产者的常见写法是两者都做，但只做前者同样是合法用法。
        """
        await self._settled.wait()
        if not self._has_result:
            raise StreamEndedWithoutResult("流已关闭但没有最终结果")
        return cast("R", self._result)

    async def aclose(self) -> None:
        """关闭流并通知生产者停止。消费者提前退出时必须调用。

        做四件事，顺序有讲究：

        1. 标记关闭，之后 ``push`` 变成空操作——晚到的事件不该再占用缓冲区；
        2. 丢弃缓冲区里没人要的事件（消费者已经走了）；
        3. 给挂起的等待者放哨兵、给 ``result()`` 定稿（无结果），否则它们会等到进程结束；
        4. 生产还没到终态时调用生产者登记的回调（取消后台任务、释放连接）。

        已到终态的流只做前两步：生产者正在收尾，这时取消它会把关连接打断。
        幂等，重复调用不重复触发回调。
        """
        if self._closed:
            return
        self._closed = True
        interrupted = not self._done
        self._done = True
        self._events.clear()
        self._settled.set()
        self._wake_waiters()
        if interrupted and self._close_hook is not None:
            await self._close_hook()

    # -------------------------------------------------------------------- 内部

    def _deliver(self, event: T) -> None:
        while self._waiters:
            waiter = self._waiters.popleft()
            if waiter.done():  # 已被取消的等待者：跳过，事件顺延给下一位
                continue
            waiter.set_result(event)
            return
        self._events.append(event)

    def _resolve_result(self, result: R) -> None:
        if self._has_result:
            return
        self._has_result = True
        self._result = result
        # 与 end() 同一个动作：终值一确定，挂起的 result() 立刻可以返回，
        # 不必等生产者再补一次 end()。
        self._settled.set()

    def _wake_waiters(self) -> None:
        """给全部挂起的消费者放哨兵。调用前提：``_done`` 已经为真。"""
        while self._waiters:
            waiter = self._waiters.popleft()
            if not waiter.done():
                waiter.set_result(_END)

    def _discard_waiter(self, waiter: asyncio.Future[T | object]) -> None:
        with contextlib.suppress(ValueError):
            self._waiters.remove(waiter)


class AssistantMessageEventStream(EventStream[AssistantMessageEvent, AssistantMessage]):
    """一次助手响应的事件流，附带计时。

    计时规则（容易写错的地方）：

    - 只在**最终消息**上写 ``duration_ms``（``done``/``error``，或 ``end(message)``）；
    - 消息自带 ``duration_ms`` 时不覆盖——转发别处已经测过的响应，不该重新计时；
    - 消息时间戳早于流创建时间时不写——那条消息不是这个流"看着开始"的，比如稍后
      回取的延迟结果；
    - 流已关闭后推送的消息不计时。
    """

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._started_at = self._clock.now_ms()
        self._started_at_monotonic = self._clock.monotonic_ms()
        super().__init__(_is_terminal, _extract_final_message)

    def push(self, event: AssistantMessageEvent) -> None:
        if isinstance(event, DoneEvent):
            self._time(event.message)
        elif isinstance(event, ErrorEvent):
            self._time(event.error)
        super().push(event)

    def end(self, result: AssistantMessage | None = None) -> None:
        if result is not None:
            self._time(result)
        super().end(result)

    def _time(self, message: AssistantMessage) -> None:
        if self._done or message.duration_ms is not None:
            return
        if message.timestamp < self._started_at:
            return
        message.duration_ms = max(0, self._clock.monotonic_ms() - self._started_at_monotonic)


def _is_terminal(event: AssistantMessageEvent) -> bool:
    return event.type in ("done", "error")


def _extract_final_message(event: AssistantMessageEvent) -> AssistantMessage:
    if isinstance(event, DoneEvent):
        return event.message
    if isinstance(event, ErrorEvent):
        return event.error
    raise TypeError(f"不是终止事件: {event.type}")


__all__ = [
    "AssistantMessageEventStream",
    "EventStream",
    "StreamEndedWithoutResult",
    "cancel_and_wait",
]
