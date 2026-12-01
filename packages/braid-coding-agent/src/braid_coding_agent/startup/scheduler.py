"""后台任务调度：优先级、并发上限、超时、取消、重试与协作式资源记账。

异步只表示不阻塞调用方，不表示不消耗 CPU 与磁盘。启动阶段同时扫描技能目录、
连接多个 MCP 服务器、读取项目信息时，需要限制同时在跑的任务数，并让每次任务
结束后主动让出事件循环，交互输入才有机会插进来。

调度器不替任务做 OS 级资源隔离；CPU 配额由沙箱或外部进程限制负责，这里记录
每个任务的 CPU 时间并在超过预算时计数，供 ``/monitor`` 观察后台是否干扰交互。
"""

from __future__ import annotations

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import IntEnum
from typing import Literal

from braid_coding_agent.startup.monitor import StartupMonitor

__all__ = [
    "BackgroundScheduler",
    "ScheduledTask",
    "SchedulerFullError",
    "TaskPriority",
]

type TaskState = Literal["pending", "running", "succeeded", "failed", "cancelled", "timed_out"]
type TaskPolicy = Literal["required", "eager", "lazy", "manual"]


class TaskPriority(IntEnum):
    """数值越小越先执行。安全检查永远排在功能预热之前。"""

    CRITICAL = 0
    EAGER = 10
    NORMAL = 20
    LAZY = 30
    MANUAL = 40


class SchedulerFullError(RuntimeError):
    """未完成任务数达到上限。调用方应当减少任务或提高上限。"""


@dataclass(slots=True, frozen=True)
class ScheduledTask:
    """一次提交的只读快照。``error`` 只在失败或超时时非空。"""

    name: str
    priority: TaskPriority
    policy: TaskPolicy
    state: TaskState
    attempts: int = 0
    duration_ms: float = 0.0
    cpu_ms: float = 0.0
    error: str | None = None


@dataclass(slots=True)
class _Queued:
    name: str
    priority: TaskPriority
    policy: TaskPolicy
    factory: Callable[[], Awaitable[None] | None]
    timeout_s: float | None
    retries: int
    sequence: int


@dataclass(slots=True)
class _State:
    queued: _Queued
    state: TaskState = "pending"
    attempts: int = 0
    started: float = 0.0
    duration_ms: float = 0.0
    cpu_ms: float = 0.0
    error: str | None = None
    handle: asyncio.Task[None] | None = None
    cancel_requested: bool = False

    def snapshot(self) -> ScheduledTask:
        return ScheduledTask(
            name=self.queued.name,
            priority=self.queued.priority,
            policy=self.queued.policy,
            state=self.state,
            attempts=self.attempts,
            duration_ms=self.duration_ms,
            cpu_ms=self.cpu_ms,
            error=self.error,
        )


