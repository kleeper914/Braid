"""卡片、状态条与定高容器：为全屏 TUI 提供"小而固定"的显示单元。

这些测试只依赖 braid_tui 的布局不变量：每行可见宽度不超过视口宽度，
帧行数恒定，折叠/展开只改变内容行数。
"""

from __future__ import annotations

from braid_tui import (
    Card,
    Container,
    FakeTerminal,
    FixedHeight,
    Input,
    Renderer,
    Screen,
    StatusBar,
    Text,
    strip_ansi,
    visible_width,
)

# ------------------------------------------------------------------- Card


def test_card_collapsed_is_one_line_with_title_and_summary() -> None:
    card = Card("read notes.txt", lines=["第一行", "第二行"], collapsed=True)
    lines = card.render(40)
    assert len(lines) == 1
    plain = strip_ansi(lines[0])
    assert "read notes.txt" in plain
    assert "第一行" in plain  # 折叠时仍保留首行摘要
    assert visible_width(lines[0]) == 40


def test_card_expanded_shows_borders_and_all_body_lines() -> None:
    card = Card("read notes.txt", lines=["第一行", "第二行"], collapsed=False)
    lines = [strip_ansi(line) for line in card.render(40)]
    assert len(lines) == 4  # 顶边 + 2 行正文 + 底边
    assert "read notes.txt" in lines[0]
    assert lines[0].startswith("╭")
    assert lines[-1].startswith("╰")
    assert "第一行" in lines[1] and "第二行" in lines[2]


def test_card_toggle_changes_line_count() -> None:
    card = Card("t", lines=["a", "b"], collapsed=True)
    assert len(card.render(40)) == 1
    card.toggle()
    assert card.collapsed is False
    assert len(card.render(40)) == 4
    card.toggle()
    assert len(card.render(40)) == 1


def test_card_max_lines_keeps_tail() -> None:
    card = Card("thinking", lines=[], max_lines=3)
    for i in range(10):
        card.append_line(f"行{i}")
    assert card.lines() == ["行7", "行8", "行9"]


def test_card_wide_chars_and_ansi_never_overflow_36_columns() -> None:
    colored = "\x1b[31m中文思考🚀过程\x1b[0m"
    card = Card("思考🎉", lines=[colored, "emoji🚀🚀对齐"], max_lines=5)
    card.toggle()  # 展开
    rendered = card.render(36)
    for line in rendered:
        assert visible_width(line) <= 36
    assert "中文" in strip_ansi("".join(rendered))


# --------------------------------------------------------------- StatusBar


def test_status_bar_pads_and_truncates() -> None:
    bar = StatusBar("模型 A · 上下文 42%")
    lines = bar.render(30)
    assert len(lines) == 1
    assert visible_width(lines[0]) == 30
    assert "42%" in strip_ansi(lines[0])

    bar.set_text("很长" * 40)
    line = bar.render(20)
    assert visible_width(line[0]) == 20
    assert "…" in strip_ansi(line[0])  # 截断带省略号


def test_status_bar_set_text_same_value_is_noop() -> None:
    bar = StatusBar("x")
    first = bar.render(10)
    bar.set_text("x")
    assert bar.render(10) is first


# ------------------------------------------------------------- FixedHeight


def test_fixed_height_pads_and_clips_exactly() -> None:
    inner = Text("a\nb", padding_y=0, padding_x=0)
    view = FixedHeight(inner, height=5)
    assert len(view.render(20)) == 5

    view.set_height(2)
    lines = view.render(20)
    assert len(lines) == 2
    assert "a" in strip_ansi(lines[0])


# ------------------------------------------------------------------- Screen


def build_screen(rows: int = 10, activity_lines: int = 3) -> Screen:
    activity = FixedHeight(Card("活动", lines=["思考中"], collapsed=False), height=activity_lines)
    screen = Screen(
        history=Container([Text("", padding_x=0, padding_y=0)]),
        activity=activity,
        status=StatusBar("状态"),
        input=Input(prompt="> ", focused=True),
    )
    screen.layout(rows=rows)
    return screen


def test_screen_frame_height_equals_terminal_rows() -> None:
    screen = build_screen(rows=10, activity_lines=3)
    lines = screen.render(60)
    assert len(lines) == 10
    # 历史 = 10 - 3(activity) - 1(status) - 1(input) = 5 行
    assert strip_ansi(lines[-1]).startswith("> ")  # 输入恒定在最后一行
    assert "状态" in strip_ansi(lines[-2])


def test_screen_relayout_on_resize_keeps_input_at_bottom() -> None:
    screen = build_screen(rows=10)
    assert len(screen.render(60)) == 10
    screen.layout(rows=14)
    lines = screen.render(60)
    assert len(lines) == 14
    assert strip_ansi(lines[-1]).startswith("> ")


def test_screen_never_overflows_narrow_or_wide() -> None:
    for width in (36, 80):
        screen = build_screen(rows=12, activity_lines=4)
        for line in screen.render(width):
            assert visible_width(line) <= width


def test_screen_input_cursor_marker_is_last_line() -> None:
    screen = build_screen(rows=8)
    lines = screen.render(60)
    assert any("\x1b_pi:c\x07" in line for line in lines)
    assert "\x1b_pi:c\x07" in lines[-1]


def test_screen_overlay_replaces_activity() -> None:
    screen = build_screen(rows=10, activity_lines=3)
    overlay = FixedHeight(Card("选择模型", lines=["● faux/faux-1", "  faux/faux-2"]), height=3)
    screen.set_overlay(overlay)
    lines = [strip_ansi(line) for line in screen.render(60)]
    joined = "\n".join(lines)
    assert "选择模型" in joined
    assert "活动" not in joined
    assert len(lines) == 10
    screen.set_overlay(None)
    assert "活动" in "\n".join(strip_ansi(line) for line in screen.render(60))


# --------------------------------------------------------- Renderer 集成


def test_renderer_full_screen_diff_rewrites_only_changed_line() -> None:
    terminal = FakeTerminal(60, 10)
    renderer = Renderer(terminal)
    screen = build_screen(rows=10)
    first = renderer.render(screen)
    assert "\x1b[2J" in first or first.startswith("\x1b[?2026h")
    terminal.reset_output()

    screen.status.set_text("状态更新")
    delta = renderer.render(screen)
    assert "\x1b[2K" in delta
    assert "状态更新" in delta
    assert len(renderer.frame) == 10
