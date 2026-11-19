"""组件层测试：Text / Loader / Input / ScrollView / Container。"""

from __future__ import annotations

from braid_tui import Container, Input, Loader, ScrollView, Text, strip_ansi

# ---------------------------------------------------------------- Text


def test_text_empty_or_blank_renders_nothing() -> None:
    assert Text("").render(80) == []
    assert Text("   \n\t ").render(80) == []


def test_text_padding_and_pad_to_width() -> None:
    lines = Text("hi", padding_x=2, padding_y=1).render(20)
    assert len(lines) == 3  # 上下各 1 行 padding
    assert lines[0] == " " * 20
    assert lines[1] == " " * 2 + "hi" + " " * 16


def test_text_padding_shrinks_on_narrow_terminal() -> None:
    # padding_x=4 但宽度 5 → 收缩到 2；内容宽只剩 1 列 → 逐字换行（内容优先）。
    lines = Text("abcde", padding_x=4, padding_y=0).render(5)
    assert len(lines) == 5
    assert strip_ansi(lines[0]).strip() == "a"


def test_text_cache_hit_and_invalidate() -> None:
    text = Text("a", padding_y=0)
    first = text.render(10)
    second = text.render(10)
    assert first is second  # 缓存命中：同对象
    text.set_text("b")
    third = text.render(10)
    assert third is not first
    assert strip_ansi(third[0]).strip() == "b"


def test_text_set_text_same_value_keeps_cache() -> None:
    text = Text("a", padding_y=0)
    first = text.render(10)
    text.set_text("a")  # 内容未变，缓存仍有效
    assert text.render(10) is first


# ---------------------------------------------------------------- Loader


def test_loader_advances_frames_and_wraps() -> None:
    loader = Loader("working", padding_x=0, padding_y=0)
    first = loader.render(20)
    assert first[0] == ""  # Loader 上方的空行
    assert "⠋ working" in first[1]
    loader.advance()
    assert "⠙ working" in loader.render(20)[1]


def test_loader_set_message_updates_text() -> None:
    loader = Loader("a", padding_x=0, padding_y=0)
    loader.set_message("b")
    assert "b" in strip_ansi(loader.render(20)[1])
    loader.set_message("b")  # 同值不再变化


def test_loader_custom_frames() -> None:
    loader = Loader("x", frames=(".", "-"), padding_x=0, padding_y=0)
    assert "." in loader.render(10)[1]
    loader.advance()
    assert "-" in loader.render(10)[1]
    loader.advance()
    assert "." in loader.render(10)[1]  # 循环


def test_loader_invalidate_rebuilds_text() -> None:
    loader = Loader("msg", padding_x=0, padding_y=0)
    loader.invalidate()
    assert "⠋ msg" in strip_ansi(loader.render(20)[1])


# ---------------------------------------------------------------- Input


def test_input_typing_insertion_and_submission() -> None:
    submitted: list[str] = []
    inp = Input(focused=True)
    inp.on_submit = submitted.append
    for ch in "hello":
        inp.handle_input(ch)
    assert inp.value == "hello"
    assert inp.cursor == 5
    inp.handle_input("\r")
    assert submitted == ["hello"]


def test_input_set_value_with_explicit_cursor() -> None:
    inp = Input()
    inp.set_value("abcdef", cursor=3)
    assert inp.value == "abcdef"
    assert inp.cursor == 3
    # 越界钳制
    inp.set_value("xy", cursor=99)
    assert inp.cursor == 2
    inp.set_value("xy", cursor=-5)
    assert inp.cursor == 0
    # 不给 cursor 时保持旧语义：钳到新长度，不主动移到末尾
    inp.set_value("abcd", cursor=3)
    inp.set_value("x")
    assert inp.cursor == 1


def test_input_replace_before_cursor_moves_cursor_to_insert_end() -> None:
    """补全语义：先删光标前 n 个字符再插入，光标落在插入文本末尾。"""
    inp = Input(focused=True)
    inp.set_value("/mod", cursor=4)
    inp.replace_before_cursor(3, "model")
    assert inp.value == "/model"
    assert inp.cursor == 6  # 末尾，而不是旧的 4

    line = inp.render(20)[0]
    # marker 紧跟在 "/model" 之后（去掉 padding 后应以它收尾）
    from braid_tui import strip_ansi

    assert strip_ansi(line).rstrip().endswith("/model")


def test_input_replace_before_cursor_clamps_count() -> None:
    inp = Input()
    inp.set_value("/m", cursor=2)
    inp.replace_before_cursor(99, "models")  # 只删光标前的 2 个字符
    assert inp.value == "models"
    assert inp.cursor == 6


