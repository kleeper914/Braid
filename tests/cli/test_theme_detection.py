"""主题自动探测的进程级验证：用伪终端模拟终端的 OSC 11 应答。

单元测试用注入的 probe 覆盖了解析与选择；这里补上真的 tcgetattr / raw 模式路径，
确认"深色背景拿深色配色、浅色背景拿浅色配色"在真实终端 I/O 上成立。
"""

from __future__ import annotations

import os
import pty
import re
import select
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"
DARK_MUTED = "139;148;158"  # #8b949e
LIGHT_MUTED = "107;114;128"  # #6b7280


def _run_with_background(osc_reply: str) -> str:
    """起一个带伪终端的 CLI，在它发 OSC 11 查询时回一段背景色。"""
    if sys.platform == "win32":
        pytest.skip("伪终端与 termios 在 Windows 上不可用")

    pid, fd = pty.fork()
    if pid == 0:
        os.execv(
            sys.executable,
            [
                sys.executable,
                "-m",
                "braid_coding_agent.cli",
                "--simple",
                "--no-session",
                "--no-context-files",
                "--no-mcp",
                "--script",
                str(HELLO),
                "--cwd",
                str(ROOT),
            ],
        )

    # 应答在子进程发出查询之前就写进主端：终端驱动会把它留在输入队列里，
    # 子进程切到 raw 模式后直接读到。这样测试不依赖父进程在 150ms 探测窗口内
    # 被调度，并行全量任务下不会因为调度延迟错过应答。
    os.write(fd, f"\x1b]11;rgb:{osc_reply}\x07".encode())

    output = b""
    queried = False
    quit_sent = False
    deadline = time.time() + 15
    while time.time() < deadline:
        readable, _, _ = select.select([fd], [], [], 0.05)
        if readable:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            output += chunk
        if not queried and b"\x1b]11;?" in output:
            queried = True
        if queried and not quit_sent and b"braid>" in output:
            time.sleep(0.2)
            os.write(fd, b"/quit\n")
            quit_sent = True
        if quit_sent:
            break
    with suppress(OSError):
        os.close(fd)
    with suppress(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    return output.decode("utf-8", "replace")


def _colors(text: str) -> set[str]:
    return set(re.findall(r"\x1b\[38;2;(\d+;\d+;\d+)m", text))


@pytest.mark.filterwarnings("ignore:This process .* forkpty:DeprecationWarning")
def test_dark_background_selects_the_dark_palette() -> None:
    output = _run_with_background("1f1f/1f1f/2828")
    colors = _colors(output)
    assert DARK_MUTED in colors
    assert LIGHT_MUTED not in colors


@pytest.mark.filterwarnings("ignore:This process .* forkpty:DeprecationWarning")
def test_light_background_selects_the_light_palette() -> None:
    output = _run_with_background("f7f7/f8f8/fafa")
    colors = _colors(output)
    assert LIGHT_MUTED in colors
    assert DARK_MUTED not in colors


def test_explicit_theme_skips_the_osc_query() -> None:
    """显式 --theme 时不查询终端，避免读 stdin 抢走用户输入。"""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--theme",
            "dark",
            "--model",
            "faux/faux-1",
            "--script",
            str(HELLO),
            "--no-session",
            "-p",
        ],
        input="你好\n",
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=60.0,
    )
    assert result.returncode == 0, result.stderr
