"""TUI 的 ``/context`` 与 ``/statusline``：命令处理与状态栏字段切换。"""

from __future__ import annotations

from prompt_toolkit.output import DummyOutput
from tui_helpers import build_tui

from braid_coding_agent.modes.tui import Tui
from braid_coding_agent.modes.tui_model import parse_tui_command
from braid_coding_agent.session.context_breakdown import ContextBreakdown, ContextPart
from braid_coding_agent.statusline import DEFAULT_STATUS_FIELDS


def _answer_text(tui: Tui) -> str:
    return "\n".join(
        entry.text for entry in tui.model.snapshot().transcript if entry.kind == "answer"
    )


async def test_context_command_lists_breakdown_sources() -> None:
    tui = build_tui(DummyOutput())
    tui.build_application()

    await tui._handle_command(parse_tui_command("/context"))

    text = _answer_text(tui)
    assert "系统提示词" in text
    assert "合计" in text
    assert "服务端未归因" in text
    system_row = next(line for line in text.splitlines() if "| 系统提示词 |" in line)
    assert "tokens ·" in system_row
    assert "%" in system_row


def test_breakdown_rows_show_percent_of_context_window() -> None:
    breakdown = ContextBreakdown(
        parts=(
            ContextPart(key="system", label="系统提示词", tokens=200, detail="preamble"),
            ContextPart(key="conversation", label="对话消息", tokens=300, detail="3 条消息"),
        ),
        total_tokens=600,
        estimated_tokens=500,
        residual_tokens=100,
        context_window=4000,
    )

    rows = Tui._breakdown_rows(breakdown)
    values = dict(rows)

    assert values["系统提示词"].startswith("200 tokens · 5.0%")
    assert values["对话消息"].startswith("300 tokens · 7.5%")
    assert values["合计"].startswith("500 tokens · 12.5%")
    assert values["服务端未归因"].startswith("+100 tokens · +2.5%")


def test_breakdown_rows_report_zero_percent_when_window_unknown() -> None:
    breakdown = ContextBreakdown(
        parts=(ContextPart(key="system", label="系统提示词", tokens=200),),
        total_tokens=200,
        estimated_tokens=200,
        residual_tokens=0,
    )

    rows = dict(Tui._breakdown_rows(breakdown))

    assert rows["系统提示词"].startswith("200 tokens · 0.0%")
    assert rows["合计"].startswith("200 tokens · 0.0%")
    assert rows["服务端未归因"].startswith("+0 tokens · 0.0%")


async def test_statusline_command_updates_resets_and_rejects_unknown_fields() -> None:
    tui = build_tui(DummyOutput())
    tui.build_application()

    await tui._handle_command(parse_tui_command("/statusline model,cost"))
    assert tui.model.statusline_fields == ("model", "cost")
    view = tui.model.snapshot().status_view
    assert view is not None
    assert view.fields == ("model", "cost")
    assert view.summary.startswith("faux/faux-1 · $0.0000")

    await tui._handle_command(parse_tui_command("/statusline reset"))
    assert tui.model.statusline_fields == DEFAULT_STATUS_FIELDS
    assert "上下文 " in tui.model.snapshot().status

    await tui._handle_command(parse_tui_command("/statusline unknown"))
    notices = [entry.text for entry in tui.model.snapshot().transcript if entry.kind == "notice"]
    assert any("未知的状态栏字段" in text for text in notices)
