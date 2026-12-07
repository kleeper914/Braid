"""S44 CLI 接线：--tui / --simple 参数、互斥与默认模式判定。

进程端到端（真实终端的 raw mode）无法在管道里跑，这里验证"参数层"的契约：
--tui 需要真实终端、与 -p/--mode 互斥，--simple 走行式 REPL。全屏渲染与事件
驱动由包内 tests/modes/ 的脚本用例覆盖。
"""

from __future__ import annotations

import io
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from braid_coding_agent.cli import CliError, parse_args, run_cli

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
    """braid_tui 仍作为独立发布的差分渲染库随 workspace 安装，声明必须保留。"""
    pyproject = ROOT / "packages/braid-coding-agent/pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    dependencies = data["project"]["dependencies"]
    assert any(dep.startswith("braid-tui") for dep in dependencies)
    assert "braid-tui" in data["tool"]["uv"]["sources"]


def test_tui_session_enables_compaction() -> None:
    """TUI 是长驻会话，和 REPL/RPC 一样需要自动压缩。"""
    from braid_coding_agent.cli import session_uses_compaction

    assert session_uses_compaction(parse_args(["--tui"])) is True
    assert session_uses_compaction(parse_args(["--simple"])) is False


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
    assert "braid 0.1.1" in result.stdout
