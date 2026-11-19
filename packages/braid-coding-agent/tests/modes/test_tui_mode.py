"""S44 TUI 模式驱动：事件订阅 → 重绘、键输入 → 提交、SIGWINCH → 重排。

用 FakeTerminal + faux provider 驱动一个脚本化的 Tui 实例，断言帧快照。
这里只验证"驱动层把各部分接起来"的行为；组件与视图模型的细节在各自的测试里。
"""

from __future__ import annotations

import asyncio

from braid_agent import Agent
from braid_ai import EnvAuthResolver, FakeClock, FauxProvider, Models, TextContent, faux_message
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.tui import Tui, TuiOptions
from braid_coding_agent.render.theme import LIGHT_THEME
from braid_coding_agent.session import AgentSession, PlanStore, PromptBuilder, SessionManager
from braid_coding_agent.session.plan import PlanState, PlanStep
from braid_tui import FakeTerminal, strip_ansi, visible_width

T0 = 1_760_000_000_000
CWD = "/virtual/workspace"


class ScriptedKeys:
    """把预置的键序列逐个吐出，吐完返回 None（EOF）。"""

    def __init__(self, keys: list[str]) -> None:
        self.keys = list(keys)
        self.submitted: list[str] = []

    async def read_key(self) -> str | None:
        await asyncio.sleep(0)
        return self.keys.pop(0) if self.keys else None

    def close(self) -> None:
        return


def build_tui(
    terminal: FakeTerminal,
    keys: ScriptedKeys,
    *,
    color: bool = False,
    plan: bool = True,
) -> Tui:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock)
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    selected = models.get_model("faux", "faux-1")
    assert selected is not None
    manager = SessionManager.in_memory(CWD, clock=clock)
    builder = PromptBuilder(cwd=CWD, tools=[], tool_snippets={}, tool_guidelines={}, clock=clock)
    agent = Agent(
        stream_fn=models.stream,
        model=selected,
        clock=clock,
        convert_to_llm=convert_to_llm,
    )
    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        plan=PlanStore(session=manager) if plan else None,
    )
    options = TuiOptions(theme=LIGHT_THEME, color=color, keymap=None)
    tui = Tui(
        session=session,
        build_session=lambda target: session,
        models=models,
        keys=keys,
        terminal=terminal,
        options=options,
        clock=clock,
    )
    tui._faux = faux  # 测试注入 faux 响应
    return tui


def frame_text(tui: Tui) -> list[str]:
    return [strip_ansi(line).rstrip() for line in tui.renderer.frame]


# ------------------------------------------------------------- 帧布局契约


def test_full_screen_frame_pins_input_at_bottom() -> None:
    terminal = FakeTerminal(columns=80, rows=12)
    keys = ScriptedKeys([])
    tui = build_tui(terminal, keys)
    tui.render_frame()

    lines = frame_text(tui)
    assert len(lines) == 12
    assert lines[-1].startswith("braid> ")  # 输入框恒定最后一行
    assert "\x1b[?25h" in terminal.output  # 硬件光标被定位并显示（在输入行）


def test_render_is_idempotent_without_changes() -> None:
    terminal = FakeTerminal(columns=80, rows=12)
    tui = build_tui(terminal, ScriptedKeys([]))
    tui.render_frame()
    terminal.reset_output()
    assert tui.render_frame() == ""


def test_resize_reflows_history_and_full_redraws() -> None:
    terminal = FakeTerminal(columns=40, rows=10)
    tui = build_tui(terminal, ScriptedKeys([]))
    tui.render_frame()
    narrow_lines = len(tui.renderer.frame)

    terminal.resize(80, 16)
    tui.render_frame()

    assert len(tui.renderer.frame) == 16
    assert len(tui.renderer.frame) != narrow_lines or narrow_lines == 10
    assert tui.renderer.full_renders >= 2  # resize 触发全量重绘


def test_all_widths_never_overflow() -> None:
    for width in (80, 36):
        terminal = FakeTerminal(columns=width, rows=12)
        tui = build_tui(terminal, ScriptedKeys([]))
        tui.render_frame()
        for line in tui.renderer.frame:
            assert visible_width(line) <= width


# ------------------------------------------------------------- 事件驱动重绘


async def test_turn_updates_history_and_thinking_activity() -> None:
    terminal = FakeTerminal(columns=80, rows=12)
    keys = ScriptedKeys(["你好", "\r", "/quit", "\r"])
    tui = build_tui(terminal, keys)
    tui.model.on_model_changed(tui.session.model)
    # faux 供给 assistant 文本
    tui._faux.set_responses([faux_message([TextContent(text="你好，这是回答。")])])

    assert await tui.run() == 0
    joined = "\n".join(frame_text(tui))
    assert "你好，这是回答。" in joined
    assert frame_text(tui)[-1].startswith("braid> ")


