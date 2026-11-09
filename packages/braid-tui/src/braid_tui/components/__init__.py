"""组件：Container / Text / Loader / Input / ScrollView。

所有组件实现 :class:`braid_tui.renderer.Component` 协议（``render(width) -> list[str]`` +
``invalidate()``）。
"""

from __future__ import annotations

from braid_tui.components.container import Container
from braid_tui.components.input import Input
from braid_tui.components.loader import Loader
from braid_tui.components.scroll_view import ScrollView
from braid_tui.components.text import Text

__all__ = ["Container", "Input", "Loader", "ScrollView", "Text"]
