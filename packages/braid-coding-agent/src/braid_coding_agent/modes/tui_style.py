"""控件样式：把主题调色板映射成 prompt_toolkit 的样式类。

Rich 渲染出的片段自带 inline 样式，这里只负责控件自身用到的类：输入框边框、
状态栏底色、提示符与浮层标题。内容区的颜色全部来自 :mod:`tui_rich`。
"""

from __future__ import annotations

from prompt_toolkit.styles import Style

from braid_coding_agent.render.theme import Theme

__all__ = ["STYLE_ROLES", "build_style"]

#: 主题里会写进 prompt_toolkit 样式的角色。未知角色由 ``Theme.color`` 就地失败。
STYLE_ROLES: tuple[str, ...] = (
    "fg",
    "muted",
    "accent",
    "user",
    "ok",
    "warn",
    "err",
    "border",
    "sel",
    "panel",
)


def build_style(theme: Theme) -> Style:
    """构造只覆盖控件外观的样式表。"""
    return Style(
        [
            ("", f"fg:{theme.color('fg')}"),
            ("accent", f"fg:{theme.color('accent')}"),
            ("muted", f"fg:{theme.color('muted')}"),
            ("border", f"fg:{theme.color('border')}"),
            ("status", f"fg:{theme.color('muted')} bg:{theme.color('panel')}"),
            ("frame.border", f"fg:{theme.color('border')}"),
            ("frame.label", f"fg:{theme.color('accent')} bold"),
        ]
    )
