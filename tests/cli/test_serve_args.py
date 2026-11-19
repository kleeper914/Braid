"""``braid serve`` 的参数层：选项解析、互斥、令牌检查。

真启动服务由 ``tests/serve`` 的子进程用例覆盖；这里只验"起服务之前"的判定，
它们必须给出退出码 1 与一条能照做的错误消息。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from braid_coding_agent.cli import CliError, parse_args, run_cli

ROOT = Path(__file__).resolve().parents[2]
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"


def _serve(*args: str) -> list[str]:
    """一组最小的 serve 参数：faux 模型、不落盘、不连 MCP。"""
    return [
        "serve",
        "--model",
        "faux/faux-1",
        "--script",
        str(HELLO),
        "--no-session",
        "--no-mcp",
        "--no-context-files",
        *args,
    ]


def test_parse_serve_options() -> None:
    args = parse_args(["--host", "0.0.0.0", "--port", "8080", "--token", "abc"])
    assert args.host == "0.0.0.0"
    assert args.port == 8080
    assert args.token == "abc"
    assert args.serve_option_used is True
    assert args.cors_origins == []


def test_parse_port_rejects_out_of_range() -> None:
    assert parse_args(["--port", "70000"]).diagnostics
    assert parse_args(["--port", "abc"]).diagnostics
    assert parse_args(["--port", "0"]).port == 0


async def test_serve_options_outside_serve_are_rejected() -> None:
    with pytest.raises(CliError, match="只用于 braid serve"):
        await run_cli(["-p", "hello", "--port", "4096", "--model", "faux/faux-1"])


async def test_serve_rejects_interactive_and_print_flags() -> None:
    with pytest.raises(CliError, match="长驻服务"):
        await run_cli(_serve("-p", "任务"))
    with pytest.raises(CliError, match="长驻服务"):
        await run_cli(_serve("--tui"))


async def test_serve_rejects_mode_and_session_flags() -> None:
    with pytest.raises(CliError, match="HTTP 是它自己的通道"):
        await run_cli(_serve("--mode", "json"))
    with pytest.raises(CliError, match="按需打开"):
        await run_cli(_serve("--session", str(HELLO)))


async def test_serve_rejects_positional_arguments() -> None:
    with pytest.raises(CliError, match="请求从 HTTP 进来"):
        await run_cli(_serve("任务"))


async def test_non_loopback_without_token_refuses_to_start() -> None:
    """监听 0.0.0.0 又没有令牌：拒绝启动，而不是把工作区暴露出去。"""
    previous = os.environ.pop("BRAID_SERVER_TOKEN", None)
    try:
        with pytest.raises(CliError, match="必须配置令牌"):
            await run_cli(_serve("--host", "0.0.0.0", "--port", "0"))
    finally:
        if previous is not None:
            os.environ["BRAID_SERVER_TOKEN"] = previous


async def test_empty_token_is_rejected() -> None:
    with pytest.raises(CliError, match="令牌不能是空字符串"):
        await run_cli(_serve("--token", "   ", "--port", "0"))


def test_help_mentions_serve() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", "--help"],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert result.returncode == 0
    assert "braid serve" in result.stdout
