"""CLI 启动方式：默认交互、带任务启动、非交互单发与显式模式。

真进程跑 faux 脚本，验证的是进程边界上能观察到的行为：有没有进入 REPL、
启动任务有没有先发出去、``-p`` 是否发完即退、显式 ``--mode text`` 是否保持旧契约。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"
ANSWER = "你好！我是 Braid 的 faux 模型。"


def run_cli(*args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--model",
            "faux/faux-1",
            "--script",
            str(HELLO),
            "--no-session",
            *args,
        ],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=60.0,
    )


def test_braid_without_arguments_opens_interactive_session() -> None:
    result = run_cli(stdin="/quit\n")
    assert result.returncode == 0, result.stderr
    assert "braid 0.1.1 · faux/faux-1" in result.stdout
    assert "输入 /help 查看命令" in result.stdout
    assert "再见" in result.stdout


def test_braid_with_task_sends_it_before_waiting_for_input() -> None:
    result = run_cli("你好", stdin="/quit\n")
    assert result.returncode == 0, result.stderr
    assert ANSWER in result.stdout
    assert "再见" in result.stdout


def test_print_mode_still_prints_and_exits() -> None:
    result = run_cli("-p", "你好")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{ANSWER}\n"


def test_print_mode_without_task_reads_piped_stdin() -> None:
    result = run_cli("-p", stdin="来自管道的问题\n")
    assert result.returncode == 0, result.stderr
    assert ANSWER in result.stdout


def test_explicit_text_mode_without_prompt_keeps_usage_error() -> None:
    result = run_cli("--mode", "text")
    assert result.returncode == 1
    assert "没有提供提示" in result.stderr


def test_theme_option_is_accepted_in_default_interactive_mode() -> None:
    result = run_cli("--theme", "dark", stdin="/quit\n")
    assert result.returncode == 0, result.stderr
    assert "braid 0.1.1 · faux/faux-1" in result.stdout


def test_auto_theme_is_accepted_and_is_the_default() -> None:
    result = run_cli("--theme", "auto", stdin="/quit\n")
    assert result.returncode == 0, result.stderr
    assert "braid 0.1.1 · faux/faux-1" in result.stdout
    default = run_cli(stdin="/quit\n")
    assert default.returncode == 0, default.stderr
    assert "braid 0.1.1 · faux/faux-1" in default.stdout


def test_braid_theme_env_is_accepted() -> None:
    import os

    env = {**os.environ, "BRAID_THEME": "light"}
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--model",
            "faux/faux-1",
            "--script",
            str(HELLO),
            "--no-session",
            "--theme",
            "auto",
        ],
        input="/quit\n",
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=env,
        timeout=60.0,
    )
    assert result.returncode == 0, result.stderr
    assert "braid 0.1.1 · faux/faux-1" in result.stdout


def test_unknown_theme_reports_a_usage_error() -> None:
    result = run_cli("--theme", "solarized")
    assert result.returncode == 1
    assert "theme" in result.stderr.lower()
