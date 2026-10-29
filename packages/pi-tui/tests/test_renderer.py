"""``pi_tui.renderer``：差分渲染契约测试（PLAN S20 的四条契约全在这）。"""

from __future__ import annotations

from pi_tui import (
    Container,
    FakeTerminal,
    Input,
    Loader,
    Renderer,
    ScrollView,
    Text,
    strip_ansi,
    visible_width,
)

SYNC_BEGIN = "\x1b[?2026h"
SYNC_END = "\x1b[?2026l"
CLEAR = "\x1b[2J\x1b[H"


def frame_text(renderer: Renderer) -> list[str]:
    """帧快照 helper：当前逻辑帧剥掉 ANSI 与行尾 pad 后的可见文本。"""
    return [strip_ansi(line).rstrip() for line in renderer.frame]


# ---------------------------------------------------------------- 首帧与幂等


def test_first_frame_is_full_render_wrapped_in_sync() -> None:
    terminal = FakeTerminal(80, 24)
    renderer = Renderer(terminal)
    output = renderer.render(Text("hello", padding_y=0))
    assert output.startswith(SYNC_BEGIN)
    assert output.endswith(SYNC_END)
    assert output.count("\x1b[2K") == 0  # 首帧无需清行
    assert frame_text(renderer) == [" hello"]


def test_second_render_of_same_state_is_empty() -> None:
    """契约 1：帧输出幂等——同状态第二次渲染零输出。"""
    terminal = FakeTerminal(80, 24)
    renderer = Renderer(terminal)
    root = Text("hello")
    renderer.render(root)
    terminal.reset_output()
    assert renderer.render(root) == ""
    assert terminal.output == ""


# ---------------------------------------------------------------- 帧快照


def test_frame_snapshot_80x24_mixed_components() -> None:
    """契约：固定 80x24，一组组件，断言输出行（PLAN S20 测试清单第一条）。"""
    terminal = FakeTerminal(80, 24)
    renderer = Renderer(terminal)
    loader = Loader("正在思考", padding_x=1, padding_y=0)
    body = Text("S20 是差分渲染切片：只重画变化的行。", padding_y=0)
    root = Container([Text("== ppi TUI demo ==", padding_y=0), loader, body])
    renderer.render(root)
    lines = frame_text(renderer)
    # Loader.render 前置一个空行 → 顺序：demo 行、空行、spinner 行、正文行。
    assert lines[0] == " == ppi TUI demo =="
    assert lines[1] == ""
    assert "⠋" in lines[2] and "正在思考" in lines[2]
    assert lines[3] == " S20 是差分渲染切片：只重画变化的行。"


def test_frame_lines_never_exceed_width_with_wide_chars() -> None:
    """契约 3：宽字符/emoji 不破坏列对齐（每行 ≤ 终端宽度）。"""
    terminal = FakeTerminal(20, 10)
    renderer = Renderer(terminal)
    text = Text("中文🎉emoji🚀对齐测试" * 3, padding_x=1, padding_y=0)
    renderer.render(text)
    assert all(visible_width(line) <= 20 for line in renderer.frame)
    joined = "".join(frame_text(renderer))
    assert "中文" in joined and "🎉" in joined


# ---------------------------------------------------------------- 差分路径


def test_single_line_change_rewrites_only_that_line() -> None:
    """Loader 一帧：输出只含该行内容 + 定位/清行序列，不清屏。"""
    terminal = FakeTerminal(80, 24)
    renderer = Renderer(terminal)
    loader = Loader("thinking", padding_x=1, padding_y=0)
    root = Container([Text("header", padding_y=0), loader])
    renderer.render(root)
    terminal.reset_output()

    loader.advance()
    output = renderer.render(root)

    assert output != ""
    assert CLEAR not in output  # 没有全量重绘
    assert output.startswith(SYNC_BEGIN) and output.endswith(SYNC_END)
    assert output.count("\x1b[2K") == 1  # 只清一行
    assert "⠙ thinking" in output
    assert "header" not in strip_ansi(output)  # 头部行未被重写


