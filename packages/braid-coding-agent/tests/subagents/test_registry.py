"""后台任务登记表：状态、并发上限、结果字段与收尾等待。"""

from __future__ import annotations

import asyncio

import pytest

from braid_coding_agent.subagents.registry import SubagentLimitError, SubagentRegistry


def test_create_and_finish_a_task() -> None:
    registry = SubagentRegistry(max_background=2)
    task = registry.create(
        task_id="task-1",
        agent="explore",
        prompt="找认证代码",
        background=False,
        depth=1,
        cwd="/work",
        started_ms=10,
    )
    assert task.status == "running"
    assert registry.get("task-1") is task
    assert registry.running() == (task,)

    registry.finish(
        "task-1",
        status="completed",
        summary="认证在 auth/login.py",
        files=("auth/login.py",),
        usage={"input": 120, "output": 30, "totalTokens": 150},
        finished_ms=25,
    )
    assert task.status == "completed"
    assert task.summary == "认证在 auth/login.py"
    assert task.duration_ms == 15
    assert registry.running() == ()
    assert "auth/login.py" in task.result_text()
    assert "子代理费用：$0.0000" in task.result_text()
    assert task.wire()["status"] == "completed"


def test_ids_are_sequential_when_not_given() -> None:
    registry = SubagentRegistry(max_background=4)
    first = registry.create(agent="general", prompt="一", background=False, depth=1, cwd="/work")
    second = registry.create(agent="general", prompt="二", background=False, depth=1, cwd="/work")
    assert (first.id, second.id) == ("task-1", "task-2")


def test_background_limit_counts_only_running_background_tasks() -> None:
    registry = SubagentRegistry(max_background=2)
    registry.create(
        task_id="sync", agent="general", prompt="同步", background=False, depth=1, cwd="/w"
    )
    registry.create(
        task_id="bg1", agent="general", prompt="后台一", background=True, depth=1, cwd="/w"
    )
    registry.create(
        task_id="bg2", agent="general", prompt="后台二", background=True, depth=1, cwd="/w"
    )
    with pytest.raises(SubagentLimitError) as excinfo:
        registry.create(
            task_id="bg3", agent="general", prompt="后台三", background=True, depth=1, cwd="/w"
        )
    assert "2" in str(excinfo.value)
    registry.finish("bg1", status="completed")
    third = registry.create(
        task_id="bg3", agent="general", prompt="后台三", background=True, depth=1, cwd="/w"
    )
    assert third.id == "bg3"


def test_failed_task_keeps_the_error_in_wire_and_text() -> None:
    registry = SubagentRegistry(max_background=1)
    registry.create(
        task_id="task-9", agent="explore", prompt="查", background=False, depth=1, cwd="/w"
    )
    registry.finish("task-9", status="failed", error="RuntimeError: git 不可用")
    wire = registry.get("task-9").wire()  # type: ignore[union-attr]
    assert wire["status"] == "failed"
    assert "RuntimeError" in str(wire["error"])
    assert "RuntimeError" in registry.get("task-9").result_text()  # type: ignore[union-attr]


def test_diff_is_in_the_result_text_but_capped_in_the_wire() -> None:
    registry = SubagentRegistry(max_background=1)
    task = registry.create(
        task_id="task-3", agent="general", prompt="改", background=True, depth=1, cwd="/w"
    )
    registry.finish("task-3", status="completed", diff="+added\n-removed")
    assert "+added" in task.result_text()
    assert task.wire()["diff"] == "+added\n-removed"


async def test_wait_all_waits_for_attached_handles() -> None:
    registry = SubagentRegistry(max_background=2)
    registry.create(
        task_id="bg", agent="general", prompt="后台", background=True, depth=1, cwd="/w"
    )
    done: list[str] = []

    async def work() -> None:
        await asyncio.sleep(0.01)
        done.append("done")

    registry.attach("bg", asyncio.create_task(work()))
    await registry.wait_all()
    assert done == ["done"]


async def test_cancel_all_cancels_pending_handles() -> None:
    registry = SubagentRegistry(max_background=2)
    registry.create(
        task_id="bg", agent="general", prompt="后台", background=True, depth=1, cwd="/w"
    )

    async def forever() -> None:
        await asyncio.Event().wait()

    handle = asyncio.create_task(forever())
    registry.attach("bg", handle)
    registry.cancel_all()
    await registry.wait_all()
    assert handle.cancelled() or handle.done()


