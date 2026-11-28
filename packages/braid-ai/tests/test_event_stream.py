"""契约测试：事件流本身。

五组断言，对应 :class:`braid_ai.event_stream.EventStream` 的五条硬要求：

1. **投递顺序**：缓冲 + 等待者两条路径合起来仍是一个 FIFO，且关闭后的事件被丢弃。
2. **关闭语义**：``end()`` 唤醒**全部**等待者；``result()`` 在关闭前挂起、关闭后返回。
3. **消费者提前退出**：``aclose()`` 关掉流、叫醒等待者、丢掉缓冲，并停掉生产者。
4. **计时**：``duration_ms`` 只写在最终消息上，且只在"这个流看着它开始"时写。
5. **协作式取消**：消费者被取消不能把流带坏，慢消费者不能丢事件。

时序相关的测试全部用 :class:`FakeClock`：拿真实时钟断言 ``>= 15`` 毫秒既慢又会在
CI 上随机失败，而这里要固定的是**规则**，不是毫秒数。
"""

from __future__ import annotations

import asyncio
from collections import deque

import pytest

from braid_ai import (
    AssistantMessage,
    AssistantMessageEventStream,
    DoneEvent,
    ErrorEvent,
    EventStream,
    FakeClock,
    StreamEndedWithoutResult,
    cancel_and_wait,
)


def number_stream() -> EventStream[int, int]:
    """以 3 为终止事件、结果即事件的整型流。"""
    return EventStream[int, int](lambda event: event == 3, lambda event: event)


def assistant_message(timestamp: int, duration_ms: int | None = None) -> AssistantMessage:
    return AssistantMessage(timestamp=timestamp, duration_ms=duration_ms)


# --------------------------------------------------------------- 1. 投递与关闭


async def test_drains_buffered_events_in_order_and_ignores_events_after_completion() -> None:
    """回归用例：终止事件之后推入的事件必须被丢弃。"""
    stream = number_stream()
    stream.push(1)
    stream.push(2)
    stream.push(3)
    stream.push(4)

    assert await stream.result() == 3
    assert [event async for event in stream] == [1, 2, 3]


async def test_keeps_order_when_events_arrive_after_draining_starts() -> None:
    """先缓冲后补推：缓冲区排空后新到的事件不能插队。"""
    stream = EventStream[int, int](lambda _event: False, lambda event: event)
    stream.push(1)
    stream.push(2)

    assert await anext(stream) == 1
    stream.push(3)
    assert await anext(stream) == 2
    assert await anext(stream) == 3

    stream.end(3)
    with pytest.raises(StopAsyncIteration):
        await anext(stream)


async def test_delivers_to_waiting_consumers_in_registration_order() -> None:
    """多个消费者分摊事件：先挂起的先拿到（不广播）。"""
    stream = EventStream[int, int](lambda _event: False, lambda event: event)
    first = asyncio.create_task(anext(stream))
    second = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)  # 让两个等待者都挂到队列上

    stream.push(1)
    stream.push(2)

    assert await first == 1
    assert await second == 2


async def test_end_wakes_all_waiting_consumers() -> None:
    """``end()`` 必须唤醒每一个等待者——只放一个哨兵会漏掉。

    用 ``wait_for`` 包一层：漏唤醒的失败模式是**挂起**，不设超时会把整个测试进程拖死，
    看起来像"跑得很慢"，而不是"这条契约破了"。
    """
    stream = EventStream[int, int](lambda _event: False, lambda event: event)
    tasks = [asyncio.create_task(anext(stream)) for _ in range(3)]
    await asyncio.sleep(0)

    stream.end()

    for task in tasks:
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(task, timeout=1)


async def test_end_drains_buffer_and_resolves_explicit_result() -> None:
    stream = EventStream[int, str](lambda _event: False, lambda event: str(event))
    stream.push(1)
    stream.push(2)
    stream.end("complete")

    assert await stream.result() == "complete"
    assert [event async for event in stream] == [1, 2]


async def test_result_waits_until_the_stream_ends() -> None:
    stream = number_stream()
    pending = asyncio.create_task(stream.result())
    await asyncio.sleep(0)
    assert not pending.done()

    stream.push(1)
    stream.end(1)
    assert await pending == 1


