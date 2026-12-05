"""S44 TUI 视图模型：事件 → 稳定帧的状态归约，以及输入键位、配置。

这些测试不碰真实终端：FakeTerminal + 脚本事件就能验证布局、思考卡滚动、
工具卡独立、计划实时同步、宽窄终端不越界这些确定性行为。
"""

from __future__ import annotations

from dataclasses import fields

import pytest

from braid_agent.tools import AgentToolResult
from braid_agent.types import (
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
)
from braid_ai import Model, ModelCost
from braid_ai.types import (
    AssistantMessage,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    UserMessage,
)
from braid_coding_agent.modes.tui_model import (
    CompletionItem,
    TuiKeyMap,
    TuiModel,
    TuiSnapshot,
    command_completions,
    parse_tui_command,
)
from braid_coding_agent.render.theme import LIGHT_THEME
from braid_coding_agent.session.agent_session import (
    AgentSettledEvent,
    ModelChangedEvent,
    SummarizationRetryAttemptStartEvent,
    SummarizationRetryFinishedEvent,
    SummarizationRetryScheduledEvent,
    ThinkingLevelChangedEvent,
    ToolResultCleanupEvent,
)
from braid_coding_agent.session.plan import PlanState, PlanStep
from braid_coding_agent.session.plan_mode import PlanModeState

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
        ("/effort", "effort", ""),
        ("/effort high", "effort", "high"),
        ("/effort auto", "effort", "auto"),
        ("/statusline model,cost", "statusline", "model,cost"),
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


def test_statusline_is_in_command_completions() -> None:
    names = [item.name for item in command_completions("/status")]
    assert "statusline" in names


def test_mcp_is_in_command_completions() -> None:
    names = [item.name for item in command_completions("/mc")]
    assert names == ["mcp"]
    assert "MCP" in command_completions("/mc")[0].summary


def test_permission_mode_is_in_command_completions() -> None:
    names = [item.name for item in command_completions("/permission")]

    assert names == ["permission", "permission-mode", "permission-rules"]
    assert "default|auto|full" in command_completions("/permission-mode")[0].usage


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


def test_command_completions_include_skill_candidates() -> None:
    """技能以扩展候选的形式进弹出列表：用法行带参数提示，说明来自 description。"""
    skill = CompletionItem("deploy", "/deploy [环境]", "部署到生产")
    assert command_completions("/dep", (skill,)) == (skill,)
    assert [item.name for item in command_completions("/mo", (skill,))] == [
        "model",
        "models",
        "monitor",
    ]
    # 已有参数时不再弹候选
    assert command_completions("/deploy 生产", (skill,)) == ()


def test_status_view_uses_configured_fields() -> None:
    view_model = make_model()
    view_model.set_statusline_fields(("model", "used-tokens", "cache-hit"))
    view_model.on_context(
        percent=12.5,
        cost=0.1,
        tool_count=4,
        used_tokens=1_000,
        cache_hit=0.5,
    )

    view = view_model.snapshot().status_view
    assert view is not None
    assert view.summary == "faux/faux-1 · 已用 1.0k · 缓存 50.0%"


# ------------------------------------------------------------- 思考滚动卡


def test_thinking_card_rolls_keep_small_tail() -> None:
    m = make_model()
    for i in range(12):
        m.on_thinking(f"思考片段{i}\n")
    snapshot = m.snapshot()
    activity = snapshot.thinking
    assert activity is not None
    # 最多保留若干行，早期内容被滚动掉。
    assert len(activity.lines) <= snapshot.thinking_max_lines
    assert any("思考片段11" in line for line in activity.lines)
    assert not any("思考片段0" in line for line in activity.lines)
    # 思考结束时卡片收起，摘要进入历史。
    m.on_thinking_end()
    assert m.snapshot().thinking is None
    assert any("已折叠" in line for line in m.snapshot().history_lines)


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


def test_plan_mode_document_shows_in_the_panel() -> None:
    """实施计划正文与执行步骤表同处一个面板：前者是"要做什么"，后者是"做到哪了"。"""
    m = make_model()
    m.on_plan(PlanState(steps=(PlanStep(step="读代码", status="in_progress"),), revision=1))
    m.on_plan_mode(
        PlanModeState(active=True, goal="加 MCP", plan="# 计划\n\n1. 读代码", revision=1),
        "submitted",
    )

    plan = m.snapshot().plan
    assert plan is not None
    assert plan.document == ("# 计划", "", "1. 读代码")
    assert plan.document_revision == 1
    assert plan.mode == "规划中"


