"""S44 TUI 视图模型：事件 → 稳定帧的状态归约，以及输入键位、配置。

这些测试不碰真实终端：FakeTerminal + 脚本事件就能验证布局、思考卡滚动、
工具卡独立、计划实时同步、宽窄终端不越界这些确定性行为。
"""

from __future__ import annotations

from dataclasses import fields

import pytest

from braid_ai import Model, ModelCost
from braid_coding_agent.modes.tui_model import (
    TuiKeyMap,
    TuiModel,
    TuiSnapshot,
    command_completions,
    parse_tui_command,
)
from braid_coding_agent.render.theme import LIGHT_THEME
from braid_coding_agent.session.plan import PlanState, PlanStep

CWD = "/virtual/workspace"


def model() -> Model:
    return Model(
        id="faux-1",
        name="faux-1",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
    )


def make_model() -> TuiModel:
    return TuiModel(model=model(), theme=LIGHT_THEME, color=False, permission_mode="full")


# ------------------------------------------------------------------- 配置


def test_keymap_defaults_and_override() -> None:
    km = TuiKeyMap()
    assert km.cancel == "\x03"
    assert km.scroll_up == "\x1b[A"
    custom = TuiKeyMap(cancel="q", expand_tool="f")
    assert custom.cancel == "q"
    assert custom.expand_tool == "f"
    assert custom.scroll_up == "\x1b[A"  # 未覆盖项保留默认


def test_no_default_binding_is_a_printable_character() -> None:
    """字母键必须留给输入框：任何单字符可打印键被绑成快捷键都会吞掉输入。"""
    keymap = TuiKeyMap()
    for field_info in fields(keymap):
        value = getattr(keymap, field_info.name)
        if len(value) == 1:
            assert not value.isprintable(), f"可打印键 {value!r} 不应是默认快捷键"


# ------------------------------------------------------------------- 命令


@pytest.mark.parametrize(
    ("text", "name", "args"),
    [
        ("/models", "models", ""),
        ("/sessions", "sessions", ""),
        ("/diff", "diff", ""),
        ("/model faux/faux-1", "model", "faux/faux-1"),
        ("/model", "model", ""),
        ("/help", "help", ""),
    ],
)
def test_parse_tui_command(text: str, name: str, args: str) -> None:
    cmd = parse_tui_command(text)
    assert cmd is not None
    assert cmd.name == name
    assert cmd.args == args


def test_parse_tui_command_ignores_plain_text() -> None:
    assert parse_tui_command("你好") is None
    assert parse_tui_command("路径里有 /models 的文字") is None


# ------------------------------------------------------------------- 补全


def test_command_completions_filters_by_prefix() -> None:
    all_items = command_completions("/")
    assert len(all_items) >= 10
    assert all("/" in item.usage for item in all_items)

    models = command_completions("/mod")
    names = [item.name for item in models]
    assert "model" in names and "models" in names
    assert "help" not in names

    # 大小写不敏感
    assert [item.name for item in command_completions("/MODE")] == names


def test_command_completions_only_for_leading_slash_token() -> None:
    assert command_completions("你好") == ()
    assert command_completions("路径里有 /models") == ()
    assert command_completions("/model faux/faux-1") == ()  # 已带参数
    assert command_completions("/not-a-command") == ()


def test_completion_item_carries_usage_hint() -> None:
    models = {item.name: item for item in command_completions("/")}
    assert models["models"].usage == "/models"
    assert models["model"].usage == "/model [provider/id]"
    assert "模型" in models["models"].summary


# ------------------------------------------------------------- 思考滚动卡


def test_thinking_card_rolls_keep_small_tail() -> None:
    m = make_model()
    for i in range(12):
        m.on_thinking(f"思考片段{i}\n")
    m.on_thinking_end()
    snapshot = m.snapshot()
    activity = snapshot.thinking
    assert activity is not None
    # 最多保留若干行，早期内容被滚动掉。
    assert len(activity.lines) <= snapshot.thinking_max_lines
    assert any("思考片段11" in line for line in activity.lines)
    assert not any("思考片段0" in line for line in activity.lines)