async def test_result_raises_when_ended_without_result() -> None:
    """那样会永久挂起；这里选择大声失败，避免测试里静默死锁。"""
    stream = EventStream[int, int](lambda _event: False, lambda event: event)
    stream.end()
    with pytest.raises(StreamEndedWithoutResult):
        await stream.result()


async def test_result_wakes_on_terminal_event_without_end() -> None:
    """回归：``done`` 是语义终止，生产者只推终态事件也必须叫醒已挂起的 ``result()``。

    先挂起再推，才是缺陷的真实形态——推完再调 ``result()`` 时 ``_has_result`` 已经
    为真，走的是短路返回，碰不到等待路径。
    """
    stream = number_stream()
    pending = asyncio.create_task(stream.result())
    await asyncio.sleep(0)
    assert not pending.done()

    stream.push(3)

    assert await asyncio.wait_for(pending, timeout=0.1) == 3


async def test_pending_result_raises_when_ended_without_result() -> None:
    """已经挂起的 ``result()`` 在无结果的 ``end()`` 之后必须立刻报错，不能挂到进程结束。"""
    stream = EventStream[int, int](lambda _event: False, lambda event: event)
    pending = asyncio.create_task(stream.result())
    await asyncio.sleep(0)

    stream.end()

    with pytest.raises(StreamEndedWithoutResult):
        await asyncio.wait_for(pending, timeout=0.1)


async def test_terminal_event_wakes_remaining_consumers_without_end() -> None:
    """终态事件只交付给一个消费者；其余挂起的消费者必须收到哨兵并退出。

    ``_done`` 置真之后 ``push`` 是空操作，等待者再也拿不到事件；不给哨兵就是永久挂起。
    """
    stream = number_stream()
    first = asyncio.create_task(anext(stream))
    second = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)

    stream.push(3)

    assert await asyncio.wait_for(first, timeout=0.1) == 3
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(second, timeout=0.1)


async def test_push_after_end_is_a_no_op() -> None:
    stream = number_stream()
    stream.end(7)
    stream.push(1)
    assert [event async for event in stream] == []
    assert await stream.result() == 7


async def test_push_is_synchronous() -> None:
    """生产者不能 ``await`` 消费者：``push`` 必须是普通函数，返回 ``None``。"""
    stream = number_stream()
    assert stream.push(1) is None


# ------------------------------------------------------------ 2. 慢消费者与取消


async def test_slow_consumer_does_not_drop_events() -> None:
    """生产者在后台跑、消费者慢慢读：50 个事件一个都不能少、顺序不能乱。"""
    stream = EventStream[int, None](lambda _event: False, lambda _event: None)

    async def produce() -> None:
        for index in range(50):
            stream.push(index)
            await asyncio.sleep(0)
        stream.end()

    producer = asyncio.create_task(produce())
    received: list[int] = []
    async for event in stream:
        received.append(event)
        await asyncio.sleep(0)  # 故意比生产者慢一拍
    await producer

    assert received == list(range(50))


async def test_cancelled_consumer_does_not_break_the_stream() -> None:
    """消费者被取消后，事件不能写给已取消的 future，也不能继续留在等待队列里。"""
    stream = number_stream()
    waiter = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)

    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    stream.push(1)  # 不应抛 InvalidStateError
    assert await anext(stream) == 1


# ------------------------------------------------------- 3. 消费者提前退出


async def test_aclose_wakes_waiters_and_drops_the_buffered_events() -> None:
    """消费者走了：挂起的等待者要收到哨兵，缓冲区里没人要的事件要丢掉。"""
    stream = number_stream()
    stream.push(1)
    stream.push(2)
    waiter = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)

    await stream.aclose()

    assert await asyncio.wait_for(waiter, timeout=0.1) == 1  # 先交付已排队的
    assert stream.closed
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert stream._events == deque()  # type: ignore[attr-defined]


async def test_aclose_leaves_no_result_so_result_raises() -> None:
    """关闭等于"这次请求没有结果"：``result()`` 大声失败，不永久挂起。"""
    stream = number_stream()
    pending = asyncio.create_task(stream.result())
    await asyncio.sleep(0)

    await stream.aclose()

    with pytest.raises(StreamEndedWithoutResult):
        await asyncio.wait_for(pending, timeout=0.1)


