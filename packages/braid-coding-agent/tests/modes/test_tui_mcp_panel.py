"""TUI 的 MCP 管理面板：层级导航、服务器动作、工具 Schema 与按键接线。"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from prompt_toolkit.output import DummyOutput
from tui_helpers import build_tui

from braid_coding_agent.mcp import McpRuntime, McpServerConfig
from braid_coding_agent.mcp.tui_panel import McpPanel, McpPanelView
from braid_coding_agent.modes.tui_model import parse_tui_command
from braid_coding_agent.modes.tui_render import TuiRenderState, overlay_blocks
from braid_coding_agent.modes.tui_rich import overlay_line_count, render_blocks
from braid_coding_agent.render.theme import LIGHT_THEME
from braid_coding_agent.settings import McpSettings

FIXTURE = Path(__file__).resolve().parents[4] / "fixtures" / "mcp" / "fake_server.py"


@pytest.fixture()
async def runtime(tmp_path: Path) -> AsyncIterator[McpRuntime]:
    instance = McpRuntime(
        [
            McpServerConfig(
                name="fake",
                command=sys.executable,
                args=(str(FIXTURE),),
                timeout_s=5.0,
            )
        ],
        cwd=str(tmp_path),
        agent_dir=tmp_path,
        settings=McpSettings(loading="lazy"),
    )
    await instance.connect()
    try:
        yield instance
    finally:
        await instance.close()


async def test_panel_lists_servers_and_opens_detail(runtime: McpRuntime) -> None:
    panel = McpPanel(runtime)
    overview = panel.view(20)
    assert overview.title == "MCP 服务器"
    assert "fake" in "\n".join(overview.lines)
    assert overview.selected >= 0

    assert panel.activate() is None
    assert panel.level == "server"
    detail = panel.view(20)
    assert detail.title == "MCP 服务器 · fake"
    assert any("地址：" in line for line in detail.lines)
    assert "工具（4）" in detail.lines
    assert "mcp__fake__echo" in detail.lines[detail.selected]


def test_panel_without_runtime_explains_configuration() -> None:
    panel = McpPanel(None)
    view = panel.view(10)
    assert "没有配置 MCP 服务器" in "\n".join(view.lines)
    assert panel.activate() is None
    assert panel.shortcut("e") is None


async def test_panel_opens_tool_schema(runtime: McpRuntime) -> None:
    panel = McpPanel(runtime)
    panel.activate()
    current = panel.view(20)
    assert any("mcp__fake__echo" in line for line in current.lines)

    assert panel.activate() is None
    assert panel.level == "schema"
    schema = panel.view(40)
    assert schema.title == "MCP 工具 · echo"
    text = "\n".join(schema.lines)
    assert "参数 Schema" in text
    assert '"properties"' in text


async def test_panel_toggle_action_matches_runtime_state(runtime: McpRuntime) -> None:
    panel = McpPanel(runtime)
    panel.activate()
    for _ in range(5):
        panel.move(-1)
    action = panel.activate()
    assert action is not None
    assert action.verb == "toggle"
    assert action.server == "fake"

    status = await runtime.disable("fake")
    assert status.state == "disabled"
    panel.refresh()
    detail = panel.view(20)
    assert any("启用并连接" in line for line in detail.lines)


async def test_panel_history_and_load_shortcut(runtime: McpRuntime) -> None:
    runtime.inspector.record(
        server="fake",
        tool="echo",
        arguments={"text": "hi"},
        result="hi",
        duration_ms=12.0,
        is_error=False,
    )
    panel = McpPanel(runtime)
    panel.shortcut("h")
    assert panel.level == "history"
    history = "\n".join(panel.view(20).lines)
    assert "fake/echo" in history
    assert "12 毫秒" in history

    panel.back()
    panel.activate()
    panel.shortcut("l")
    assert "mcp__fake__echo" in runtime.loaded_tools
    assert "已载入" in panel.view(20).message


async def test_mcp_command_opens_overlay_without_transcript(runtime: McpRuntime) -> None:
    tui = build_tui(DummyOutput(), mcp=runtime, rows=24)
    tui.build_application()
    await tui._handle_command(parse_tui_command("/mcp"))

    assert tui._overlay == "mcp"
    assert tui.model.snapshot().history_lines == ()
    state = tui._render_state()
    assert state.mcp is not None
    assert state.mcp.title == "MCP 服务器"
    blocks = overlay_blocks(state)
    assert [block.kind for block in blocks] == ["mcp"]


async def test_mcp_overlay_enter_and_escape_keys(runtime: McpRuntime) -> None:
    from prompt_toolkit.input import create_pipe_input

    with create_pipe_input() as pipe:
        tui = build_tui(DummyOutput(), pipe=pipe, mcp=runtime, rows=24)
        app = tui.build_application()
        failures: list[str] = []

        async def drive() -> None:
            try:
                await tui._handle_command(parse_tui_command("/mcp"))
                pipe.send_text("\r")
                for _ in range(100):
                    if tui._mcp_panel is not None and tui._mcp_panel.level == "server":
                        break
                    await asyncio.sleep(0.01)
                assert tui._mcp_panel is not None
                assert tui._mcp_panel.level == "server"

                pipe.send_text("e")
                for _ in range(500):
                    if (
                        tui._mcp_panel is not None
                        and "仅本次会话" in tui._mcp_panel.view(20).message
                    ):
                        break
                    await asyncio.sleep(0.01)
                assert runtime.status("fake").state == "disabled"
                assert tui._buffer.text == "", "面板接管按键，字母不进入输入行"
                assert "仅本次会话" in tui._mcp_panel.view(20).message

                pipe.send_text("\x1b")
                for _ in range(100):
                    if tui._mcp_panel is not None and tui._mcp_panel.level == "servers":
                        break
                    await asyncio.sleep(0.01)
                assert tui._overlay == "mcp", "Esc 在详情层只返回上一层"

                pipe.send_text("\x1b")
                for _ in range(100):
                    if tui._overlay is None:
                        break
                    await asyncio.sleep(0.01)
                assert tui._overlay is None
            except AssertionError as exc:
                failures.append(str(exc))
            finally:
                app.exit(result=0)

        app.create_background_task(drive())
        assert await asyncio.wait_for(app.run_async(), timeout=10) == 0
        assert failures == []


def test_mcp_block_renders_panel_and_selection() -> None:
    state = TuiRenderState(
        overlay="mcp",
        mcp=McpPanelView(
            title="MCP 服务器",
            lines=("fake  stdio  ready  4 工具", "other stdio  disabled  0 工具"),
            selected=1,
            hint="↑↓ 移动 · Enter 详情 · Esc 关闭",
            message="已载入 mcp__fake__echo",
        ),
    )
    blocks = overlay_blocks(state)
    rendered = render_blocks(blocks, width=80, theme=LIGHT_THEME, color=False)
    text = "\n".join("".join(fragment for _, fragment in line) for line in rendered)
    assert "MCP 服务器" in text
    assert "▸ other" in text
    assert "已载入" in text
    assert overlay_line_count(state, width=80, theme=LIGHT_THEME) == len(rendered)
