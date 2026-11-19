"""组件：Container / Text / Loader / Input / ScrollView / Card / StatusBar / FixedHeight。

所有组件实现 :class:`braid_tui.renderer.Component` 协议（``render(width) -> list[str]`` +
``invalidate()``）。
"""

from __future__ import annotations

from braid_tui.components.card import Card
from braid_tui.components.container import Container
from braid_tui.components.fixed_height import FixedHeight
from braid_tui.components.input import Input
from braid_tui.components.loader import Loader
from braid_tui.components.scroll_view import ScrollView
from braid_tui.components.status_bar import StatusBar
from braid_tui.components.text import Text

__all__ = [
    "Card",
    "Container",
    "FixedHeight",
    "Input",
    "Loader",
    "ScrollView",
    "StatusBar",
    "Text",
]
