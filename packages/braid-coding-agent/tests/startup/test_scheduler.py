"""后台调度器：优先级、并发上限、超时、重试与取消。"""

from __future__ import annotations

import asyncio

import pytest

from braid_coding_agent.startup.scheduler import (
    BackgroundScheduler,
    SchedulerFullError,
    TaskPriority,
)


async def test_tasks_run_in_priority_order() -> None:
    order: list[str] = []
    scheduler = BackgroundScheduler(concurrency=1)
    await scheduler.start()

    for name, priority in (
        ("manual", TaskPriority.MANUAL),
        ("eager", TaskPriority.EAGER),
        ("critical", TaskPriority.CRITICAL),
    ):
        scheduler.submit(name, lambda name=name: _record(order, name), priority=priority)
    await scheduler.wait_idle()
    await scheduler.shutdown()

    assert order == ["critical", "eager", "manual"]


async def test_concurrency_limit_is_respected() -> None:
    running = 0
    peak = 0

    async def task() -> None:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.02)
        running -= 1

    scheduler = BackgroundScheduler(concurrency=2)
    await scheduler.start()
    for index in range(6):
        scheduler.submit(f"task-{index}", task)
    await scheduler.wait_idle()
    await scheduler.shutdown()

    assert peak == 2


async def test_timeout_marks_task_and_does_not_block_queue() -> None:
    async def slow() -> None:
        await asyncio.sleep(10)

    async def fast() -> None:
        return None

    scheduler = BackgroundScheduler(concurrency=1)
    await scheduler.start()
    scheduler.submit("slow", slow, timeout_s=0.01)
    scheduler.submit("fast", fast)
    await scheduler.wait_idle()
    await scheduler.shutdown()

    states = {item.name: item.state for item in scheduler.snapshot()}
    assert states == {"slow": "timed_out", "fast": "succeeded"}


async def test_retry_succeeds_after_transient_failure() -> None:
    attempts = 0

    async def flaky() -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError("暂时失败")

    scheduler = BackgroundScheduler(concurrency=1, retry_backoff_s=0.001)
    await scheduler.start()
    scheduler.submit("flaky", flaky, retries=2)
    await scheduler.wait_idle()
    await scheduler.shutdown()

    record = scheduler.snapshot()[0]
    assert record.state == "succeeded"
    assert record.attempts == 3


async def test_pending_limit_rejects_new_tasks() -> None:
    scheduler = BackgroundScheduler(concurrency=1, max_pending=1)
    await scheduler.start()
    scheduler.submit("first", lambda: _sleep())

    with pytest.raises(SchedulerFullError):
        scheduler.submit("second", lambda: _sleep())
    await scheduler.wait_idle()
    await scheduler.shutdown()


async def test_cancel_running_task_marks_cancelled() -> None:
    started = asyncio.Event()

    async def long_running() -> None:
        started.set()
        await asyncio.sleep(10)

    scheduler = BackgroundScheduler(concurrency=1)
    await scheduler.start()
    scheduler.submit("long", long_running)
    await started.wait()
    scheduler.cancel("long")
    await scheduler.wait_idle()
    await scheduler.shutdown()

    assert scheduler.snapshot()[0].state == "cancelled"


async def _record(order: list[str], name: str) -> None:
    order.append(name)


async def _sleep() -> None:
    await asyncio.sleep(0.01)
