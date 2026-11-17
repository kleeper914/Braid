"""REPL：上下文占用与会话状态呈现的进程级端到端（faux 离线）。

进程内测试（``packages/braid-coding-agent/tests/``）固定数据结构与渲染细节；这里验
四件只有真进程能观察到的事：

1. ``/status`` 与 ``/context`` 从"未知命令"变成可用命令；
2. 两次请求之后 ``/status`` 的累计用量与会话文件里的助手 usage 逐项相等；
3. 预置一份 60k token 上下文，``/context`` 给出触发线与剩余空间；
4. 非 TTY 输出没有 ANSI 控制字符，也没有只在 TTY 出现的常驻状态行；
5. 上下文接近触发线时，来自会话层的提示事件真的出现在终端上。
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from braid_ai import FakeClock, Usage
from braid_ai.types import AssistantMessage, TextContent, UserMessage
from braid_coding_agent.session import SessionManager

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "fixtures" / "scripts" / "hello.json"
TWO_PROMPTS_SCRIPT = ROOT / "fixtures" / "scripts" / "two_prompts.json"
T0 = 1_760_000_000_000


@pytest.fixture(autouse=True)
def _isolated_agent_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """隔离全局配置根：开发机上的用户技能会注册 skill 工具，工具数不再是固定值。"""
    monkeypatch.setenv("BRAID_AGENT_DIR", str(tmp_path / "agent"))


def run_repl(
    *args: str, stdin: str = "", cwd: Path | None = None, timeout: float = 180.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--repl",
            "--model",
            "faux/faux-1",
            "--script",
            str(SCRIPT),
            *args,
        ],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(cwd or ROOT),
        timeout=timeout,
    )


def write_session(
    directory: Path,
    *,
    usage: Usage | None = None,
    long_user: str | None = None,
) -> Path:
    """用会话管理器写一份可恢复的会话文件。

    ``usage`` 直接写进最后一条助手消息：真实 Provider 的自报用量是上下文估算的
    主数据源，这样构造 60k 上下文不需要在终端里敲几十万字符。``long_user`` 用于
    让 faux 的下一轮请求自己算出接近阈值的用量。
    """
    clock = FakeClock(now=T0, monotonic=0)
    manager = SessionManager.create(str(directory), str(directory / "sessions"), clock=clock)
    manager.append_message(UserMessage(timestamp=T0, content=long_user or "预置问题"))
    manager.append_message(
        AssistantMessage(
            timestamp=T0,
            content=[TextContent(text="预置回答")],
            api="faux",
            provider="faux",
            model="faux-1",
            stop_reason="stop",
            usage=usage or Usage(input=10, output=2, total_tokens=12),
        )
    )
    path = manager.get_session_file()
    assert path is not None
    return Path(path)


def assistant_usages(session_file: Path) -> list[dict[str, int]]:
    records = [json.loads(line) for line in session_file.read_text(encoding="utf-8").splitlines()]
    return [
        record["message"]["usage"]
        for record in records
        if record.get("type") == "message" and record.get("message", {}).get("role") == "assistant"
    ]


# ------------------------------------------------------------------ 命令注册


def test_status_and_context_are_registered_commands() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        result = run_repl("--cwd", tmp, "--no-session", stdin="/status\n/context\n/help\n/quit\n")
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "未知命令" not in out
    assert "会话状态：" in out
    assert "上下文状态：" in out
    assert "/status" in out
    assert "/context" in out


def test_alias_ctx_points_at_context() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        result = run_repl("--cwd", tmp, "--no-session", stdin="/ctx\n/quit\n")
    assert result.returncode == 0, result.stderr
    assert "上下文状态：" in result.stdout
    assert "未知命令" not in result.stdout


# ------------------------------------------------------------------ 验收 1


def test_status_matches_the_usage_written_into_the_session_file() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        session_dir = work / "sessions"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "braid_coding_agent.cli",
                "--repl",
                "--model",
                "faux/faux-1",
                "--script",
                str(TWO_PROMPTS_SCRIPT),
                "--cwd",
                str(work),
                "--session-dir",
                str(session_dir),
            ],
            input="第一问\n第二问\n/status\n/quit\n",
            capture_output=True,
            text=True,
            cwd=str(ROOT),
            timeout=180.0,
        )
        assert result.returncode == 0, result.stderr
        files = list(session_dir.glob("*.jsonl"))
        assert len(files) == 1
        usages = assistant_usages(files[0])
        assert len(usages) == 2

    out = result.stdout
    total_input = sum(item["input"] for item in usages)
    total_output = sum(item["output"] for item in usages)
    total_tokens = sum(item["totalTokens"] for item in usages)
    assert f"累计用量：输入 {total_input} · 输出 {total_output}" in out
    assert f"合计 {total_tokens} tokens" in out
    assert "累计费用：$0.0000" in out
    assert "占用：" in out and "tokens（usage " in out
    assert "自动压缩：开 · 预留 16384 · 触发线 111616 tokens" in out
    # S40 起 task 也进默认工具集：内建十件套。
    assert "工具：12 个" in out


# ------------------------------------------------------------------ 验收 2


def test_60k_context_shows_the_threshold_and_the_remaining_space() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        session_file = write_session(work, usage=Usage(input=60_000, output=0, total_tokens=60_000))
        result = run_repl(
            "--cwd",
            str(work),
            "--session",
            str(session_file),
            stdin="/context\n/quit\n",
        )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "窗口 128000 tokens" in out
    assert "占用：60000 tokens（usage 60000 + 估算 0） · 46.9%" in out
    assert "自动压缩：开 · 预留 16384 · 触发线 111616 tokens · 剩余 51616 tokens" in out
    # /context 只讲上下文，不讲账单与工具。
    assert "累计用量" not in out
    assert "工具：" not in out


# ------------------------------------------------------------------ 验收 4


def test_non_tty_output_has_no_ansi_and_no_status_line() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        result = run_repl("--cwd", tmp, "--no-session", stdin="第一问\n/status\n/context\n/quit\n")
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "\x1b" not in out
    assert "\r" not in out
    # 常驻状态行的形状是 "model · tokens/window · $cost"，非 TTY 下不出现。
    assert " · $0.0000" not in out


# ------------------------------------------------------------------ 提示事件


def test_context_warning_is_printed_when_the_threshold_is_near() -> None:
    """长历史让 faux 自报约 100k input token，剩余空间跌破触发线的 20%。

    40 万字符除以 4 约 10 万 token，落在"未越过触发线但已接近"的区间，因此
    只发提示、不触发自动压缩。
    """
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        session_file = write_session(work, long_user="x" * 400_000)
        result = run_repl(
            "--cwd",
            str(work),
            "--session",
            str(session_file),
            stdin="短问题\n/quit\n",
            timeout=240.0,
        )
    assert result.returncode == 0, result.stderr
    assert "[注意] 上下文接近自动压缩" in result.stdout
    assert "距触发线 111616" in result.stdout
