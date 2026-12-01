"""子代理任务登记表：一次 ``task`` 调用对应一条记录。

登记表是运行时状态的唯一事实来源：``/agents``、``/tasks``、RPC 的 ``get_agents``
以及后台任务收尾都读它。子代理自己的会话文件是另一份事实来源，两者不合并——
前者回答"这次派生做了什么、跑到哪一步"，后者回答"子代理到底看到了什么"。

后台任务的 asyncio 句柄必须留在登记表里。``asyncio`` 对任务只持弱引用，
``create_task`` 之后不保存引用的任务可能在跑完之前被回收。
"""

from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass, field

from braid_ai.types import JsonValue
from braid_coding_agent.subagents.settings import TaskStatus

MAX_FILE_PATHS = 20
DEFAULT_DIFF_LIMIT = 6000


class SubagentLimitError(RuntimeError):
    """同时在跑的后台子代理已经到上限。"""


@dataclass(slots=True)
class SubagentTask:
    """一次派生任务的状态与结果。"""

    id: str
    agent: str
    prompt: str
    background: bool
    depth: int
    cwd: str
    status: TaskStatus = "running"
    session_file: str | None = None
    worktree: str | None = None
    branch: str | None = None
    summary: str = ""
    files: tuple[str, ...] = ()
    diff: str = ""
    usage: dict[str, int] = field(default_factory=dict[str, int])
    #: 子代理自己的美元账单，与父会话的累计费用分开记录。
    cost_usd: float = 0.0
    error: str | None = None
    started_ms: int = 0
    finished_ms: int | None = None

    @property
    def duration_ms(self) -> int | None:
        if self.finished_ms is None:
            return None
        return max(0, self.finished_ms - self.started_ms)

    def wire(self) -> dict[str, JsonValue]:
        wire: dict[str, JsonValue] = {
            "taskId": self.id,
            "agent": self.agent,
            "prompt": self.prompt,
            "background": self.background,
            "depth": self.depth,
            "cwd": self.cwd,
            "status": self.status,
            "summary": self.summary,
            "files": list(self.files[:MAX_FILE_PATHS]),
            "diff": self.diff[:DEFAULT_DIFF_LIMIT],
            "usage": {key: value for key, value in self.usage.items()},
            "costUsd": self.cost_usd,
            "startedMs": self.started_ms,
            "finishedMs": self.finished_ms,
            "durationMs": self.duration_ms,
        }
        for key, value in (
            ("sessionFile", self.session_file),
            ("worktree", self.worktree),
            ("branch", self.branch),
            ("error", self.error),
        ):
            if value is not None:
                wire[key] = value
        return wire

    def result_text(self, *, diff_limit: int = DEFAULT_DIFF_LIMIT) -> str:
        """给模型与终端看的完整结果。失败与运行中也各自有一句话交代。"""
        head = f"子代理任务 {self.id}（{self.agent}）· 状态 {self.status}"
        if self.status == "running":
            return f"{head}：仍在运行，结果会在任务结束时给出。"
        if self.status == "failed" or self.status == "cancelled":
            return f"{head}：{self.error or '没有更多错误信息'}。父任务可以改用其它工具继续。"
        lines = [head, f"摘要：{self.summary or '（子代理没有给出文本结论）'}"]
        if self.files:
            lines.append("关键文件：" + "、".join(self.files[:MAX_FILE_PATHS]))
        if self.usage:
            lines.append(
                f"子代理用量：输入 {self.usage.get('input', 0)} · "
                f"输出 {self.usage.get('output', 0)} · "
                f"合计 {self.usage.get('totalTokens', 0)} tokens（独立账单）"
            )
        lines.append(f"子代理费用：${self.cost_usd:.4f}（独立账单）")
        if self.session_file:
            lines.append(f"子会话文件：{self.session_file}")
        if self.worktree:
            lines.append(f"工作树：{self.worktree}（分支 {self.branch or '未知'}）")
        if self.diff:
            shown = self.diff[:diff_limit]
            marker = "\n…（diff 已截断）" if len(self.diff) > diff_limit else ""
            lines.append(f"工作树 diff：\n{shown}{marker}")
        return "\n".join(lines)

    def one_line(self) -> str:
        """状态区的一行。后台任务在跑时也要能看出是谁在跑。"""
        detail = self.error if self.status in ("failed", "cancelled") else self.summary
        tail = detail.replace("\n", " ")[:60] if detail else self.cwd
        return f"{self.id} · {self.agent} · {self.status} · {tail}"


