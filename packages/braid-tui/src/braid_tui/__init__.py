"""braid_tui：差分渲染终端 UI。

本包零第三方依赖，也不依赖 braid-ai / braid-agent / braid-coding-agent：渲染库
必须能被任何层无害引入。
"""

from __future__ import annotations

from typing import Final

from braid_tui.components import (
    Card,
    Container,
    FixedHeight,
    Input,
    Loader,
    ScrollView,
    StatusBar,
    Text,
)
from braid_tui.layout import (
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
from braid_tui.renderer import (
    CURSOR_MARKER,
    Component,
    FakeTerminal,
    Renderer,
    StdoutTerminal,
    Terminal,
)
from braid_tui.screen import Screen

__version__: Final[str] = "0.1.1"

__all__ = [
    "CURSOR_MARKER",
    "SEGMENT_RESET",
    "TAB_WIDTH",
    "Card",
    "Component",
    "Container",
    "FakeTerminal",
    "FixedHeight",
    "Input",
    "Loader",
    "Renderer",
    "Screen",
    "ScrollView",
    "StatusBar",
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
