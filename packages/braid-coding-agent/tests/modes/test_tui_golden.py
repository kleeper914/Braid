"""Rich 渲染层的 golden 帧与结构断言。

渲染是纯函数：给固定快照、终端宽度与主题，返回带样式的片段行。测试直接断言
可见文本与样式，不碰终端，也不产生控制字节。固定帧放在 tests/modes/golden/。
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from braid_ai import Model, ModelCost
from braid_coding_agent.modes.tui_model import (
    CompletionItem,
    PlanView,
    StatusView,
    TranscriptEntry,
    TuiSnapshot,
)
from braid_coding_agent.modes.tui_render import (
    PromptView,
    RenderBlock,
    TuiRenderState,
    overlay_blocks,
)
from braid_coding_agent.modes.tui_rich import (
    completion_fragments,
    render_blocks,
    render_snapshot,
    to_formatted_text,
)
from braid_coding_agent.modes.tui_style import build_style
from braid_coding_agent.render.theme import LIGHT_THEME

GOLDEN_DIR = Path(__file__).parent / "golden"


def _model() -> Model:
    return Model(
        id="flash",
        name="flash",
        api="deepseek",
        provider="deepseek",
        base_url="https://api.deepseek.com/v1",
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=64_000,
        max_tokens=2048,
    )


def fixed_snapshot() -> TuiSnapshot:
    """固定输入：中文、emoji、Markdown、计划、思考与工具。"""
    return TuiSnapshot(
        transcript=(
            TranscriptEntry("user", "请重构 TUI 🎯 与中文显示"),
            TranscriptEntry("thinking", "先看清事件流与渲染层的边界\n再确认滚动位置由谁维护"),
            TranscriptEntry("tool", "read a.txt", detail="a"),
            TranscriptEntry("result", "12ms · 本文", detail="a", level="ok"),
            TranscriptEntry(
                "answer",
                "# 结论\n\n回答里可以有 **加粗**、`行内代码` 与列表：\n\n- 第一条\n- 第二条",
            ),
            TranscriptEntry("notice", "上下文接近上限：已用 60/64 tokens", level="warn"),
        ),
        plan=PlanView(
            revision=3,
            total=3,
            completed=1,
            lines=("[x] 分析", "[>] 实现", "[ ] 验证"),
        ),
        status="deepseek/flash · 上下文 12.5% · $0.0012 · 工具 2 · 权限 full",
        status_view=StatusView(
            model="deepseek/flash",
            context_percent=12.5,
            cost=0.0012,
            tool_count=2,
            permission="full",
        ),
        revision=7,
    )


def _frame(snapshot: TuiSnapshot, width: int) -> list[str]:
    state = TuiRenderState(
        color=False,
        banner=("braid 0.1.0 · deepseek/flash", "/virtual/workspace", "/help 查看命令"),
    )
    lines = render_snapshot(snapshot, state, width=width, theme=LIGHT_THEME)
    return ["".join(text for _, text in line).rstrip() for line in lines]


@pytest.mark.parametrize("width", [80, 36])
def test_golden_frame_matches(width: int) -> None:
    text = "\n".join(_frame(fixed_snapshot(), width))
    expected = (GOLDEN_DIR / f"tui_frame_{width}.txt").read_text(encoding="utf-8")
    assert text == expected.rstrip("\n")


@pytest.mark.parametrize("width", [80, 36])
def test_golden_frame_has_no_ansi_control_bytes(width: int) -> None:
    state = TuiRenderState(color=False, banner=("braid 0.1.0",))
    fragments = to_formatted_text(fixed_snapshot(), state, width=width, theme=LIGHT_THEME)
    for style, text, *_ in fragments:
        assert "\x1b" not in text
        assert "\r" not in text
        assert (
            style == ""
            or "fg:" in style
            or "bg:" in style
            or style.split()[0]
            in {
                "bold",
                "dim",
                "italic",
                "underline",
                "strike",
                "reverse",
                "blink",
            }
        )


def test_style_maps_theme_roles() -> None:
    style = build_style(LIGHT_THEME)
    assert style is not None
    pyproject = Path(__file__).parents[2] / "pyproject.toml"
    rules = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    dependencies = " ".join(rules["project"]["dependencies"])
    assert "prompt-toolkit" in dependencies
    assert "rich" in dependencies


def test_markdown_answer_is_rendered_not_shown_as_source() -> None:
    lines = _frame(fixed_snapshot(), 80)
    text = "\n".join(lines)
    assert "结论" in text
    assert "# 结论" not in text, "标题标记应被 Markdown 渲染消费"
    assert "**加粗**" not in text
    assert " • 第一条" in text


def test_streaming_answer_renders_as_plain_text() -> None:
    """流式阶段不做 Markdown 重排，避免未闭合语法导致抖动。"""
    snapshot = TuiSnapshot(
        transcript=(TranscriptEntry("answer", "**未完成"),),
        streaming_answer="**未完成",
        revision=1,
    )
    text = "\n".join(_frame(snapshot, 60))
    assert "**未完成" in text


def test_plan_block_shows_progress_and_steps() -> None:
    snapshot = fixed_snapshot()
    text = "\n".join(_frame(snapshot, 80))
    assert "▤ 计划 1/3 · v3" in text
    assert "✓ 分析" in text
    assert "▸ 实现" in text
    assert "· 验证" in text


def test_plan_mode_panel_shows_the_document() -> None:
    """规划模式的面板标题是"规划"，正文在步骤表之前完整显示。"""
    snapshot = TuiSnapshot(
        plan=PlanView(
            revision=1,
            total=0,
            completed=0,
            lines=(),
            document=("# 实施计划", "", "1. 读 mcp 模块"),
            document_revision=1,
            mode="规划中",
        ),
        revision=1,
    )

    text = "\n".join(_frame(snapshot, 80))

    assert "▤ 规划 · 规划中" in text
    assert "# 实施计划" in text
    assert "1. 读 mcp 模块" in text


def test_status_bar_stays_single_line_at_narrow_width() -> None:
    lines = _frame(fixed_snapshot(), 36)
    status = lines[-1]
    assert status.startswith("deepseek/flash")
    assert "12.5%" in status
    assert "\n" not in status
    assert "deepseek/flash · 上下文" not in status, "窄终端应换用结构化字段而不是整串文本"


def test_completion_overlay_is_rendered() -> None:
    state = TuiRenderState(
        completion=(
            CompletionItem("models", "/models", "查看模型目录与当前选中项"),
            CompletionItem("model", "/model [provider/id]", "查看或切换模型"),
        ),
        completion_selected=1,
    )
    fragments = completion_fragments(state)
    text = "".join(fragment[1] for fragment in fragments)
    assert "命令补全" in text
    assert "▸ /model [provider/id]" in text


def test_prompt_overlay_takes_priority_over_completion() -> None:
    prompt = PromptView(
        kind="approval",
        title="权限请求",
        lines=("工具 bash：执行命令",),
        options=("允许一次", "本会话内允许", "拒绝"),
        hint="Esc 拒绝",
    )
    state = TuiRenderState(
        overlay="models",
        completion=(CompletionItem("help", "/help", "列出命令"),),
        prompt=prompt,
        model_options=("faux/faux-1",),
    )
    blocks = overlay_blocks(state)
    assert [block.kind for block in blocks] == ["prompt"]
    lines = render_blocks(blocks, width=60, theme=LIGHT_THEME, color=False)
    text = "".join(part for line in lines for _, part in line)
    assert "权限请求" in text
    assert "允许一次" in text


def test_transcript_uses_claude_code_markers_and_no_ansi() -> None:
    """会话记录用 ❯ / ✻ / ● / ⎿ 标记角色，且绝不把 ANSI 塞进文本片段。"""
    from braid_coding_agent.modes.tui_render import transcript_blocks

    snapshot = TuiSnapshot(
        transcript=(
            TranscriptEntry("user", "读文件"),
            TranscriptEntry("thinking", "分析用户意图"),
            TranscriptEntry("tool", "read notes.txt", detail="c1"),
            TranscriptEntry("result", "64B · read notes.txt", detail="c1"),
            TranscriptEntry("answer", "文件是空的"),
        )
    )
    lines = render_blocks(transcript_blocks(snapshot), width=80, theme=LIGHT_THEME, color=False)
    text = "\n".join("".join(part for _, part in line) for line in lines)
    assert "❯ 读文件" in text
    assert "✻ 思考" in text
    assert "分析用户意图" in text
    assert "● read notes.txt" in text
    assert "⎿ 64B" in text
    assert "文件是空的" in text
    assert all("\x1b" not in part for line in lines for _, part in line)


def test_diff_block_is_highlighted_with_colors() -> None:
    patch = "--- a/x.py\n+++ b/x.py\n@@ -1 +1 @@\n-old\n+new"
    block = RenderBlock(kind="diff", text=patch, detail="1 个文件：x.py")
    lines = render_blocks((block,), width=60, theme=LIGHT_THEME, color=True)
    text = "\n".join("".join(part for _, part in line) for line in lines)
    assert "-old" in text
    assert "+new" in text
    styles = {style for line in lines for style, _ in line if style}
    assert any("fg:" in style for style in styles), "Diff 应有语法着色"


def test_transcript_takes_precedence_over_static_history() -> None:
    """只渲染 transcript；旧的历史行与活动卡片不再重复展示。"""
    snapshot = TuiSnapshot(
        history_lines=("旧历史",),
        transcript=(TranscriptEntry("answer", "新回答"),),
    )
    text = "\n".join(_frame(snapshot, 80))
    assert "新回答" in text
    assert "旧历史" not in text


def _thinking_snapshot(expanded: bool) -> TuiSnapshot:
    long_thinking = "\n".join(f"思考第 {index} 行" for index in range(6))
    return TuiSnapshot(
        transcript=(TranscriptEntry("thinking", long_thinking),),
        thinking_expanded=expanded,
        revision=1,
    )


def test_thinking_card_collapses_to_tail_with_expand_hint() -> None:
    """折叠时只显示末尾三行，并提示还有多少内容。"""
    text = "\n".join(_frame(_thinking_snapshot(False), 80))
    assert "✻ 思考" in text
    assert "思考第 5 行" in text
    assert "思考第 4 行" in text
    assert "思考第 3 行" in text
    assert "思考第 0 行" not in text
    assert "Ctrl+T 展开全文（6 行）" in text


def test_thinking_card_expands_to_full_text() -> None:
    text = "\n".join(_frame(_thinking_snapshot(True), 80))
    assert "思考第 0 行" in text
    assert "思考第 5 行" in text
    assert "Ctrl+T 收起" in text


def test_thinking_toggle_changes_block_state() -> None:
    from braid_coding_agent.modes.tui_render import transcript_blocks

    collapsed = [
        block for block in transcript_blocks(_thinking_snapshot(False)) if block.kind == "thinking"
    ]
    assert collapsed[0].state == "collapsed"
    expanded = [
        block for block in transcript_blocks(_thinking_snapshot(True)) if block.kind == "thinking"
    ]
    assert expanded[0].state == "expanded"
