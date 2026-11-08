"""进程收尾：终止信号与三种模式共用的关闭序列（S30 第二半）。

上游在 ``rpc-mode.ts:366-380``、``print-mode.ts:50-66``、
``interactive-mode.ts:4383-4395`` 里各写了一遍同样的东西：注册 ``SIGTERM``（非
Windows 再加 ``SIGHUP``）→ 杀掉 detach 的子进程 → ``dispose`` 运行时 → flush
stdout → 以 143 / 129 退出。Python 侧把"信号"与"关闭序列"抽成本模块，三种模式
只决定"信号到达之后怎么打断自己的主循环"。

## 退出码

``128 + 信号编号``：``SIGTERM``(15) → 143，``SIGHUP``(1) → 129。这是 shell 与
进程管理器共同认的约定，与上游逐字一致。管道读端关闭时同样是 ``128 + 信号编号``，
只不过那是 ``SIGPIPE``(13) → 141：写已经没人读的流，本质上就是被那个信号打断的。

## 为什么不做"信号里直接动作"

``loop.add_signal_handler`` 的回调排在事件循环里执行，不能 ``await``。所以回调只
记录信号编号并唤醒等待者；真正的取消与落盘由各自的模式在主循环里完成——
``dispose()`` 会 abort 当前 run 并等它空闲，转录里那条 ``aborted`` 助手消息因此
能写完，客户端也还能收到 ``agent_settled``。
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import threading
from collections.abc import Awaitable, Callable
from typing import Final, NoReturn, TextIO

from pi_coding_agent.session.agent_session import AgentSession

logger = logging.getLogger(__name__)

__all__ = [
    "BROKEN_PIPE_EXIT_CODE",
    "TERMINATION_SIGNALS",
    "TerminationHandler",
    "exit_code_for",
    "exit_process",
    "shutdown_session",
    "silence_broken_pipe",
]


def _termination_signals() -> tuple[int, ...]:
    """要收尾的终止信号。Windows 没有 ``SIGHUP``，只处理 ``SIGTERM``。"""
    numbers = [signal.SIGTERM]
    hup = getattr(signal, "SIGHUP", None)
    if hup is not None:
        numbers.append(hup)
    return tuple(numbers)


#: 需要走收尾流程的终止信号。
TERMINATION_SIGNALS: Final[tuple[int, ...]] = _termination_signals()


def exit_code_for(signum: int) -> int:
    """信号驱动的退出码：``128 + 信号编号``（``SIGTERM`` → 143、``SIGHUP`` → 129）。"""
    return 128 + signum


#: 管道读端关闭时的退出码：``128 + SIGPIPE``。Windows 没有 ``SIGPIPE``，按编号 13 算。
BROKEN_PIPE_EXIT_CODE: Final[int] = 128 + getattr(signal, "SIGPIPE", 13)


def silence_broken_pipe(stream: TextIO) -> None:
    """把已经断开的输出流指到 ``/dev/null``，让剩下的写入落在空设备上。

    Python 启动时把 ``SIGPIPE`` 设成忽略，写没人读的管道因此变成
    ``BrokenPipeError``。异常本身可以捕获，麻烦在解释器退出时还会再刷一次缓冲：
    那一次发生在 ``sys.excepthook`` 之后，只能看到 ``Exception ignored`` 和一串
    追踪，退出码也被改写成 120。换掉文件描述符之后进程安静退出，退出码仍是调用方
    指定的那个（141）。做法取自 Python 文档 ``signal`` 模块里关于 ``SIGPIPE`` 的说明。
    """
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, stream.fileno())
    os.close(devnull)


class TerminationHandler:
    """把 ``SIGTERM`` / ``SIGHUP`` 变成一次可等待的退出请求。

    用法有两种：print 与 RPC 用 :meth:`wait` 跟主循环赛跑；REPL 起一个伴随任务
    等它，醒来后打断正在等待的输入。两种用法都靠同一个事实：信号到达时先记下
    编号，再唤醒等待者。

    装不上处理器（Windows、非主线程、事件循环不支持）时 :attr:`installed` 为假，
    调用方必须自己判断——静默地"以为装了信号处理器"会让进程在收到 SIGTERM 时
    直接消失，正是本切片要修的缺陷。
    """

    def __init__(self) -> None:
        self._signum: int | None = None
        self._future: asyncio.Future[int] | None = None
        self._installed: list[int] = []
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def installed(self) -> bool:
        """是否真的装上了至少一个处理器。"""
        return bool(self._installed)

    @property
    def signum(self) -> int | None:
        """已经收到的终止信号编号；没有收到时为 ``None``。"""
        return self._signum

    @property
    def exit_code(self) -> int:
        """这次退出该用的码：没有信号时是 0。"""
        return 0 if self._signum is None else exit_code_for(self._signum)

    @property
    def signal_name(self) -> str | None:
        """信号名字，供日志与测试断言用。"""
        if self._signum is None:
            return None
        return signal.Signals(self._signum).name

    def install(self) -> None:
        """注册处理器。装不上时保持未安装状态，不抛异常。"""
        if self._installed:
            return
        if threading.current_thread() is not threading.main_thread():
            logger.debug("非主线程，跳过终止信号处理器")
            return
        loop = asyncio.get_running_loop()
        for signum in TERMINATION_SIGNALS:
            try:
                loop.add_signal_handler(signum, self._on_signal, signum)
            except (NotImplementedError, RuntimeError, ValueError):
                # Windows 的 Proactor 循环、已被别的库占用的循环都走这条分支。
                logger.debug("事件循环不接受信号 %s 的处理器", signum)
                continue
            self._installed.append(signum)
        self._loop = loop if self._installed else None

    def close(self) -> None:
        """摘掉处理器。进程即将退出时也该调用：测试里同一个循环会被复用。"""
        loop = self._loop
        self._loop = None
        installed, self._installed = self._installed, []
        if loop is None:
            return
        for signum in installed:
            try:
                loop.remove_signal_handler(signum)
            except (NotImplementedError, RuntimeError, ValueError):
                continue

    async def wait(self) -> int:
        """等到第一个终止信号，返回它的编号。

        只应在 :attr:`installed` 为真时等待：没装处理器就永远等不到。
        """
        if self._signum is not None:
            return self._signum
        if self._future is None:
            self._future = asyncio.get_running_loop().create_future()
        return await self._future

    def _on_signal(self, signum: int) -> None:
        if self._signum is None:
            self._signum = signum
            logger.info("收到 %s，开始收尾", self.signal_name)
        if self._future is not None and not self._future.done():
            self._future.set_result(signum)


async def shutdown_session(
    session: AgentSession,
    *,
    unsubscribe: Callable[[], None] | None = None,
    drain: Callable[[], Awaitable[None]] | None = None,
    flush: Callable[[], None] | None = None,
) -> None:
    """三种模式共用的收尾序列：取消在跑的 run → 等后台任务 → 退订 → 刷输出。

    ``dispose()`` 自己会 abort 在跑的 run 并等它空闲，那条 ``aborted`` 助手消息就是
    在这里写进会话文件的；跳过它，会话的最后一行就会是"半条 run"。

    退订排在 ``dispose`` **之后**是刻意的：收尾期间产生的 ``message_end`` /
    ``turn_end`` / ``agent_settled`` 正是客户端等的那几条，先退订等于把它们丢掉。
    会话自己在 ``dispose`` 里也会清空监听器，所以这里的退订只对"早就该走"的
    订阅者有意义。

    :param unsubscribe: 解除会话事件订阅。
    :param drain: 模式自己的后台任务（RPC 的 run 任务）收尾。
    :param flush: 输出流刷新。stdout 是协议通道，退出前不刷等于丢记录。
    """
    await session.dispose()
    if drain is not None:
        await drain()
    if unsubscribe is not None:
        unsubscribe()
    if flush is not None:
        flush()


def exit_process(code: int) -> NoReturn:
    """收尾做完之后立刻结束进程，返回码交给调用它的进程管理器。

    只有 RPC 与 REPL 的信号退出用它。两者都阻塞在一个没有取消句柄的读上
    （REPL 停在 ``prompt_toolkit`` 的读键或管道 ``readline``，RPC 停在守护读线程
    的 ``read1``），而且 RPC 那个守护线程还握着 ``sys.stdin`` 的缓冲锁——解释器
    收尾会撞上它并以 ``SIGABRT`` 结束。上游在这里同样是 ``dispose`` 之后
    ``process.exit(143)``。

    刷流出之后再 ``os._exit``：``asyncio.run`` 收尾还要 join 默认线程池，而那个
    线程可能正阻塞着——退出码不能等它。
    """
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
