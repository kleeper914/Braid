"""TUI 的 ``/monitor`` 走保留换行的纯文本通道，并按终端宽度排版。"""

from __future__ import annotations

from prompt_toolkit.output import DummyOutput
from tui_helpers import build_tui

from braid_coding_agent.modes.tui_model import parse_tui_command
from braid_coding_agent.render.stream import display_width
from braid_coding_agent.startup.monitor import StartupMonitor


async def test_monitor_command_uses_plain_block_with_terminal_width() -> None:
    monitor = StartupMonitor()
    monitor.begin()
    monitor.mark("args_parsed")
    monitor.mark("config_loaded", detail="2 层配置：全局与项目")
    tui = build_tui(DummyOutput(), monitor=monitor)
    tui.build_application()

    await tui._handle_command(parse_tui_command("/monitor"))

    entries = [entry for entry in tui.model.snapshot().transcript if entry.kind == "plain"]
    assert entries
    text = entries[-1].text
    assert "检查点" in text
    assert "性能指标" in text
    assert len(text.splitlines()) > 4
    assert all(display_width(line) <= 78 for line in text.splitlines())
