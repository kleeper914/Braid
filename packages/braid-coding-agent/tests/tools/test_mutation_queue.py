"""``FileMutationQueue``：同一路径串行、不同路径并行、异常也要释放锁。"""

from __future__ import annotations

import asyncio

import pytest

from braid_coding_agent.tools.mutation_queue import FileMutationQueue, mutation_key


async def test_same_path_is_serialized() -> None:
    queue = FileMutationQueue()
    active = 0
    peak = 0
    order: list[str] = []

    async def operation(name: str) -> None:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        order.append(f"{name}:start")
        await asyncio.sleep(0.02)
        order.append(f"{name}:end")
        active -= 1

    await asyncio.gather(
        queue.run("/tmp/a.txt", lambda: operation("first")),
        queue.run("/tmp/a.txt", lambda: operation("second")),
    )

    assert peak == 1
    assert order == ["first:start", "first:end", "second:start", "second:end"]


async def test_different_paths_run_in_parallel() -> None:
    queue = FileMutationQueue()
    # 两人都到齐才放行：如果被串行化，第一个会卡在 barrier 上直到超时。
    barrier = asyncio.Barrier(2)

    async def wait_at_barrier() -> None:
        await asyncio.wait_for(barrier.wait(), timeout=1)

    await asyncio.gather(
        queue.run("/tmp/a.txt", wait_at_barrier),
        queue.run("/tmp/b.txt", wait_at_barrier),
    )


async def test_lock_is_released_after_an_exception() -> None:
    queue = FileMutationQueue()

    async def boom() -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await queue.run("/tmp/a.txt", boom)

    assert queue.locked_paths() == 0

    async def ok() -> str:
        return "done"

    assert await queue.run("/tmp/a.txt", ok) == "done"


async def test_lock_table_does_not_grow() -> None:
    queue = FileMutationQueue()

    async def noop() -> None:
        return None

    for index in range(5):
        await queue.run(f"/tmp/file{index}.txt", noop)

    assert queue.locked_paths() == 0


def test_keys_are_real_paths_not_spellings() -> None:
    assert mutation_key("/tmp/./a.txt") == mutation_key("/tmp/a.txt")
    assert mutation_key("/tmp/x/../a.txt") == mutation_key("/tmp/a.txt")