def test_appended_lines_only_write_new_content() -> None:
    terminal = FakeTerminal(40, 24)
    renderer = Renderer(terminal)
    text = Text("line-1", padding_y=0)
    renderer.render(text)
    terminal.reset_output()

    text.set_text("line-1\nline-2")
    output = renderer.render(text)
    assert CLEAR not in output
    assert "line-2" in output
    assert "line-1" not in strip_ansi(output)  # 旧行不重写


def test_shrink_clears_extra_lines_without_full_redraw() -> None:
    terminal = FakeTerminal(40, 24)
    renderer = Renderer(terminal)
    text = Text("a\nb\nc", padding_y=0)
    renderer.render(text)
    assert len(renderer.frame) == 3
    terminal.reset_output()

    text.set_text("a")
    output = renderer.render(text)
    assert CLEAR not in output
    assert "\x1b[2K" in output
    assert frame_text(renderer) == [" a"]


def test_change_scrolled_off_screen_forces_full_redraw() -> None:
    """变更行已滚出屏幕（差分够不到）→ 全量重绘（上游同款回退）。"""
    terminal = FakeTerminal(20, 4)
    renderer = Renderer(terminal)
    text = Text("1\n2\n3\n4\n5\n6\n7\n8", padding_y=0)
    renderer.render(text)
    terminal.reset_output()

    # 改第 1 行：它已滚出 4 行高的屏幕（屏幕上是 5..8）。
    text.set_text("X\n2\n3\n4\n5\n6\n7\n8")
    output = renderer.render(text)
    assert CLEAR in output
    assert renderer.full_renders >= 2
    assert frame_text(renderer)[0] == " X"


def test_force_full_redraw() -> None:
    terminal = FakeTerminal(80, 24)
    renderer = Renderer(terminal)
    root = Text("stable")
    renderer.render(root)
    terminal.reset_output()
    output = renderer.render(root, force=True)
    assert CLEAR in output
    assert "stable" in output


# ---------------------------------------------------------------- resize


def test_resize_reflows_content() -> None:
    """契约 2：40x10 → 100x30 重排；不丢内容。"""
    terminal = FakeTerminal(40, 10)
    renderer = Renderer(terminal)
    sentence = "the quick brown fox jumps over the lazy dog again and again"
    text = Text(sentence, padding_y=0)
    renderer.render(text)
    narrow_count = len(renderer.frame)

    terminal.resize(100, 30)
    output = renderer.render(text)

    assert CLEAR in output  # 宽度变化必须全量重绘（换行变了）
    assert narrow_count > len(renderer.frame)  # 宽屏行数变少
    joined = " ".join(frame_text(renderer)).replace("  ", " ")
    for word in ("quick", "brown", "lazy"):
        assert word in joined  # 内容不丢
    assert renderer.full_renders >= 2


def test_height_change_forces_full_redraw() -> None:
    terminal = FakeTerminal(80, 24)
    renderer = Renderer(terminal)
    root = Text("x")
    renderer.render(root)
    terminal.resize(80, 10)
    output = renderer.render(root)
    assert CLEAR in output


# ---------------------------------------------------------------- 超宽防御


def test_oversized_line_is_clipped_not_crashed() -> None:
    """失败路径：组件给出超宽行（违反契约）时防御性截断，不抛异常。"""

    class RudeComponent:
        def render(self, width: int) -> list[str]:
            return ["x" * (width + 10)]

        def invalidate(self) -> None:
            return

    terminal = FakeTerminal(10, 4)
    renderer = Renderer(terminal)
    output = renderer.render(RudeComponent())  # type: ignore[arg-type]
    assert output
    assert all(visible_width(line) <= 10 for line in renderer.frame)


# ---------------------------------------------------------------- 光标标记


