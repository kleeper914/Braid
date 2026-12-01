"""后台初始化的诊断出口。

启动后台任务时，诊断默认写 stderr。全屏界面接管终端之后，任何直接写 stderr 的
内容都会落在 TUI 画布上；界面绑定显示函数以后，诊断改走记录区，由界面统一重绘。
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Literal, TextIO

__all__ = ["DiagnosticRole", "RuntimeDiagnostics"]

type DiagnosticRole = Literal["muted", "warn", "err"]


class RuntimeDiagnostics:
    """后台任务的诊断出口。

    :param stream: 未绑定界面时的输出流，默认 ``sys.stderr``。
    """

    def __init__(self, *, stream: TextIO | None = None) -> None:
        self._stream = stream
        self._display: Callable[[str, DiagnosticRole], None] | None = None

    def bind(self, display: Callable[[str, DiagnosticRole], None]) -> None:
        """绑定界面显示函数；之后诊断直接进入界面记录。"""
        self._display = display

    def emit(self, text: str, *, role: DiagnosticRole = "warn") -> None:
        """写一条诊断。"""
        if self._display is not None:
            self._display(text, role)
            return
        print(text, file=self._stream if self._stream is not None else sys.stderr)