def test_plan_mode_without_steps_still_opens_the_panel() -> None:
    m = make_model()
    assert m.snapshot().plan is None

    m.on_plan_mode(PlanModeState(active=True, plan="# 计划", revision=1), "submitted")

    plan = m.snapshot().plan
    assert plan is not None
    assert plan.total == 0
    assert plan.document == ("# 计划",)


def test_plan_mode_transitions_are_recorded() -> None:
    m = make_model()
    m.on_plan_mode(PlanModeState(active=True, goal="加 MCP"), "entered")
    m.on_plan_mode(
        PlanModeState(active=False, plan="# 计划", revision=1, approved=True), "approved"
    )

    kinds = [entry.text for entry in m.snapshot().transcript if entry.kind == "notice"]
    assert any("已进入规划模式" in text for text in kinds)
    assert any("已批准第 1 版计划" in text for text in kinds)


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


def test_status_line_follows_the_permission_mode() -> None:
    """进入规划模式会把引擎切到 ``plan``：状态栏必须跟着变，而不是停在启动时的值。"""
    m = make_model()
    m.on_context(percent=1.0, cost=0.0, tool_count=3, permission_mode="plan")
    assert "权限 plan" in m.snapshot().status

    m.on_context(percent=1.0, cost=0.0, tool_count=3, permission_mode="full")
    assert "权限 full" in m.snapshot().status


# --------------------------------------------------------------- 快照接口


def test_snapshot_is_immutable_value() -> None:
    m = make_model()
    snap = m.snapshot()
    assert isinstance(snap, TuiSnapshot)
    assert snap.history_lines == ()
    assert snap.tool_cards == ()
    assert snap.thinking is None


# ------------------------------------------------------- 事件归约契约（S0 优化）


def _user_message(text: str) -> UserMessage:
    return UserMessage(timestamp=1_760_000_000_000, content=text)


def _assistant_message() -> AssistantMessage:
    return AssistantMessage(timestamp=1_760_000_000_000, content=[TextContent(text="")])


def test_user_message_is_written_once_from_event() -> None:
    """用户消息只由 MessageStartEvent(UserMessage) 写入历史。"""
    m = make_model()
    user = _user_message("只写一次")
    m.handle_event(MessageStartEvent(message=user))
    m.handle_event(MessageEndEvent(message=user))
    lines = m.snapshot().history_lines
    assert sum("▌ 用户" in line for line in lines) == 1
    assert any("只写一次" in line for line in lines)


def test_streaming_answer_exposed_in_snapshot() -> None:
    """TextDeltaEvent 的增量必须实时进快照，TextEndEvent 提交后清空。"""
    m = make_model()
    assistant = _assistant_message()
    m.handle_event(MessageStartEvent(message=assistant))
    m.handle_event(
        MessageUpdateEvent(
            message=assistant,
            assistant_message_event=TextStartEvent(content_index=0, partial=assistant),
        )
    )
    m.handle_event(
        MessageUpdateEvent(
            message=assistant,
            assistant_message_event=TextDeltaEvent(
                content_index=0, delta="实时", partial=assistant
            ),
        )
    )
    assert "实时" in m.snapshot().streaming_answer
    m.handle_event(
        MessageUpdateEvent(
            message=assistant,
            assistant_message_event=TextEndEvent(
                content_index=0, content="实时回答", partial=assistant
            ),
        )
    )
    assert m.snapshot().streaming_answer == ""
    assert any("实时回答" in line for line in m.snapshot().history_lines)


def test_thinking_card_collapses_on_settled() -> None:
    """回合结束后思考卡必须收起，摘要留在历史。"""
    m = make_model()
    assistant = _assistant_message()
    m.handle_event(MessageStartEvent(message=assistant))
    m.handle_event(
        MessageUpdateEvent(
            message=assistant,
            assistant_message_event=ThinkingDeltaEvent(
                content_index=0, delta="思考片段", partial=assistant
            ),
        )
    )
    assert m.snapshot().thinking is not None
    m.handle_event(
        MessageUpdateEvent(
            message=assistant,
            assistant_message_event=ThinkingEndEvent(
                content_index=0, content="思考片段", partial=assistant
            ),
        )
    )
    m.handle_event(AgentSettledEvent())
    assert m.snapshot().thinking is None
    assert any("已折叠" in line for line in m.snapshot().history_lines)


def test_text_start_keeps_uncommitted_answer() -> None:
    """新的文本块开始前若上一块未提交，不能把累积内容清空。"""
    m = make_model()
    assistant = _assistant_message()
    m.handle_event(MessageStartEvent(message=assistant))
    m.handle_event(
        MessageUpdateEvent(
            message=assistant,
            assistant_message_event=TextDeltaEvent(
                content_index=0, delta="前文", partial=assistant
            ),
        )
    )
    m.handle_event(
        MessageUpdateEvent(
            message=assistant,
            assistant_message_event=TextStartEvent(content_index=1, partial=assistant),
        )
    )
    assert "前文" in m.snapshot().streaming_answer