def test_cursor_marker_positions_hardware_cursor() -> None:
    terminal = FakeTerminal(40, 10)
    renderer = Renderer(terminal)
    inp = Input(prompt="> ", focused=True)
    renderer.render(Container([inp]))

    # Input 空值：marker 在 prompt 之后（列 2）。
    tail = terminal.output
    assert "\x1b[?25h" in tail  # 显示硬件光标
    assert "\x1b[3G" in tail  # 定位到第 3 列（1 起）
    # marker 已从帧里剥离。
    assert "\x1b_pi:c\x07" not in "".join(renderer.frame)

    # 幂等：同状态再渲染，无任何输出（含光标序列）。
    terminal.reset_output()
    assert renderer.render(Container([inp])) == ""
    assert terminal.output == ""


def test_input_typing_moves_cursor_and_diffs_one_line() -> None:
    terminal = FakeTerminal(40, 10)
    renderer = Renderer(terminal)
    inp = Input(prompt="> ", focused=True)
    root = Container([inp])
    renderer.render(root)
    terminal.reset_output()

    inp.handle_input("hi")
    output = renderer.render(root)
    assert CLEAR not in output
    assert "hi" in output
    # 光标跟随到 "> hi" 之后（第 5 列）。
    assert "\x1b[5G" in terminal.output


# ---------------------------------------------------------------- ScrollView


def test_scrollview_scroll_does_not_full_redraw() -> None:
    """契约 4：滚动不触发全量重绘（行数恒定，走纯行 diff）。"""
    terminal = FakeTerminal(20, 10)
    renderer = Renderer(terminal)
    inner = Text("\n".join(f"row-{i:02d}" for i in range(30)), padding_x=0, padding_y=0)
    view = ScrollView(inner, viewport_height=4)
    renderer.render(view)
    full_before = renderer.full_renders
    assert len(renderer.frame) == 4  # 恒定 4 行
    assert frame_text(renderer) == ["row-00", "row-01", "row-02", "row-03"]

    terminal.reset_output()
    view.scroll_by(2)
    output = renderer.render(view)

    assert renderer.full_renders == full_before  # 没有全量重绘
    assert CLEAR not in output
    assert frame_text(renderer) == ["row-02", "row-03", "row-04", "row-05"]
    # 差分：视口整体下移 2 行 → 4 行全部变化，但旧内容（row-00/01）不重写。
    visible = strip_ansi(output)
    assert "row-02" in visible and "row-05" in visible
    assert "row-00" not in visible and "row-01" not in visible
    assert output.count("\x1b[2K") == 4  # 正好清了 4 行，没有多余行


def test_scrollview_follow_end_tracks_growth() -> None:
    terminal = FakeTerminal(20, 10)
    renderer = Renderer(terminal)
    inner = Text("row-00\nrow-01", padding_x=0, padding_y=0)
    view = ScrollView(inner, viewport_height=3, follow_end=True)
    renderer.render(view)
    assert frame_text(renderer)[:2] == ["row-00", "row-01"]

    inner.set_text("row-00\nrow-01\nrow-02\nrow-03")
    renderer.render(view)
    assert frame_text(renderer) == ["row-01", "row-02", "row-03"]


# ---------------------------------------------------------------- 统计口径


def test_diff_output_is_much_smaller_than_full_frame() -> None:
    """差分的意义：流式追加一帧的输出 ≪ 首帧。"""
    terminal = FakeTerminal(60, 24)
    renderer = Renderer(terminal)
    text = Text("", padding_y=0)
    body = "第一行内容，用来撑起一个不算太小的首帧。" * 3
    text.set_text(body)
    first = renderer.render(text)
    assert renderer.render(text) == ""  # 幂等：无变化

    text.set_text(body + "尾部追加的新行。")
    delta = renderer.render(text)
    # 差分的意义：增量帧严格小于全帧输出。
    assert 0 < len(delta) < len(first)
