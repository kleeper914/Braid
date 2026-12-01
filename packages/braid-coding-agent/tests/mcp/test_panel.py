"""``/mcp`` 面板：状态、工具目录、Schema、历史与启停。"""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from braid_coding_agent.mcp import McpRuntime, McpServerConfig
from braid_coding_agent.mcp.panel import run_panel
from braid_coding_agent.settings import McpSettings

FIXTURE = Path(__file__).resolve().parents[4] / "fixtures" / "mcp" / "fake_server.py"


def config(workdir: Path) -> McpServerConfig:
    """指向 fake server 的配置。``workdir`` 只用于与其它测试保持同样的调用形状。"""
    del workdir
    return McpServerConfig(
        name="fake",
        command=sys.executable,
        args=(str(FIXTURE),),
        timeout_s=5.0,
    )


@pytest.fixture()
async def runtime(workdir: Path) -> AsyncIterator[McpRuntime]:
    instance = McpRuntime(
        [config(workdir)],
        cwd=str(workdir),
        agent_dir=workdir,
        settings=McpSettings(loading="lazy"),
    )
    await instance.connect()
    try:
        yield instance
    finally:
        await instance.close()


async def test_overview_lists_servers_and_catalogue(runtime: McpRuntime) -> None:
    text = await run_panel(runtime, "")
    assert "fake" in text
    assert "ready" in text
    assert "延迟加载" in text


async def test_show_prints_configuration_and_tools(runtime: McpRuntime) -> None:
    text = await run_panel(runtime, "show fake")
    assert "fake [stdio]" in text
    assert "mcp__fake__echo" in text
    assert "能力：" in text


async def test_tools_and_schema(runtime: McpRuntime) -> None:
    tools = await run_panel(runtime, "tools")
    assert "mcp__fake__add" in tools
    schema = await run_panel(runtime, "schema mcp__fake__add")
    assert "参数 Schema" in schema
    assert '"properties"' in schema


async def test_load_moves_tool_into_loaded_set(runtime: McpRuntime) -> None:
    text = await run_panel(runtime, "load mcp__fake__echo")
    assert "已载入" in text
    assert "mcp__fake__echo" in runtime.loaded_tools


async def test_disable_and_enable_switch_state(runtime: McpRuntime) -> None:
    disabled = await run_panel(runtime, "disable fake")
    assert "disabled" in disabled
    enabled = await run_panel(runtime, "enable fake")
    assert "ready" in enabled


async def test_history_shows_record(runtime: McpRuntime) -> None:
    runtime.inspector.record(
        server="fake",
        tool="echo",
        arguments={"text": "hi"},
        result="hi",
        duration_ms=12.0,
        is_error=False,
    )
    text = await run_panel(runtime, "history")
    assert "fake/echo" in text
    assert "12 毫秒" in text


async def test_unknown_subcommand_shows_usage(runtime: McpRuntime) -> None:
    text = await run_panel(runtime, "nope")
    assert "用法" in text
