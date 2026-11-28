"""取消的两种读法：检查点与阻塞等待。

``CancelToken.cancelled`` 只能在"每圈都回到了自己的代码"的地方生效。一次网络读取
可能几分钟不返回，那里的取消必须与数据竞争（:func:`iter_until_cancelled`）。这组用例
断言的就是这件事：取消在几百毫秒内生效，不等数据源下一次返回。

时序断言全部带 ``asyncio.timeout``：破约的表现是**挂起**，不设超时会拖死整个测试进程。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from braid_ai import CancelToken, RequestAborted, iter_until_cancelled

# ------------------------------------------------------------------ 令牌本身


async def test_wait_returns_immediately_when_the_token_is_already_cancelled() -> None:
    token = CancelToken(cancelled=True)
    async with asyncio.timeout(0.5):
        await token.wait()


async def test_wait_resumes_when_the_token_is_cancelled_later() -> None:
    token = CancelToken()
    waiter = asyncio.create_task(token.wait())
    await asyncio.sleep(0)
    assert not waiter.done()

    token.cancel("later")

    async with asyncio.timeout(0.5):
        await waiter
    assert token.reason == "later"


def test_cancel_is_idempotent_and_keeps_the_first_reason() -> None:
    token = CancelToken()
    token.cancel("first")
    token.cancel("second")
    assert token.reason == "first"


# -------------------------------------------------------------- 迭代器与取消


async def test_forwards_every_item_when_nothing_is_cancelled() -> None:
    async def source() -> AsyncIterator[int]:
        for index in range(3):
            yield index

    token = CancelToken()
    received = [item async for item in iter_until_cancelled(source(), token)]

    assert received == [0, 1, 2]


async def test_forwards_every_item_without_a_token() -> None:
    async def source() -> AsyncIterator[int]:
        for index in range(3):
            yield index

    received = [item async for item in iter_until_cancelled(source(), None)]

    assert received == [0, 1, 2]


async def test_cancel_wins_while_the_source_is_still_blocked() -> None:
    """数据源挂住不返回：取消必须立刻生效，不能等它下一次 yield。"""
    token = CancelToken()

    async def silent() -> AsyncIterator[int]:
        await asyncio.sleep(30)
        yield 1  # pragma: no cover - 取消先到

    async def cancel_soon() -> None:
        await asyncio.sleep(0.05)
        token.cancel("user interrupt")

    canceller = asyncio.create_task(cancel_soon())
    async with asyncio.timeout(2):
        with pytest.raises(RequestAborted):
            async for _item in iter_until_cancelled(silent(), token):
                pass
    await canceller


async def test_cancel_after_some_items_keeps_the_delivered_prefix() -> None:
    token = CancelToken()

    async def two_then_hang() -> AsyncIterator[int]:
        yield 1
        yield 2
        await asyncio.sleep(30)
        yield 3  # pragma: no cover

    received: list[int] = []
    async with asyncio.timeout(2):
        with pytest.raises(RequestAborted):
            async for item in iter_until_cancelled(two_then_hang(), token):
                received.append(item)
                token.cancel("after the first item")
    # 已经交付的那一项保留；还没交出去的第二项随取消一起丢弃——请求已经终止，
    # 再补一条"半路的数据"只会让上层多想。
    assert received == [1]


async def test_aclose_stops_the_pending_read() -> None:
    """调用方提前退出时关掉迭代器：数据源的清理必须真的跑到。"""
    cleaned = False

    async def first_then_hang() -> AsyncIterator[int]:
        nonlocal cleaned
        try:
            yield 1
            await asyncio.sleep(30)
            yield 2  # pragma: no cover
        finally:
            cleaned = True

    token = CancelToken()
    stream = iter_until_cancelled(first_then_hang(), token)
    async with asyncio.timeout(2):
        async for item in stream:
            assert item == 1
            break
        await stream.aclose()

    assert cleaned is True


async def test_cancelling_the_consumer_closes_the_source() -> None:
    """读取正挂在 ``sleep`` 上时取消消费者：读取任务被取消，数据源的 ``finally`` 也跑完。

    这是生产者的实际退出路径：外层任务被取消 → 取消点在 ``__anext__`` 内 → 迭代器的
    ``finally`` 收尾。对同一个生成器同时调 ``aclose()`` 是非法的（它正在运行）。
    """
    cleaned = False

    async def never() -> AsyncIterator[int]:
        nonlocal cleaned
        try:
            await asyncio.sleep(30)
            yield 1  # pragma: no cover
        finally:
            cleaned = True

    token = CancelToken()
    stream = iter_until_cancelled(never(), token)
    consumer = asyncio.create_task(anext(stream))
    await asyncio.sleep(0.02)
    assert not consumer.done()

    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer

    assert cleaned is True


async def test_stop_async_iteration_ends_the_wrapper_cleanly() -> None:
    async def empty() -> AsyncIterator[int]:
        return
        yield 1  # pragma: no cover

    token = CancelToken()
    assert [item async for item in iter_until_cancelled(empty(), token)] == []