class BackgroundScheduler:
    """固定数量 worker 消费的优先级队列。

    :param concurrency: 同时执行的任务数上限。
    :param max_pending: 未完成任务数上限，包含排队与运行中的任务。
    :param retry_backoff_s: 第 N 次重试前等待 ``N * retry_backoff_s`` 秒。
    :param yield_delay_s: 每个任务结束后主动让出事件循环的时间。
    :param cpu_budget_ms: 单个任务的协作式 CPU 预算，超出只记数不强制终止。
    :param on_failure: 后台失败回调，CLI 用它把错误写到 stderr。
    :param on_change: 任务状态变化回调，界面用它做批量刷新。
    """

    def __init__(
        self,
        *,
        concurrency: int = 4,
        max_pending: int = 64,
        retry_backoff_s: float = 0.05,
        yield_delay_s: float = 0.001,
        cpu_budget_ms: float | None = None,
        monitor: StartupMonitor | None = None,
        on_failure: Callable[[ScheduledTask], None] | None = None,
        on_change: Callable[[ScheduledTask], None] | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError("并发上限至少为 1")
        if max_pending < concurrency:
            raise ValueError("未完成任务上限不能小于并发上限")
        self._concurrency = concurrency
        self._max_pending = max_pending
        self._retry_backoff_s = retry_backoff_s
        self._yield_delay_s = yield_delay_s
        self._cpu_budget_ms = cpu_budget_ms
        self._monitor = monitor
        self._on_failure = on_failure
        self._listeners: list[Callable[[ScheduledTask], None]] = []
        if on_change is not None:
            self._listeners.append(on_change)
        self._queue: asyncio.PriorityQueue[tuple[int, int, _Queued]] = asyncio.PriorityQueue()
        self._states: dict[str, _State] = {}
        self._workers: list[asyncio.Task[None]] = []
        self._sequence = 0
        self._running = 0
        self._started = False
        self._idle = asyncio.Event()
        self._idle.set()

    async def start(self) -> None:
        """启动 worker。重复调用无副作用。"""
        if self._started:
            return
        self._started = True
        self._workers = [
            asyncio.create_task(self._work(), name=f"braid-startup-{index}")
            for index in range(self._concurrency)
        ]

    def subscribe(self, listener: Callable[[ScheduledTask], None]) -> Callable[[], None]:
        """注册任务状态变化回调，返回退订函数。界面用它合并刷新。"""
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def submit(
        self,
        name: str,
        factory: Callable[[], Awaitable[None] | None],
        *,
        priority: TaskPriority = TaskPriority.NORMAL,
        policy: TaskPolicy = "eager",
        timeout_s: float | None = 30.0,
        retries: int = 0,
    ) -> None:
        """提交一个任务。重名且未完成的任务按调用错误处理。"""
        if not self._started:
            raise RuntimeError("调度器还没有启动：先 await scheduler.start()")
        if name in self._states and self._states[name].state in ("pending", "running"):
            raise ValueError(f"后台任务 {name!r} 已经在运行")
        active = sum(1 for state in self._states.values() if state.state in ("pending", "running"))
        if active >= self._max_pending:
            raise SchedulerFullError(f"后台任务数已达上限 {self._max_pending}；先等待现有任务完成")
        self._sequence += 1
        queued = _Queued(
            name=name,
            priority=priority,
            policy=policy,
            factory=factory,
            timeout_s=timeout_s,
            retries=max(retries, 0),
            sequence=self._sequence,
        )
        state = _State(queued=queued)
        self._states[name] = state
        self._idle.clear()
        self._queue.put_nowait((int(priority), queued.sequence, queued))
        self._notify(state)
        if self._monitor is not None:
            self._monitor.increment("tasks_submitted")

    async def wait_idle(self) -> None:
        """等到队列为空且没有任务在运行。"""
        while self._has_active():
            await self._idle.wait()
            self._idle.clear()

    def snapshot(self) -> tuple[ScheduledTask, ...]:
        """按提交顺序返回任务快照。"""
        return tuple(
            state.snapshot()
            for state in sorted(self._states.values(), key=lambda item: item.queued.sequence)
        )

    def cancel(self, name: str) -> bool:
        """取消一个排队或运行中的任务。返回是否找到可取消的任务。"""
        state = self._states.get(name)
        if state is None or state.state not in ("pending", "running"):
            return False
        state.cancel_requested = True
        if state.handle is not None:
            state.handle.cancel()
        else:
            state.state = "cancelled"
            self._notify(state)
            self._maybe_idle()
        return True

    async def shutdown(self) -> None:
        """停止 worker；排队中的任务标记为取消。"""
        for state in self._states.values():
            if state.state == "pending":
                state.state = "cancelled"
                self._notify(state)
            if state.handle is not None and not state.handle.done():
                state.handle.cancel()
        for worker in self._workers:
            worker.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers = []
        self._started = False
        self._maybe_idle()

    # ------------------------------------------------------------------ 内部

    async def _work(self) -> None:
        while True:
            priority, sequence, queued = await self._queue.get()
            del priority, sequence
            state = self._states[queued.name]
            if state.cancel_requested:
                state.state = "cancelled"
                self._queue.task_done()
                self._notify(state)
                self._maybe_idle()
                continue
            self._running += 1
            state.state = "running"
            state.started = time.perf_counter()
            cpu_started = time.process_time()
            self._notify(state)
            try:
                while True:
                    state.attempts += 1
                    state.handle = asyncio.create_task(
                        self._invoke(queued.factory), name=f"braid-task-{queued.name}"
                    )
                    try:
                        if queued.timeout_s is None:
                            await state.handle
                        else:
                            await asyncio.wait_for(state.handle, queued.timeout_s)
                    except TimeoutError:
                        state.state = "timed_out"
                        state.error = f"超过 {queued.timeout_s:g} 秒未完成"
                        break
                    except asyncio.CancelledError:
                        current = asyncio.current_task()
                        if current is not None and current.cancelling():
                            raise
                        state.state = "cancelled"
                        state.error = "任务被取消"
                        break
                    except Exception as exc:
                        state.error = str(exc) or type(exc).__name__
                        if state.attempts <= queued.retries:
                            await asyncio.sleep(self._retry_backoff_s * state.attempts)
                            continue
                        state.state = "failed"
                        break
                    else:
                        state.state = "succeeded"
                        break
            finally:
                state.duration_ms = (time.perf_counter() - state.started) * 1000.0
                state.cpu_ms = (time.process_time() - cpu_started) * 1000.0
                self._record_cpu(state)
                state.handle = None
            self._running -= 1
            self._queue.task_done()
            self._finish(state)
            await asyncio.sleep(self._yield_delay_s)

    async def _invoke(self, factory: Callable[[], Awaitable[None] | None]) -> None:
        outcome = factory()
        if inspect.isawaitable(outcome):
            await outcome

    def _record_cpu(self, state: _State) -> None:
        # 任务 CPU 时间只能通过进程级 process_time 的差值近似归属。并发任务会互相
        # 串扰，这里把它当作上限估计，供 /monitor 判断后台是否明显抢占交互。
        if self._monitor is None:
            return
        self._monitor.metric(f"task.{state.queued.name}.duration_ms", state.duration_ms)
        self._monitor.metric(f"task.{state.queued.name}.cpu_ms", state.cpu_ms)
        previous = self._monitor.metric_value("background_cpu_ms")
        self._monitor.metric("background_cpu_ms", previous + state.cpu_ms)
        if self._cpu_budget_ms is not None and state.cpu_ms > self._cpu_budget_ms:
            self._monitor.increment("task_cpu_over_budget")

    def _finish(self, state: _State) -> None:
        if state.state == "succeeded":
            if self._monitor is not None:
                self._monitor.increment("tasks_succeeded")
        else:
            if self._monitor is not None:
                self._monitor.increment(f"tasks_{state.state}")
            if self._on_failure is not None:
                self._on_failure(state.snapshot())
        if self._monitor is not None:
            self._monitor.mark(
                f"task.{state.queued.name}",
                detail=state.state,
            )
        self._notify(state)
        self._maybe_idle()

    def _notify(self, state: _State) -> None:
        snapshot = state.snapshot()
        for listener in tuple(self._listeners):
            listener(snapshot)

    def _has_active(self) -> bool:
        return self._running > 0 or any(state.state == "pending" for state in self._states.values())

    def _maybe_idle(self) -> None:
        if not self._has_active():
            self._idle.set()
