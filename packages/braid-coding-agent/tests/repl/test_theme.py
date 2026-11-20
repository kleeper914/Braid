"""界面主题：配色解析、truecolor 序列、按显示宽度补齐与进度条。"""

from __future__ import annotations

import pytest

from braid_coding_agent.render.theme import (
    DARK_THEME,
    LIGHT_THEME,
    THEME_NAMES,
    detect_theme,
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


def test_theme_names_include_auto() -> None:
    assert THEME_NAMES == ("auto", "light", "dark")


def test_auto_uses_the_dark_palette_for_a_dark_background() -> None:
    # OSC 11 返回 rgb:1f1f/1f1f/2828（截图里的 #1f1f28）。
    assert resolve_theme("auto", env={}, probe=lambda: "rgb:1f1f/1f1f/2828") is DARK_THEME


def test_auto_uses_the_light_palette_for_a_light_background() -> None:
    assert resolve_theme("auto", env={}, probe=lambda: "rgb:f7f7/f7f7/fafa") is LIGHT_THEME


def test_auto_falls_back_to_dark_without_a_probe_reply() -> None:
    # 无法探测时深色优先：开发终端以深色为主，且浅色主题在深色背景上几乎不可读。
    assert resolve_theme("auto", env={}, probe=lambda: None) is DARK_THEME


def test_auto_honors_explicit_braid_theme_env() -> None:
    assert resolve_theme("auto", env={"BRAID_THEME": "light"}, probe=lambda: None) is LIGHT_THEME
    assert resolve_theme("auto", env={"BRAID_THEME": "dark"}, probe=lambda: None) is DARK_THEME


def test_explicit_theme_never_probes() -> None:
    def fail() -> str:
        raise AssertionError("显式主题不该查询终端")

    assert resolve_theme("dark", env={"BRAID_THEME": "light"}, probe=fail) is DARK_THEME


def test_no_color_env_does_not_change_an_explicit_theme() -> None:
    assert resolve_theme("light", env={"NO_COLOR": "1"}, probe=lambda: None) is LIGHT_THEME


def test_detect_theme_accepts_hex_probe_reply() -> None:
    assert detect_theme(env={}, probe=lambda: "#16181d") is DARK_THEME
    assert detect_theme(env={}, probe=lambda: "#f7f8fa") is LIGHT_THEME


def test_detect_theme_ignores_malformed_probe_reply() -> None:
    for reply in ("", "bogus", "rgb:zzzz/0000/0000", "\x1b]11;?\x07"):
        assert detect_theme(env={}, probe=lambda reply=reply: reply) is DARK_THEME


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
