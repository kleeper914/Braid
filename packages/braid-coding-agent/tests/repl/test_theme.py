"""界面主题：配色解析、truecolor 序列、按显示宽度补齐与进度条。"""

from __future__ import annotations

import pytest

from braid_coding_agent.render.theme import (
    DARK_THEME,
    LIGHT_THEME,
    display_width,
    pad_to_width,
    paint,
    progress_bar,
    resolve_theme,
)


def test_resolve_theme_returns_the_named_theme() -> None:
    assert resolve_theme("light") is LIGHT_THEME
    assert resolve_theme("dark") is DARK_THEME


def test_unknown_theme_fails_at_lookup() -> None:
    with pytest.raises(KeyError):
        resolve_theme("solarized")


def test_light_and_dark_palettes_differ() -> None:
    assert LIGHT_THEME.color("bg") != DARK_THEME.color("bg")
    assert LIGHT_THEME.color("fg") != DARK_THEME.color("fg")


def test_paint_uses_truecolor_and_resets() -> None:
    painted = paint("你好", "accent", LIGHT_THEME)
    assert painted.startswith("\x1b[38;2;")
    assert painted.endswith("\x1b[0m")
    assert "你好" in painted


def test_paint_bold_adds_the_bold_sequence() -> None:
    assert paint("x", "fg", DARK_THEME, bold=True).startswith("\x1b[1m\x1b[38;2;")


def test_display_width_counts_cjk_columns() -> None:
    assert display_width("abc") == 3
    assert display_width("你好") == 4


def test_pad_to_width_uses_display_columns() -> None:
    padded = pad_to_width("/compact [要求]", 26)
    assert padded.startswith("/compact [要求]")
    assert display_width(padded) == 26


def test_pad_to_width_keeps_text_longer_than_the_column() -> None:
    assert pad_to_width("/permissions [子命令]", 10) == "/permissions [子命令]"


def test_progress_bar_fills_by_percentage() -> None:
    assert len(progress_bar(50, 20)) == 20
    assert progress_bar(50, 20) == "█" * 10 + "░" * 10
    assert progress_bar(100, 20) == "█" * 20