def test_input_backspace_and_delete() -> None:
    inp = Input()
    inp.set_value("abc")
    inp._cursor = 2  # 中间：ab|c
    inp.handle_input("\x7f")  # 退格删 b
    assert inp.value == "ac"
    inp.handle_input("\x1b[3~")  # 前向删 c
    assert inp.value == "a"


def test_input_cursor_movement() -> None:
    inp = Input()
    inp.set_value("abcd")
    inp.handle_input("\x1b[H")
    assert inp.cursor == 0
    inp.handle_input("\x1b[C")
    inp.handle_input("\x1b[C")
    assert inp.cursor == 2
    inp.handle_input("\x1b[D")
    assert inp.cursor == 1
    inp.handle_input("\x1b[F")
    assert inp.cursor == 4
    # 越界移动被钳制。
    inp.handle_input("\x1b[C")
    assert inp.cursor == 4


def test_input_escape_callback() -> None:
    escapes: list[bool] = []
    inp = Input()
    inp.on_escape = lambda: escapes.append(True)
    inp.handle_input("\x1b")
    assert escapes == [True]


def test_input_renders_placeholder_when_empty() -> None:
    lines = Input(placeholder="type here", focused=False).render(30)
    assert len(lines) == 1
    assert "type here" in strip_ansi(lines[0])
    assert "\x1b[90m" in lines[0]  # placeholder 暗色


def test_input_cursor_marker_only_when_focused() -> None:
    focused = Input(prompt="> ", focused=True)
    line = focused.render(40)[0]
    assert "\x1b_pi:c\x07" in line
    blurred = Input(prompt="> ", focused=False)
    blurred.set_value("x")
    assert "\x1b_pi:c\x07" not in blurred.render(40)[0]


def test_input_horizontal_scroll_keeps_cursor_visible() -> None:
    inp = Input(prompt="", focused=True)
    inp.set_value("abcdefghij" * 5)  # 50 列 > 20 列视口
    line = inp.render(20)[0]
    # 光标（在尾部，第 50 列）必须可见 → 窗口右对齐。
    visible = strip_ansi(line)
    assert "j" in visible
    # 渲染行宽度不超视口。
    from braid_tui import visible_width

    assert visible_width(line) <= 20


def test_input_scrolled_input_still_edits_correctly() -> None:
    """滚动只是显示问题：编辑操作的 codepoint 索引不受影响。"""
    inp = Input(prompt="", focused=True)
    inp.set_value("x" * 30)
    inp.handle_input("\x1b[F")  # 光标移到末尾
    inp.handle_input("Z")  # 在末尾插入
    assert inp.value == "x" * 30 + "Z"
    line = inp.render(10)[0]
    assert "Z" in strip_ansi(line)


# ---------------------------------------------------------------- ScrollView


def test_scrollview_constant_row_count_and_padding() -> None:
    inner = Text("a", padding_x=0, padding_y=0)
    view = ScrollView(inner, viewport_height=5)
    lines = view.render(20)
    assert len(lines) == 5  # 内容只有 1 行，其余补空
    assert lines[0] and lines[1] == ""


def test_scrollview_clamps_and_reports() -> None:
    inner = Text("\n".join(str(i) for i in range(10)), padding_x=0, padding_y=0)
    view = ScrollView(inner, viewport_height=3)
    view.render(20)  # 先渲染一次才知道内容高度
    assert view.scroll_by(100) == 7  # 10 - 3 = 7
    assert view.scroll_top == 7
    assert view.scroll_by(-100) == -7
    assert view.scroll_top == 0
    view.scroll_to(4)
    assert view.scroll_top == 4


def test_scrollview_content_height_property() -> None:
    inner = Text("a\nb\nc", padding_x=0, padding_y=0)
    view = ScrollView(inner, viewport_height=2)
    view.render(10)
    assert view.content_height == 3


def test_scrollview_child_invalidate() -> None:
    inner = Text("a", padding_x=0, padding_y=0)
    view = ScrollView(inner, viewport_height=2)
    first = view.render(10)
    inner.set_text("b")
    view.invalidate()
    assert view.render(10)[0] != first[0]


# ---------------------------------------------------------------- Container


def test_container_stacks_children() -> None:
    root = Container([Text("one", padding_y=0), Text("two", padding_y=0)])
    lines = [strip_ansi(line).strip() for line in root.render(20)]
    assert lines == ["one", "two"]


def test_container_add_remove_clear_invalidate() -> None:
    root = Container()
    text = Text("x", padding_y=0)
    root.add_child(text)
    assert len(root.render(10)) == 1
    root.remove_child(text)
    assert root.render(10) == []
    root.add_child(text)
    root.invalidate()
    root.clear()
    assert root.render(10) == []