async def test_aclose_calls_the_close_hook_once() -> None:
    """关闭回调只触发一次：重复调用不重复取消生产者。"""
    stream = number_stream()
    calls: list[str] = []

    async def hook() -> None:
        calls.append("closed")

    stream.set_close_hook(hook)

    await stream.aclose()
    await stream.aclose()

    assert calls == ["closed"]


async def test_aclose_after_a_terminal_event_does_not_disturb_the_producer() -> None:
    """终态已到：生产者正在收尾（关连接、写日志），这时再取消会把收尾打断。"""
    stream = number_stream()
    calls: list[str] = []
    stream.set_close_hook(lambda: _record(calls))
    stream.push(3)

    await stream.aclose()

    assert calls == []


async def _record(calls: list[str]) -> None:
    calls.append("closed")


async def test_close_with_cancels_the_producer_task() -> None:
    """``close_with`` 把"关闭流"与"停止生产者任务"绑在一起。"""
    stream = EventStream[int, None](lambda _event: False, lambda _event: None)
    cancelled = asyncio.Event()

    async def producer() -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    task = asyncio.create_task(producer())
    await asyncio.sleep(0)
    stream.close_with(task)

    await stream.aclose()

    assert task.cancelled()
    await asyncio.wait_for(cancelled.wait(), timeout=0.1)


async def test_cancel_and_wait_returns_after_the_task_stops() -> None:
    """等任务真的结束再返回：只 ``cancel()`` 不等，连接可能还没关。"""

    async def slow() -> None:
        await asyncio.sleep(30)

    task = asyncio.create_task(slow())
    await asyncio.sleep(0)

    await asyncio.wait_for(cancel_and_wait(task), timeout=0.5)

    assert task.cancelled()


# ------------------------------------------------------------------ 4. 计时规则


async def test_done_event_times_the_final_message() -> None:
    clock = FakeClock()
    stream = AssistantMessageEventStream(clock)
    message = assistant_message(timestamp=0)
    clock.advance(20)

    stream.push(DoneEvent(reason="stop", message=message))

    assert message.duration_ms == 20
    assert (await stream.result()).duration_ms == 20


async def test_error_event_times_the_final_message() -> None:
    clock = FakeClock()
    stream = AssistantMessageEventStream(clock)
    error = assistant_message(timestamp=0)
    clock.advance(5)

    stream.push(ErrorEvent(reason="error", error=error))

    assert error.duration_ms == 5


async def test_assistant_result_wakes_on_done_event_without_end() -> None:
    """回归（子类）：只推 ``DoneEvent`` 也要唤醒 ``result()``，且耗时照常写入。"""
    clock = FakeClock()
    stream = AssistantMessageEventStream(clock)
    message = assistant_message(timestamp=0)
    pending = asyncio.create_task(stream.result())
    await asyncio.sleep(0)
    clock.advance(12)

    stream.push(DoneEvent(reason="stop", message=message))

    assert await asyncio.wait_for(pending, timeout=0.1) is message
    assert message.duration_ms == 12


async def test_end_with_result_times_it() -> None:
    clock = FakeClock()
    stream = AssistantMessageEventStream(clock)
    result = assistant_message(timestamp=0)
    clock.advance(9)

    stream.end(result)

    assert result.duration_ms == 9


async def test_existing_duration_is_kept_so_forwarding_does_not_retime() -> None:
    """转发别处已经测过的响应（如延迟回取）不该重新计时。"""
    clock = FakeClock()
    stream = AssistantMessageEventStream(clock)
    message = assistant_message(timestamp=0, duration_ms=1234)
    clock.advance(500)

    stream.push(DoneEvent(reason="stop", message=message))

    assert message.duration_ms == 1234


async def test_message_started_before_the_stream_is_left_untimed() -> None:
    clock = FakeClock(now=60_000)
    stream = AssistantMessageEventStream(clock)
    older = assistant_message(timestamp=0)

    stream.push(DoneEvent(reason="stop", message=older))

    assert older.duration_ms is None


async def test_message_pushed_after_completion_is_not_timed() -> None:
    clock = FakeClock()
    stream = AssistantMessageEventStream(clock)
    stream.push(DoneEvent(reason="stop", message=assistant_message(timestamp=0)))
    clock.advance(50)

    late = assistant_message(timestamp=0)
    stream.push(DoneEvent(reason="stop", message=late))

    assert late.duration_ms is None
