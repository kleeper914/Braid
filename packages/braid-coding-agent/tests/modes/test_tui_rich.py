"""Rich 渲染管线：按块缓存、状态栏宽度自适应与浮层高度一致。"""

from __future__ import annotations

from prompt_toolkit.output import DummyOutput
from tui_helpers import build_tui

from braid_coding_agent.modes.tui_control import RichControl
from braid_coding_agent.modes.tui_model import StatusView
from braid_coding_agent.modes.tui_render import (
    ActivityView,
    PromptView,
    RenderBlock,
    TuiRenderState,
    activity_block,
    format_elapsed,
)
from braid_coding_agent.modes.tui_rich import (
    _block_lines,
    overlay_line_count,
    render_blocks,
)
from braid_coding_agent.render.theme import LIGHT_THEME


def _view() -> StatusView:
    return StatusView(
        model="deepseek/flash",
        context_percent=42.5,
        cost=0.0123,
        tool_count=16,
        permission="accept-edits",
        plan="计划 1/3",
        background=2,
    )


def test_status_bar_keeps_priority_fields_when_narrow() -> None:
    block = RenderBlock(kind="status", view=_view())
    wide = render_blocks((block,), width=100, theme=LIGHT_THEME, color=False)
    narrow = render_blocks((block,), width=36, theme=LIGHT_THEME, color=False)
    wide_text = "".join(part for _, part in wide[0])
    narrow_text = "".join(part for _, part in narrow[0])
    assert "权限 accept-edits" in wide_text
    assert "后台 2" in wide_text
    assert "42.5%" in narrow_text
    assert "权限" not in narrow_text
    assert len(narrow) == 1, "状态栏任何宽度下都只能占一行"


def test_status_bar_truncates_overlong_model() -> None:
    view = StatusView(
        model="provider/" + "x" * 80,
        context_percent=1.0,
        cost=0.0,
        tool_count=0,
        permission="full",
    )
    lines = render_blocks(
        (RenderBlock(kind="status", view=view),), width=30, theme=LIGHT_THEME, color=False
    )
    text = "".join(part for _, part in lines[0])
    assert len(lines) == 1
    assert text.endswith("1.0%")


def test_status_bar_renders_only_the_selected_fields() -> None:
    view = StatusView(
        model="deepseek/flash",
        context_percent=42.5,
        cost=0.0123,
        tool_count=16,
        permission="accept-edits",
        used_tokens=12_300,
        context_remaining=53_000,
        context_window=128_000,
        cache_hit=0.421,
        fields=("model", "used-tokens", "context-remaining", "cache-hit"),
    )

    lines = render_blocks(
        (RenderBlock(kind="status", view=view),), width=100, theme=LIGHT_THEME, color=False
    )
    text = "".join(part for _, part in lines[0])

    assert "已用 12.3k" in text
    assert "剩余 53.0k" in text
    assert "缓存 42.1%" in text
    assert "工具" not in text
    assert "权限" not in text
    assert len(lines) == 1


def test_status_bar_follows_the_configured_field_order() -> None:
    view = StatusView(
        model="deepseek/flash",
        context_percent=42.5,
        cost=0.0123,
        tool_count=16,
        permission="full",
        fields=("cost", "model", "context-used"),
    )

    lines = render_blocks(
        (RenderBlock(kind="status", view=view),), width=100, theme=LIGHT_THEME, color=False
    )
    text = "".join(part for _, part in lines[0])

    assert text.startswith("$0.0123 · deepseek/flash ")
    assert text.endswith("42.5%")


def test_overlay_line_count_matches_rendered_rows() -> None:
    """布局高度取实际渲染行数，浮层不会被截断也不会留白。"""
    from braid_coding_agent.modes.tui_render import overlay_blocks

    state = TuiRenderState(
        prompt=PromptView(
            kind="approval",
            title="权限请求",
            lines=("工具 bash：需要执行命令", "命中规则 bash.default", "目标 echo hi"),
            options=("允许一次", "本会话内允许", "拒绝"),
            hint="Esc 拒绝",
        )
    )
    blocks = overlay_blocks(state)
    for width in (36, 80):
        rendered = render_blocks(blocks, width=width, theme=LIGHT_THEME, color=False)
        assert overlay_line_count(state, width=width, theme=LIGHT_THEME) == len(rendered)