class SubagentRegistry:
    """任务记录的容器。不持有会话对象，只持有句柄。

    ``max_concurrent`` 是**总数**上限（同步与后台一起算），``max_background`` 只约束
    后台那一类。两条分开是因为它们防的是不同的事：后台任务要占工作树与分支，同步任务
    不占，但一次并行工具批次里的多个同步调用同样会同时打出多个完整会话。
    """

    def __init__(self, *, max_background: int, max_concurrent: int | None = None) -> None:
        self._max_background = max_background
        self._max_concurrent = max_concurrent
        self._counter = itertools.count(1)
        self._tasks: dict[str, SubagentTask] = {}
        self._handles: dict[str, asyncio.Task[None]] = {}
        #: 不参与 ``wait_all`` 的句柄。``/background`` 分离出来的任务与父会话没有
        #: 同一个回合的收尾关系，父会话结束时不该替它等；它仍然可以被取消与查询。
        self._detached: set[str] = set()

    @property
    def max_background(self) -> int:
        return self._max_background

    @property
    def max_concurrent(self) -> int | None:
        return self._max_concurrent

    def create(
        self,
        *,
        agent: str,
        prompt: str,
        background: bool,
        depth: int,
        cwd: str,
        session_file: str | None = None,
        worktree: str | None = None,
        branch: str | None = None,
        started_ms: int = 0,
        task_id: str | None = None,
    ) -> SubagentTask:
        if background and len(self.running_background()) >= self._max_background:
            raise SubagentLimitError(
                f"同时在跑的后台子代理已达上限 {self._max_background}；"
                "等一个任务结束，或在 [agents] 里调大 max_background"
            )
        if self._max_concurrent is not None and len(self.running()) >= self._max_concurrent:
            raise SubagentLimitError(
                f"同时在跑的子代理已达上限 {self._max_concurrent}（同步与后台合计）；"
                "等一个任务结束，或在 [agents] 里调大 max_concurrent"
            )
        identifier = task_id or f"task-{next(self._counter)}"
        if task_id is None:
            while identifier in self._tasks:
                identifier = f"task-{next(self._counter)}"
        task = SubagentTask(
            id=identifier,
            agent=agent,
            prompt=prompt,
            background=background,
            depth=depth,
            cwd=cwd,
            session_file=session_file,
            worktree=worktree,
            branch=branch,
            started_ms=started_ms,
        )
        self._tasks[identifier] = task
        return task

    def get(self, task_id: str) -> SubagentTask | None:
        return self._tasks.get(task_id)

    def tasks(self) -> tuple[SubagentTask, ...]:
        return tuple(self._tasks.values())

    def running(self) -> tuple[SubagentTask, ...]:
        return tuple(task for task in self._tasks.values() if task.status == "running")

    def running_background(self) -> tuple[SubagentTask, ...]:
        return tuple(task for task in self.running() if task.background)

    def finish(
        self,
        task_id: str,
        *,
        status: TaskStatus,
        summary: str = "",
        files: tuple[str, ...] = (),
        diff: str = "",
        usage: dict[str, int] | None = None,
        cost_usd: float = 0.0,
        error: str | None = None,
        finished_ms: int = 0,
    ) -> SubagentTask:
        task = self._tasks[task_id]
        task.status = status
        task.summary = summary
        task.files = tuple(dict.fromkeys(files))[:MAX_FILE_PATHS]
        task.diff = diff
        task.usage = dict(usage or {})
        task.cost_usd = cost_usd
        task.error = error
        task.finished_ms = finished_ms
        return task

    def attach(self, task_id: str, handle: asyncio.Task[None], *, detached: bool = False) -> None:
        self._handles[task_id] = handle
        if detached:
            self._detached.add(task_id)

    def detach(self, task_id: str) -> None:
        self._handles.pop(task_id, None)
        self._detached.discard(task_id)

    def handle(self, task_id: str) -> asyncio.Task[None] | None:
        """后台任务的 asyncio 句柄。同步任务没有句柄，返回 ``None``。"""
        return self._handles.get(task_id)

    def clear_finished(self) -> tuple[str, ...]:
        """删掉已经结束的任务记录，返回被删掉的任务号。运行中的任务不动。"""
        removed = [task_id for task_id, task in self._tasks.items() if task.status != "running"]
        for task_id in removed:
            del self._tasks[task_id]
            self._handles.pop(task_id, None)
            self._detached.discard(task_id)
        return tuple(removed)

    async def wait_all(self) -> None:
        """等本次回合派出的后台任务收尾。``/background`` 的分离任务不在其中。"""
        handles = [
            handle for task_id, handle in self._handles.items() if task_id not in self._detached
        ]
        if not handles:
            return
        await asyncio.gather(*handles, return_exceptions=True)
        for task_id, handle in list(self._handles.items()):
            if handle.done():
                self.detach(task_id)

    def cancel_all(self) -> None:
        """父会话要退出时收掉还在跑的后台任务。"""
        for handle in self._handles.values():
            if not handle.done():
                handle.cancel()
        for task in self.running():
            if task.background:
                task.status = "cancelled"
                task.error = "父会话收尾，后台任务被取消"
                task.finished_ms = task.started_ms


__all__ = [
    "DEFAULT_DIFF_LIMIT",
    "MAX_FILE_PATHS",
    "SubagentLimitError",
    "SubagentRegistry",
    "SubagentTask",
]
