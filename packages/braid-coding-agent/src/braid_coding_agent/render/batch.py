"""短窗口合并重绘请求。

流式输出、后台任务完成与状态栏更新会在一帧内连续到达。每次都调用
``Application.invalidate`` 会让终端按事件数量重绘，而不是按屏幕刷新能力重绘。
这个批处理器把同一窗口内的请求合并成一次刷新，窗口长度与终端常见刷新率一致。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

__all__ = ["RenderBatcher"]

#: 一次合并窗口。60 帧每秒是终端渲染的常见上限，再短只会增加无效重绘。
DEFAULT_BATCH_SECONDS = 1.0 / 60.0


class RenderBatcher:
    """把短时间内的多次刷新请求合并成一次。

    :param flush: 真正执行刷新的回调，通常是 ``get_app().invalidate``。
    :param delay_s: 合并窗口长度。
    """

    def __init__(
        self,
        flush: Callable[[], None],
        *,
        delay_s: float = DEFAULT_BATCH_SECONDS,
    ) -> None:
        self._flush_callback = flush
        self._delay_s = delay_s
        self._handle: asyncio.TimerHandle | None = None
        self._closed = False

    def request(self) -> None:
        """请求一次刷新；窗口内重复调用只保留第一次。"""
        if self._closed or self._handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 控件树还没接上事件循环时没有可刷新的画面。
            return
        self._handle = loop.call_later(self._delay_s, self._flush)

    def flush_now(self) -> None:
        """跳过剩余窗口立即刷新。退出前需要把最后状态画出来时使用。"""
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        self._flush()

    def close(self) -> None:
        """取消尚未执行的刷新。应用已经退出后不再碰终端。"""
        self._closed = True
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None

    def _flush(self) -> None:
        self._handle = None
        if self._closed:
            return
        self._flush_callback()