def test_repeated_tool_start_keeps_expanded_state() -> None:
    """同一 call_id 重复 start 不应丢掉已展开状态。"""
    m = make_model()
    m.on_tool_start("call_a", "read", {"path": "a.txt"})
    m.toggle_tool("call_a")
    m.on_tool_start("call_a", "read", {"path": "a.txt"})
    card = next(c for c in m.snapshot().tool_cards if c.call_id == "call_a")
    assert card.expanded is True


def test_tool_end_without_start_is_visible() -> None:
    """缺 start 的 end 不能静默丢弃，必须给出可见提示。"""
    m = make_model()
    m.handle_event(
        ToolExecutionEndEvent(
            tool_call_id="orphan",
            tool_name="bash",
            result=AgentToolResult(),
            is_error=False,
        )
    )
    assert any("orphan" in line or "bash" in line for line in m.snapshot().history_lines)


def test_model_change_updates_status_immediately() -> None:
    """ModelChangedEvent 一到状态栏必须显示新模型。"""
    m = make_model()
    other = Model(
        id="other-1",
        name="other-1",
        api="faux",
        provider="other",
        base_url="http://localhost:0",
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
    )
    m.handle_event(ModelChangedEvent(model=other))
    assert "other/other-1" in m.snapshot().status


def test_thinking_level_and_summarization_retry_are_visible() -> None:
    """思考级别变化与摘要重试不能没有界面反馈。"""
    m = make_model()
    m.handle_event(ThinkingLevelChangedEvent(level="high", previous="medium"))
    m.handle_event(
        SummarizationRetryScheduledEvent(
            attempt=1, max_attempts=3, delay_ms=500, error_message="超时"
        )
    )
    m.handle_event(SummarizationRetryAttemptStartEvent())
    m.handle_event(SummarizationRetryFinishedEvent())
    text = "\n".join(m.snapshot().history_lines)
    assert "思考" in text
    assert "摘要" in text or "重试" in text


def test_tool_result_cleanup_is_visible() -> None:
    """清理旧工具结果是一次上下文变化：界面上要有一行，用户才知道上下文为什么缩小了。"""
    m = make_model()
    m.handle_event(
        ToolResultCleanupEvent(
            cleared=3, chars_before=12_000, chars_after=180, tokens=90_000, context_window=128_000
        )
    )

    text = "\n".join(m.snapshot().history_lines)
    assert "清理 3 条" in text


def test_transcript_orders_user_thinking_tools_answer() -> None:
    """Claude Code 风格：用户、思考、工具、结果、回答按时间顺序进会话记录。"""
    m = make_model()
    m.on_user("读一下 notes.txt")
    m.on_thinking("先看看文件在哪")
    m.on_tool_start("c1", "read", {"path": "notes.txt"})
    m.on_tool_end("c1", duration_ms=12, size="64B")
    m.on_text("文件是空的")
    m.on_text_end()

    kinds = [entry.kind for entry in m.snapshot().transcript]
    assert kinds == ["user", "thinking", "tool", "result", "answer"]


def test_thinking_text_is_clean_without_ansi() -> None:
    """思考增量里的 ANSI/控制字符必须被剥掉，避免渲染成乱码。"""
    m = make_model()
    m.on_thinking("\x1b[38;2;255;0;0m红色\x1b[0m\x07\x00 正文")
    snap = m.snapshot()
    assert all("\x1b" not in line and "\x00" not in line for line in snap.thinking.lines)
    assert all("\x1b" not in e.text for e in snap.transcript)
    assert any("红色" in e.text and "正文" in e.text for e in snap.transcript)


def test_thinking_keeps_full_text_not_only_tail() -> None:
    """全文留在会话记录里，思考卡只保留末尾几行，两者不冲突。"""
    m = make_model()
    for index in range(12):
        m.on_thinking(f"思考片段{index}\n")
    snap = m.snapshot()
    thinking_text = "".join(e.text for e in snap.transcript if e.kind == "thinking")
    assert "思考片段0" in thinking_text
    assert "思考片段11" in thinking_text
    # 活动卡片仍只留末尾几行
    assert len(snap.thinking.lines) <= snap.thinking_max_lines


def test_streaming_answer_updates_single_transcript_entry() -> None:
    """流式回答增量合并到同一条 answer，不产生海量碎片行。"""
    m = make_model()
    m.on_text("第一段")
    m.on_text("第二段")
    answers = [e for e in m.snapshot().transcript if e.kind == "answer"]
    assert len(answers) == 1
    assert answers[0].text == "第一段第二段"
