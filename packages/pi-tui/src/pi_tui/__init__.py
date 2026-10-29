"""pi_tui：最小差分渲染终端 UI（S20，方案 A）。

对应上游 ``pi/packages/tui``（约 19.7k 行，Tier C 可选轨道）的最小子集，
不逐行对齐（PLAN §2.4：TUI 层面"不要求一致，允许全部不同"）。目标不是
复刻 Pi 的组件生态，而是把差分渲染的核心机制做成可验证的最小闭环：

- :mod:`pi_tui.layout` —— ANSI 感知的宽度/换行/截断（上游 ``utils.ts``）；
- :mod:`pi_tui.renderer` —— 行 diff + 光标定位 + 同步输出 + resize
  （上游 ``tui.ts`` + ``tui-main-screen.ts`` 的 ``doRender``）；
- :mod:`pi_tui.components` —— Text / Input / Loader / ScrollView / Container。

本包零第三方依赖，也不依赖 pi-ai / pi-agent / pi-coding-agent：渲染库
必须能被任何层无害引入（上游 pi-tui 同样独立于 coding-agent 发布）。
"""

from __future__ import annotations

from typing import Final

from pi_tui.components import Container, Input, Loader, ScrollView, Text
from pi_tui.layout import (
    SEGMENT_RESET,
    TAB_WIDTH,
    ansi_code_length,
    char_width,
    pad_to_width,
    slice_by_column,
    strip_ansi,
    truncate_to_width,
    visible_width,
    wrap_text,
)
from pi_tui.renderer import (
    CURSOR_MARKER,
    Component,
    FakeTerminal,
    Renderer,
    StdoutTerminal,
    Terminal,
)

__version__: Final[str] = "0.1.0"

__all__ = [
    "CURSOR_MARKER",
    "SEGMENT_RESET",
    "TAB_WIDTH",
    "Component",
    "Container",
    "FakeTerminal",
    "Input",
    "Loader",
    "Renderer",
    "ScrollView",
    "StdoutTerminal",
    "Terminal",
    "Text",
    "__version__",
    "ansi_code_length",
    "char_width",
    "pad_to_width",
    "slice_by_column",
    "strip_ansi",
    "truncate_to_width",
    "visible_width",
    "wrap_text",
]