def test_thinking_card_starts_on_first_delta() -> None:
    m = make_model()
    assert m.snapshot().thinking is None
    m.on_thinking("第一个片段")
    assert m.snapshot().thinking is not None


# ------------------------------------------------------------- 工具卡独立


def test_concurrent_tools_have_independent_cards() -> None:
    m = make_model()
    m.on_tool_start("call_a", "read", {"path": "a.txt"})
    m.on_tool_start("call_b", "bash", {"command": "ls"})
    m.on_tool_end("call_a", duration_ms=12, size="1.2KB", output_path=None)
    # b 仍在运行：a 的结束不得覆盖 b 的状态。
    cards = m.snapshot().tool_cards
    by_id = {card.call_id: card for card in cards}
    assert by_id["call_a"].status == "done"
    assert by_id["call_a"].duration_ms == 12
    assert by_id["call_b"].status == "running"
    assert by_id["call_b"].label.startswith("bash")


def test_tool_card_expands_show_path_and_result() -> None:
    m = make_model()
    m.on_tool_start("c1", "bash", {"command": "pytest"})
    m.on_tool_end("c1", duration_ms=30, size="2KB", output_path="/logs/braid-bash-1.log")
    m.toggle_tool("c1")
    card = next(c for c in m.snapshot().tool_cards if c.call_id == "c1")
    assert card.expanded is True
    assert "/logs/braid-bash-1.log" in card.detail
    m.toggle_tool("c1")
    card = next(c for c in m.snapshot().tool_cards if c.call_id == "c1")
    assert card.expanded is False


# ------------------------------------------------------------------- 计划


def test_plan_updates_sync_completion_in_real_time() -> None:
    m = make_model()
    state1 = PlanState(
        steps=(
            PlanStep(step="读文件", status="completed"),
            PlanStep(step="改代码", status="in_progress"),
            PlanStep(step="跑测试", status="pending"),
        ),
        revision=1,
    )
    m.on_plan(state1)
    first = m.snapshot().plan
    assert first is not None
    assert first.total == 3 and first.completed == 1
    assert "[x]" in first.lines[0] and "[>]" in first.lines[1]

    state2 = PlanState(
        steps=(
            PlanStep(step="读文件", status="completed"),
            PlanStep(step="改代码", status="completed"),
            PlanStep(step="跑测试", status="in_progress"),
        ),
        revision=2,
    )
    m.on_plan(state2)
    second = m.snapshot().plan
    assert second is not None
    assert second.revision == 2 and second.completed == 2
    assert "[>]" in second.lines[2]


def test_plan_empty_clears_panel() -> None:
    m = make_model()
    m.on_plan(PlanState(steps=(PlanStep(step="x", status="pending"),), revision=1))
    assert m.snapshot().plan is not None
    m.on_plan(PlanState())
    assert m.snapshot().plan is None


# ------------------------------------------------------------- 状态栏文本


def test_status_line_contains_required_fields() -> None:
    m = make_model()
    m.on_model_changed(model())
    m.on_context(percent=42.5, cost=0.0123, tool_count=16, background=2)
    m.on_plan(PlanState(steps=(PlanStep(step="x", status="completed"),), revision=1))
    text = m.snapshot().status
    assert "faux/faux-1" in text
    assert "42.5%" in text
    assert "$0.0123" in text
    assert "工具 16" in text
    assert "计划 1/1" in text
    assert "后台 2" in text
    assert "full" in text  # 权限模式


# --------------------------------------------------------------- 快照接口


def test_snapshot_is_immutable_value() -> None:
    m = make_model()
    snap = m.snapshot()
    assert isinstance(snap, TuiSnapshot)
    assert snap.history_lines == ()
    assert snap.tool_cards == ()
    assert snap.thinking is None
