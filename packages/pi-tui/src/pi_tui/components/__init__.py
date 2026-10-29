"""组件：Container / Text / Loader / Input / ScrollView。

对应上游 ``pi/packages/tui/src/tui.ts`` 的 ``Container`` 与
``components/{text,loader,input,scroll-view}.ts`` 的最小子集。所有组件实现
:class:`pi_tui.renderer.Component` 协议（``render(width) -> list[str]`` +
``invalidate()``）。
"""

from __future__ import annotations

from pi_tui.components.container import Container
from pi_tui.components.input import Input
from pi_tui.components.loader import Loader
from pi_tui.components.scroll_view import ScrollView
from pi_tui.components.text import Text

__all__ = ["Container", "Input", "Loader", "ScrollView", "Text"]
