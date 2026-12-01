"""渲染批处理：短窗口内的多次请求只触发一次刷新。"""

from __future__ import annotations

import asyncio

from braid_coding_agent.render.batch import RenderBatcher


async def test_multiple_requests_in_one_window_flush_once() -> None:
    calls: list[int] = []
    batcher = RenderBatcher(lambda: calls.append(1), delay_s=0.001)

    batcher.request()
    batcher.request()
    batcher.request()

    assert calls == []
    await asyncio.sleep(0.01)
    assert calls == [1]


async def test_request_after_flush_schedules_another_frame() -> None:
    calls: list[int] = []
    batcher = RenderBatcher(lambda: calls.append(1), delay_s=0.001)

    batcher.request()
    await asyncio.sleep(0.01)
    batcher.request()
    await asyncio.sleep(0.01)

    assert calls == [1, 1]


async def test_close_cancels_pending_flush() -> None:
    calls: list[int] = []
    batcher = RenderBatcher(lambda: calls.append(1), delay_s=0.001)

    batcher.request()
    batcher.close()
    await asyncio.sleep(0.01)

    assert calls == []


async def test_flush_now_skips_remaining_window() -> None:
    calls: list[int] = []
    batcher = RenderBatcher(lambda: calls.append(1), delay_s=1.0)

    batcher.request()
    batcher.flush_now()

    assert calls == [1]
