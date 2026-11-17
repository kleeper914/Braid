"""按配置顺序跑验证命令，把退出码与关键输出折成一段可行动的摘要。

## 为什么不是直接让模型跑 ``bash``

``bash`` 能跑同样的命令，但两件事它做不到：

1. **顺序与完整性由配置保证**。哪几条命令算"验证"是项目约定，不该每次由模型临场决定；
   模型漏跑类型检查时，用户从回答里看不出来。
2. **失败预算**。连续三次验证失败之后必须停下来报告，而不是继续"再改一版试试"。
   这个计数需要一个跨调用存在的对象，``bash`` 是无状态的。

## 输出怎么截

一条 ``pytest`` 失败可能打印几千行。汇总里每条命令只保留**尾部** 40 行 / 8KB：
失败的原因与统计都在尾部。整段输出超过 512KB 时保留头尾各 256KB，中间插一行标记——
``ruff`` 的错误在头部、``pytest`` 的结论在尾部，只留一边都会丢掉关键信息。

## 退出码与"没跑完"是两件事

超时不算"失败退出码 1"：前者的含义是"这条命令的结果未知"，后者是"它跑完了并报告有
问题"。摘要里分开写，模型才知道该重跑还是该改代码。
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass

from braid_ai.cancel import CancelToken
from braid_coding_agent.cancellation import OperationAborted
from braid_coding_agent.tools.operations import CommandTimedOut, ShellOperations
from braid_coding_agent.tools.truncate import clip_tail
from braid_coding_agent.verify.settings import VerifyCommand, VerifySettings

#: 单条命令展示的行数与字节上限。
STEP_MAX_LINES = 40
STEP_MAX_BYTES = 8 * 1024
#: 缓冲的头尾各留多少字节。超过这个量就认为输出太长，只保留两端。
_BUFFER_SIDE_BYTES = 256 * 1024


@dataclass(slots=True, frozen=True)
class StepOutcome:
    """一条验证命令的结果。``exit_code`` 为 ``None`` 表示它没有跑完。"""

    name: str
    command: str
    exit_code: int | None
    duration_seconds: float
    output: str
    timed_out: bool = False

    @property
    def passed(self) -> bool:
        return self.exit_code == 0

    @property
    def status(self) -> str:
        if self.timed_out:
            return "timed out"
        if self.exit_code is None:
            return "did not finish"
        return "passed" if self.exit_code == 0 else f"failed (exit {self.exit_code})"


@dataclass(slots=True, frozen=True)
class VerifyReport:
    """一次验证的完整结果。

    ``configured`` 是配置里的命令名，``steps`` 可能只是它的前缀（``fail_fast`` 之后
    剩下的没有执行）。两者分开存，摘要才能写清"哪些没跑"。
    """

    steps: tuple[StepOutcome, ...]
    configured: tuple[str, ...]
    duration_seconds: float

    @property
    def total(self) -> int:
        return len(self.configured)

    @property
    def passed(self) -> bool:
        return len(self.steps) == self.total and all(step.passed for step in self.steps)

    @property
    def failures(self) -> tuple[StepOutcome, ...]:
        return tuple(step for step in self.steps if not step.passed)

    @property
    def skipped(self) -> tuple[str, ...]:
        """没有执行的命令名，按配置顺序。"""
        return self.configured[len(self.steps) :]


@dataclass(slots=True)
class VerifyBudget:
    """连续失败计数。跨工具调用存在，一个用户回合开始时清零。

    ``limit`` 来自 ``[verify].max_consecutive_failures``。计数只在验证**通过**时清零：
    一次通过说明这一轮修复有效，之前的失败不再累积。
    """

    limit: int
    consecutive_failures: int = 0
    #: 上一次失败的报告摘要。预算用尽时把它原样交回模型，省掉一次没有结果的调用。
    last_summary: str = ""

    def begin_turn(self) -> None:
        """新的用户回合：重新给满额度。"""
        self.consecutive_failures = 0
        self.last_summary = ""

    def record(self, report: VerifyReport, summary: str) -> None:
        if report.passed:
            self.consecutive_failures = 0
            self.last_summary = ""
            return
        self.consecutive_failures += 1
        self.last_summary = summary

    @property
    def exhausted(self) -> bool:
        return self.consecutive_failures >= self.limit

    def streak_text(self) -> str:
        """``failure streak: 1/3`` 这类一行说明。模型需要知道还剩几次机会。"""
        return f"failure streak: {self.consecutive_failures}/{self.limit}"


class VerifyRunner:
    """一个会话的验证执行器。``shell`` 决定命令在哪里跑（本机或沙箱）。"""

    def __init__(
        self,
        settings: VerifySettings,
        *,
        cwd: str,
        shell: ShellOperations,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._settings = settings
        self._cwd = cwd
        self._shell = shell
        self._env = env
        self._budget = VerifyBudget(limit=settings.max_consecutive_failures)

    @property
    def settings(self) -> VerifySettings:
        return self._settings

    @property
    def budget(self) -> VerifyBudget:
        return self._budget

    async def run(self, *, signal: CancelToken | None = None) -> VerifyReport:
        """按配置顺序执行。取消直接抛出，不把半次验证当成一次失败。"""
        started = time.monotonic()
        outcomes: list[StepOutcome] = []
        for command in self._settings.commands:
            if signal is not None and signal.cancelled:
                raise OperationAborted("verify aborted")
            outcome = await self._run_step(command, signal)
            outcomes.append(outcome)
            if not outcome.passed and self._settings.fail_fast:
                break
        return VerifyReport(
            steps=tuple(outcomes),
            configured=self._settings.names(),
            duration_seconds=round(time.monotonic() - started, 1),
        )

    async def _run_step(self, command: VerifyCommand, signal: CancelToken | None) -> StepOutcome:
        buffer = _OutputBuffer()
        started = time.monotonic()
        timeout = self._settings.timeout_for(command)
        try:
            exit_code: int | None = await self._shell.exec(
                command.command,
                self._cwd,
                on_data=buffer.append,
                timeout=timeout,
                signal=signal,
                env=self._env,
            )
            timed_out = False
        except CommandTimedOut:
            exit_code = None
            timed_out = True
        duration = round(time.monotonic() - started, 1)
        return StepOutcome(
            name=command.name,
            command=command.command,
            exit_code=exit_code,
            duration_seconds=duration,
            output=clip_tail(buffer.text(), max_lines=STEP_MAX_LINES, max_bytes=STEP_MAX_BYTES),
            timed_out=timed_out,
        )


def format_report(report: VerifyReport) -> str:
    """模型看到的那段文本。首行给结论，之后逐条给状态与输出。"""
    passed = sum(1 for step in report.steps if step.passed)
    head = f"verify: {passed}/{report.total} passed in {report.duration_seconds:g}s"
    if not report.passed:
        reasons = ", ".join(f"{step.name} {step.status}" for step in report.failures)
        head += f" — {reasons}"
    if report.skipped:
        head += f" — not run: {', '.join(report.skipped)}"
    lines = [head]
    for index, step in enumerate(report.steps, start=1):
        lines.append(
            f"[{index}/{report.total}] {step.name} — {step.command} → {step.status} "
            f"({step.duration_seconds:g}s)"
        )
        if step.output:
            lines.extend(f"    {line}" for line in step.output.splitlines())
    return "\n".join(lines)


class _OutputBuffer:
    """命令输出的头尾保留。超过上限时中间那段被丢掉并标记。"""

    __slots__ = ("_dropped", "_head", "_tail")

    def __init__(self) -> None:
        self._head = bytearray()
        self._tail = bytearray()
        self._dropped = False

    def append(self, data: bytes) -> None:
        if len(self._head) < _BUFFER_SIDE_BYTES:
            take = _BUFFER_SIDE_BYTES - len(self._head)
            self._head += data[:take]
            data = data[take:]
        if not data:
            return
        self._dropped = True
        self._tail += data
        if len(self._tail) > _BUFFER_SIDE_BYTES:
            del self._tail[: len(self._tail) - _BUFFER_SIDE_BYTES]

    def text(self) -> str:
        head = self._head.decode("utf-8", errors="replace")
        if not self._dropped:
            return head
        tail = self._tail.decode("utf-8", errors="replace")
        return f"{head}\n[... middle of the output dropped ...]\n{tail}"


__all__ = [
    "STEP_MAX_BYTES",
    "STEP_MAX_LINES",
    "StepOutcome",
    "VerifyBudget",
    "VerifyReport",
    "VerifyRunner",
    "format_report",
]