def test_rewind_picker_renders_a_window_around_the_selection() -> None:
    """回退清单超过窗口高度时，选中项居中，标题里写明总轮数。"""
    from braid_coding_agent.modes.tui_render import overlay_blocks

    options = tuple(
        f"{index}. 14:0{index % 10} · 第 {index} 问 · 之后 2 条 · 无快照" for index in range(1, 13)
    )
    state = TuiRenderState(
        overlay="rewind",
        rewind_options=options,
        rewind_capacity=8,
        selection_selected=8,
    )
    blocks = overlay_blocks(state)
    assert len(blocks) == 1
    block = blocks[0]
    assert block.kind == "rewind"
    assert block.label == "回退到哪一轮提问"
    assert len(block.lines) == 8
    assert block.lines[0].startswith("5. ")
    assert block.lines[4].startswith("9. "), "选中项落在窗口中间"
    assert block.selected == 4
    assert "共 12 轮" in block.detail

    rendered = render_blocks(blocks, width=80, theme=LIGHT_THEME, color=False)
    text = "".join(part for line in rendered for _, part in line)
    assert "回退到哪一轮提问" in text
    assert "Enter 确认" in text
    assert "▸" in text
    assert overlay_line_count(state, width=80, theme=LIGHT_THEME) == len(rendered)


def test_block_render_cache_survives_repaint() -> None:
    """同一块在同一宽度下复用渲染结果：按键重绘不应重新跑 Rich。"""
    block = RenderBlock(kind="notice", text="缓存命中")
    render_blocks((block,), width=60, theme=LIGHT_THEME, color=False)
    before = _block_lines.cache_info().misses
    render_blocks((block,), width=60, theme=LIGHT_THEME, color=False)
    assert _block_lines.cache_info().misses == before


def test_rich_control_reuses_lines_for_same_key() -> None:
    calls: list[int] = []

    def source(width: int) -> tuple[object, list[list[tuple[str, str]]]]:
        calls.append(width)
        return (("key", width), [[("", f"w{width}")]])

    control = RichControl(source)
    first = control.create_content(80, 10)
    second = control.create_content(80, 10)
    assert calls == [80, 80], "来源仍会被调用以取得缓存键"
    assert first.get_line(0) is second.get_line(0), "同一键必须复用行对象"


def test_history_control_uses_snapshot_revision_as_cache_key() -> None:
    tui = build_tui(DummyOutput())
    tui.build_application()
    assert tui._history_window is not None
    control = tui._history_window.content
    assert isinstance(control, RichControl)
    first = control.create_content(80, 20)
    tui.model.on_notice("新增一行")
    second = control.create_content(80, 20)
    assert first.line_count != second.line_count


async def test_help_and_status_append_markdown() -> None:
    from braid_coding_agent.modes.tui_model import parse_tui_command

    tui = build_tui(DummyOutput())
    tui.build_application()
    await tui._handle_command(parse_tui_command("/help"))
    await tui._handle_command(parse_tui_command("/status"))
    answers = [entry.text for entry in tui.model.snapshot().transcript if entry.kind == "answer"]
    assert any("| `/models` |" in text for text in answers)
    assert any("| 模型 |" in text for text in answers)


async def test_diff_without_checkpoints_reports_once() -> None:
    from braid_coding_agent.modes.tui_model import parse_tui_command

    tui = build_tui(DummyOutput())
    tui.build_application()
    await tui._handle_command(parse_tui_command("/diff"))
    notices = [entry.text for entry in tui.model.snapshot().transcript if entry.kind == "notice"]
    assert any("检查点未启用" in text for text in notices)


def test_format_elapsed_is_compact() -> None:
    assert format_elapsed(0) == "0s"
    assert format_elapsed(47.9) == "47s"
    assert format_elapsed(247) == "4m 07s"
    assert format_elapsed(3729) == "1h 02m"


def test_activity_line_renders_spinner_stage_and_hint() -> None:
    view = ActivityView(frame="⠹", label="生成回答", elapsed_seconds=12.3)
    lines = render_blocks((activity_block(view),), width=80, theme=LIGHT_THEME, color=False)
    assert len(lines) == 1
    text = "".join(part for _, part in lines[0])
    assert text == "⠹ 生成回答 · 12s · Ctrl+C 中断"


def test_activity_line_keeps_stage_when_narrow() -> None:
    view = ActivityView(frame="⠋", label="执行 bash", elapsed_seconds=125)
    lines = render_blocks((activity_block(view),), width=36, theme=LIGHT_THEME, color=False)
    text = "".join(part for _, part in lines[0])
    assert "执行 bash" in text
    assert "2m 05s" in text
