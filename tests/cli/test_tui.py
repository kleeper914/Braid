"""S44 CLI 接线：--tui / --simple 参数、互斥与默认模式判定。

进程端到端（真实终端的 raw mode）无法在管道里跑，这里验证"参数层"的契约：
--tui 需要真实终端、与 -p/--mode 互斥，--simple 走行式 REPL。全屏渲染与事件
驱动由包内 tests/modes/ 的脚本用例覆盖。
"""

from __future__ import annotations

import asyncio
import io
import os
import pty
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from braid_coding_agent.cli import CliError, parse_args, run_cli
from braid_coding_agent.modes.tui import TerminalKeys

ROOT = Path(__file__).resolve().parents[2]


def test_parse_tui_and_simple_flags() -> None:
    assert parse_args(["--tui"]).tui is True
    assert parse_args(["--simple"]).simple is True
    assert parse_args(["--tui", "任务"]).messages == ["任务"]


def test_help_lists_tui_and_simple() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", "--help"],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
    )
    assert result.returncode == 0
    assert "--tui" in result.stdout
    assert "--simple" in result.stdout


async def test_tui_rejects_non_tty_stdin() -> None:
    with pytest.raises(CliError, match="真实终端"), patch.object(sys, "stdin", io.StringIO("")):
        await run_cli(["--tui", "--model", "faux/faux-1"])


async def test_tui_conflicts_with_print_mode() -> None:
    with pytest.raises(CliError, match="互斥"):
        await run_cli(["--tui", "-p", "任务", "--model", "faux/faux-1"])


async def test_tui_conflicts_with_simple() -> None:
    with pytest.raises(CliError, match="互斥"):
        await run_cli(["--tui", "--simple", "--model", "faux/faux-1"])


def test_coding_agent_declares_braid_tui_dependency() -> None:
    """安装产物只带声明过的依赖；braid_tui 缺失会让 --tui 一启动就 ModuleNotFoundError。"""
    pyproject = ROOT / "packages/braid-coding-agent/pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    dependencies = data["project"]["dependencies"]
    assert any(dep.startswith("braid-tui") for dep in dependencies)
    assert "braid-tui" in data["tool"]["uv"]["sources"]


async def test_terminal_keys_pump_uses_captured_loop() -> None:
    """读键线程不能调 asyncio.get_running_loop()：那里没有循环。"""
    master, slave = pty.openpty()
    stream = os.fdopen(slave, "w")
    keys = TerminalKeys(stream)
    keys.start()
    try:
        os.write(master, b"hi\r")
        assert await asyncio.wait_for(keys.read_key(), timeout=3) == "h"
        assert await asyncio.wait_for(keys.read_key(), timeout=3) == "i"
        assert await asyncio.wait_for(keys.read_key(), timeout=3) == "\r"
    finally:
        # 先关 master 让读线程的 os.read 返回 EOF，再关 slave，否则关闭 slave
        # 会等阻塞中的读线程，测试卡死。
        os.close(master)
        keys.close()
        stream.close()


def test_simple_runs_line_repl_over_pipe() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--simple",
            "--model",
            "faux/faux-1",
            "--script",
            "fixtures/scripts/repl.json",
            "--no-session",
        ],
        input="/quit\n",
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "braid 0.1.0" in result.stdout
