"""视觉层：主题色、面板、两列对齐、原地状态行与会话卡。

``color=False`` 的断言钉住纯文本契约；``color=True`` 的断言覆盖 TTY 下的装饰。
"""

from __future__ import annotations

import io

from braid_agent import Agent
from braid_ai import EnvAuthResolver, FakeClock, FauxProvider, Model, ModelCost, Models
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.repl import Repl, ReplOptions
from braid_coding_agent.modes.repl_commands import reserved_spec
from braid_coding_agent.render import RenderStyle, StreamRenderer
from braid_coding_agent.render.theme import (
    LIGHT_THEME,
    Theme,
    display_width,
)
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager

T0 = 1_760_000_000_000
CWD = "/virtual/braid-workdir"


class EofInput:
    """只读到 EOF 的输入源，用于不进入输入循环的界面测试。"""

    async def read_line(self, prompt: str) -> str | None:
        del prompt
        return None

    def close(self) -> None:
        pass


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


def make_renderer(
    *, color: bool, theme: Theme = LIGHT_THEME, live: bool | None = None
) -> tuple[StreamRenderer, io.StringIO]:
    out = io.StringIO()
    renderer = StreamRenderer(
        out,
        style=RenderStyle(width=100, color=color, theme=theme),
        live=color if live is None else live,
    )
    return renderer, out


def build_repl(*, color: bool, theme: Theme = LIGHT_THEME) -> tuple[Repl, io.StringIO]:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(model(),))
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    selected = models.get_model("faux", "faux-1")
    assert selected is not None
    manager = SessionManager.in_memory(CWD, clock=clock)
    builder = PromptBuilder(cwd=CWD, tools=[], tool_snippets={}, tool_guidelines={}, clock=clock)
    agent = Agent(
        stream_fn=models.stream, model=selected, clock=clock, convert_to_llm=convert_to_llm
    )
    session = AgentSession(
        agent=agent, session=manager, models=models, prompt_builder=builder, clock=clock
    )
    out = io.StringIO()
    renderer = StreamRenderer(
        out,
        style=RenderStyle(width=100, color=color, theme=theme),
        live=color,
    )
    repl = Repl(
        session=session,
        build_session=lambda target: session,
        models=models,
        input=EofInput(),
        output=out,
        renderer=renderer,
        options=ReplOptions(width=100, color=color, banner=True, theme=theme),
        clock=clock,
    )
    return repl, out


def test_notice_uses_theme_colors_on_a_tty() -> None:
    renderer, out = make_renderer(color=True)
    renderer.notice("提示")
    value = out.getvalue()
    assert "\x1b[38;2;" in value
    assert value.endswith("\x1b[0m\n")
    assert "· 提示" in value


def test_notice_stays_plain_without_color() -> None:
    renderer, out = make_renderer(color=False)
    renderer.notice("提示")
    assert out.getvalue() == "· 提示\n"


def test_section_adds_a_rule_only_with_color() -> None:
    colored, colored_out = make_renderer(color=True)
    colored.section("可用命令：")
    assert "可用命令：" in colored_out.getvalue()
    assert "─" in colored_out.getvalue()

    plain_renderer, plain_out = make_renderer(color=False)
    plain_renderer.section("可用命令：")
    assert plain_out.getvalue() == "可用命令：\n"


def test_panel_row_aligns_cjk_and_latin_usage() -> None:
    renderer, out = make_renderer(color=False)
    renderer.panel_row("/compact [要求]", "压缩当前上下文")
    renderer.panel_row("/mcp", "查看 MCP 服务器状态")
    rows = out.getvalue().splitlines()
    assert len(rows) == 2
    first_prefix = rows[0].split("压缩当前上下文")[0]
    second_prefix = rows[1].split("查看 MCP 服务器状态")[0]
    assert display_width(first_prefix) == display_width(second_prefix)


def test_progress_shows_a_bar_only_with_color() -> None:
    colored, colored_out = make_renderer(color=True)
    colored.progress("上下文", 42.0, "53 760 / 128 000 tokens")
    assert "█" in colored_out.getvalue()
    assert "42.0%" in colored_out.getvalue()

    plain_renderer, plain_out = make_renderer(color=False)
    plain_renderer.progress("上下文", 42.0, "53 760 / 128 000 tokens")
    assert "█" not in plain_out.getvalue()
    assert "42.0%" in plain_out.getvalue()


def test_status_line_refreshes_the_footer_in_place() -> None:
    renderer, out = make_renderer(color=True, live=True)
    renderer.status_line("faux/faux-1 · 42% · $0.0124")
    first = out.getvalue()
    assert first.startswith("\r\x1b[K")
    assert "\x1b[38;2;" in first
    assert "\n" not in first
    assert "42%" in first

    renderer.write_line("下一行")
    value = out.getvalue()
    assert value.count("\r\x1b[K") == 2
    assert value.endswith("下一行\n")


def test_footer_is_silent_without_color() -> None:
    renderer, out = make_renderer(color=False, live=True)
    renderer.status_line("faux/faux-1 · 42% · $0.0124")
    renderer.write_line("下一行")
    assert out.getvalue() == "下一行\n"


def test_banner_uses_a_session_card_on_a_tty() -> None:
    repl, out = build_repl(color=True)
    repl._show_banner()
    value = out.getvalue()
    assert "braid 0.1.0" in value
    assert "交互会话" in value
    assert "工作目录" in value
    assert "█" in value or "░" in value


def test_banner_keeps_plain_lines_without_color() -> None:
    repl, out = build_repl(color=False)
    repl._show_banner()
    value = out.getvalue()
    assert "braid 0.1.0 · faux/faux-1" in value
    assert "会话：内存（不落盘）" in value
    assert "\x1b" not in value


def test_help_panel_groups_and_aligns_on_a_tty() -> None:
    repl, out = build_repl(color=True)
    repl._cmd_help()
    value = out.getvalue()
    assert "可用命令：" in value
    assert "预留接口" in value
    assert "─" in value
    assert "/compact [要求]" in value


def test_context_panel_shows_progress_on_a_tty() -> None:
    repl, out = build_repl(color=True)
    repl._cmd_context()
    assert "█" in out.getvalue() or "░" in out.getvalue()


def test_context_panel_keeps_plain_lines_without_color() -> None:
    repl, out = build_repl(color=False)
    repl._cmd_context()
    value = out.getvalue()
    assert "上下文状态：" in value
    assert "█" not in value


def test_reserved_command_keeps_its_text_with_color() -> None:
    repl, out = build_repl(color=True)
    spec = reserved_spec("review")
    assert spec is not None
    repl._cmd_reserved(spec)
    assert "只保留指令接口" in out.getvalue()
