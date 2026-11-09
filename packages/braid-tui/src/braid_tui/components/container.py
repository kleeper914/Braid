"""纵向堆叠容器。"""

from __future__ import annotations

from braid_tui.renderer import Component

__all__ = ["Container"]


class Container:
    """按注册顺序纵向堆叠子组件，行数组直接拼接。

    ``width`` 原样传给每个子组件。
    """

    def __init__(self, children: list[Component] | None = None) -> None:
        self.children: list[Component] = list(children) if children else []

    def add_child(self, component: Component) -> None:
        self.children.append(component)

    def remove_child(self, component: Component) -> None:
        if component in self.children:
            self.children.remove(component)

    def clear(self) -> None:
        self.children.clear()

    def render(self, width: int) -> list[str]:
        lines: list[str] = []
        for child in self.children:
            lines.extend(child.render(width))
        return lines

    def invalidate(self) -> None:
        for child in self.children:
            child.invalidate()