async def test_quit_command_exits_cleanly() -> None:
    terminal = FakeTerminal(columns=80, rows=12)
    tui = build_tui(terminal, ScriptedKeys(["/quit"]))
    assert await tui.run() == 0
    assert tui.session.is_disposed is True


async def test_eof_exits_cleanly() -> None:
    terminal = FakeTerminal(columns=80, rows=12)
    tui = build_tui(terminal, ScriptedKeys([]))
    assert await tui.run() == 0
    assert tui.session.is_disposed is True


async def test_plan_event_updates_panel_live() -> None:
    terminal = FakeTerminal(columns=80, rows=14)
    tui = build_tui(terminal, ScriptedKeys([]))
    tui.render_frame()
    tui.model.on_plan(
        PlanState(
            steps=(
                PlanStep(step="第一步", status="completed"),
                PlanStep(step="第二步", status="in_progress"),
            ),
            revision=1,
        )
    )
    tui.render_frame()
    joined = "\n".join(frame_text(tui))
    assert "第一步" in joined and "第二步" in joined
    assert "计划" in joined


# --------------------------------------------------------- 输入与命令补全


async def test_letter_e_reaches_input_instead_of_toggling_tool() -> None:
    """字母 e 必须能输入；展开工具改用非打印快捷键。"""
    terminal = FakeTerminal(columns=80, rows=12)
    tui = build_tui(terminal, ScriptedKeys([]))
    await tui._handle_key("e")
    assert tui.input.value == "e"
    await tui._handle_key("x")
    assert tui.input.value == "ex"


async def test_slash_shows_command_completion_popup() -> None:
    terminal = FakeTerminal(columns=80, rows=14)
    tui = build_tui(terminal, ScriptedKeys([]))
    await tui._handle_key("/")
    joined = "\n".join(frame_text(tui))
    assert "命令补全" in joined
    assert "/models" in joined
    assert "/model" in joined
    assert tui.completion.active is True
    # 输入框仍是最后一行，帧高不变。
    assert frame_text(tui)[-1].startswith("braid> /")
    assert len(tui.renderer.frame) == 14


async def test_completion_narrows_and_tab_accepts() -> None:
    terminal = FakeTerminal(columns=80, rows=14)
    tui = build_tui(terminal, ScriptedKeys([]))
    for key in ("/", "m", "o", "d"):
        await tui._handle_key(key)
    assert [item.name for item in tui.completion.items] == ["model", "models"]

    # 下移到 models，Tab 接受并补出可执行的命令文本。
    await tui._handle_key("\x1b[B")
    assert tui.completion.selected == 1
    await tui._handle_key("\t")
    assert tui.input.value == "/models"
    assert tui.input.cursor == len(tui.input.value), "补全后光标必须移到文本末尾"
    assert tui.completion.active is False
    assert "命令补全" not in "\n".join(frame_text(tui))
    # 硬件光标定位到输入框末尾：prompt "braid> " 7 列 + "/models" 7 列 → 第 15 列。
    assert "\x1b[15G" in terminal.output


async def test_completion_escape_dismisses_without_clearing_input() -> None:
    terminal = FakeTerminal(columns=80, rows=14)
    tui = build_tui(terminal, ScriptedKeys([]))
    await tui._handle_key("/")
    await tui._handle_key("\x1b")  # Esc
    assert tui.completion.active is False
    assert tui.input.value == "/"


async def test_plain_text_does_not_trigger_completion() -> None:
    terminal = FakeTerminal(columns=80, rows=12)
    tui = build_tui(terminal, ScriptedKeys([]))
    for key in ("你", "好", "e"):
        await tui._handle_key(key)
    assert tui.input.value == "你好e"
    assert tui.completion.active is False


async def test_completion_keeps_selected_item_visible() -> None:
    """候选多于活动区高度时，下移到末尾后高亮项仍在弹窗里。"""
    terminal = FakeTerminal(columns=80, rows=14)
    tui = build_tui(terminal, ScriptedKeys([]))
    await tui._handle_key("/")
    total = len(tui.completion.items)
    assert total > tui._options.activity_height - 2
    for _ in range(total - 1):
        await tui._handle_key("\x1b[B")
    assert tui.completion.selected == total - 1
    joined = "\n".join(frame_text(tui))
    last = tui.completion.items[-1]
    assert last.usage in joined, "末尾候选项应滚动进可视窗口"