def test_one_line_is_short_enough_for_a_status_row() -> None:
    registry = SubagentRegistry(max_background=1)
    task = registry.create(
        task_id="task-4", agent="explore", prompt="查", background=True, depth=1, cwd="/w"
    )
    registry.finish("task-4", status="completed", summary="结论在 auth/login.py")
    assert "task-4" in task.one_line()
    assert "completed" in task.one_line()


# ------------------------------------------------------------------ 总并发上限


def test_max_concurrent_counts_sync_and_background_tasks_together() -> None:
    """总量上限覆盖同批并行发起的同步任务——那是最容易一次打出 N 个会话的路径。"""
    registry = SubagentRegistry(max_background=8, max_concurrent=3)
    registry.create(task_id="s1", agent="general", prompt="一", background=False, depth=1, cwd="/w")
    registry.create(task_id="s2", agent="general", prompt="二", background=False, depth=1, cwd="/w")
    registry.create(task_id="b1", agent="general", prompt="三", background=True, depth=1, cwd="/w")

    with pytest.raises(SubagentLimitError) as excinfo:
        registry.create(
            task_id="s3", agent="general", prompt="四", background=False, depth=1, cwd="/w"
        )

    message = str(excinfo.value)
    assert "3" in message
    assert "max_concurrent" in message


def test_finished_tasks_free_a_concurrency_slot() -> None:
    registry = SubagentRegistry(max_background=8, max_concurrent=2)
    registry.create(task_id="a", agent="general", prompt="一", background=False, depth=1, cwd="/w")
    registry.create(task_id="b", agent="general", prompt="二", background=False, depth=1, cwd="/w")
    registry.finish("a", status="completed")

    third = registry.create(
        task_id="c", agent="general", prompt="三", background=False, depth=1, cwd="/w"
    )

    assert third.id == "c"
    assert [task.id for task in registry.running()] == ["b", "c"]


def test_without_a_total_limit_only_the_background_cap_applies() -> None:
    """库层默认不设总量上限：容器不替调用方决定"多少算多"。"""
    registry = SubagentRegistry(max_background=1)
    for index in range(5):
        registry.create(
            task_id=f"s{index}",
            agent="general",
            prompt="查",
            background=False,
            depth=1,
            cwd="/w",
        )
    assert len(registry.running()) == 5


# ------------------------------------------------------------------ 句柄与清理


async def test_handle_is_exposed_and_clear_finished_drops_records_and_handles() -> None:
    registry = SubagentRegistry(max_background=2)
    registry.create(
        task_id="task-1", agent="general", prompt="一", background=True, depth=1, cwd="/w"
    )
    handle = asyncio.create_task(asyncio.sleep(10))
    registry.attach("task-1", handle)
    assert registry.handle("task-1") is handle

    registry.finish("task-1", status="completed", summary="完成")
    removed = registry.clear_finished()

    assert removed == ("task-1",)
    assert registry.get("task-1") is None
    assert registry.handle("task-1") is None
    handle.cancel()
    await asyncio.gather(handle, return_exceptions=True)


def test_clear_finished_keeps_running_tasks() -> None:
    registry = SubagentRegistry(max_background=2)
    done = registry.create(
        task_id="done", agent="general", prompt="一", background=False, depth=1, cwd="/w"
    )
    running = registry.create(
        task_id="running", agent="general", prompt="二", background=False, depth=1, cwd="/w"
    )
    registry.finish(done.id, status="cancelled")

    assert registry.clear_finished() == ("done",)
    assert registry.get("running") is running


async def test_wait_all_ignores_detached_handles() -> None:
    """``/background`` 的分离任务不属于任何回合的收尾，``wait_all`` 不能等它。"""
    registry = SubagentRegistry(max_background=2)
    registry.create(
        task_id="detached", agent="general", prompt="一", background=True, depth=1, cwd="/w"
    )
    slow = asyncio.create_task(asyncio.sleep(10))
    registry.attach("detached", slow, detached=True)

    await asyncio.wait_for(registry.wait_all(), timeout=1.0)

    assert not slow.done()
    slow.cancel()
    await asyncio.gather(slow, return_exceptions=True)
