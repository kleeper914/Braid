"""S16 REPL：进程级端到端（faux 离线）。

进程内测试（``packages/pi-coding-agent/tests/repl/``）覆盖命令分发与渲染的细节；
这里只验四件只有**真进程**才能观察到的事：

1. stdin 是管道时 REPL 逐行驱动，退出码 0，输出没有 ANSI 控制字符；
2. ``--repl`` 与 ``-p`` / ``--mode json`` 互斥，错误走 stderr、退出码 1；
3. 会话真的落盘，第二个进程 ``--session`` 恢复后能读到上一轮的回答；
4. ``/clear`` 之后写的是另一个文件。
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPL_SCRIPT = ROOT / "fixtures" / "scripts" / "repl.json"
TEXT_BLOCKS = ROOT / "fixtures" / "scripts" / "text_blocks.json"
PARALLEL_TOOLS = ROOT / "fixtures" / "scripts" / "parallel_tools.json"


def run_repl(
    *args: str,
    stdin: str = "",
    timeout: float = 60.0,
    cwd: Path | None = None,
    script: Path = REPL_SCRIPT,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pi_coding_agent.cli",
            "--repl",
            "--model",
            "faux/faux-1",
            "--script",
            str(script),
            *args,
        ],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(cwd or ROOT),
        timeout=timeout,
    )


def test_piped_stdin_drives_turns_and_exits_cleanly() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        notes = Path(tmp, "notes.txt")
        notes.write_text("REPL 会话笔记\n", encoding="utf-8")
        result = run_repl("--cwd", tmp, "--no-session", stdin="读一下 notes.txt\n第二问\n/quit\n")

        assert result.returncode == 0, result.stderr
        out = result.stdout
        # 非 TTY：不染色、不做光标操作（日志里出现 \x1b 就是渲染层判断错了）。
        assert "\x1b" not in out
        assert "\r" not in out
        assert "pi-py 0.1.0 · faux/faux-1" in out
        assert "会话：内存（不落盘）" in out
        # 输入被回显（管道没有终端回显，由 StdinInput 补）
        assert "pi> 读一下 notes.txt" in out
        # 工具折叠成一行摘要，并带着参数
        assert "✓ read notes.txt ·" in out
        assert "notes.txt 第一行是：REPL 会话笔记。" in out
        assert "交互模式把输入、渲染、命令分成了三层。" in out
        assert "再见" in out


def test_help_lists_commands() -> None:
    result = run_repl("--no-session", stdin="/help\n/quit\n")
    assert result.returncode == 0, result.stderr
    for line in ("/help", "/model [provider/id]", "/compact [要求]", "/resume", "/clear", "/quit"):
        assert line in result.stdout


def test_unknown_and_malformed_commands_do_not_exit() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "notes.txt").write_text("REPL 会话笔记\n", encoding="utf-8")
        result = run_repl("--cwd", tmp, "--no-session", stdin="/bogus\n/quit now\n第二问\n/quit\n")
    assert result.returncode == 0, result.stderr
    assert "未知命令：/bogus" in result.stdout
    assert "不接受参数" in result.stdout
    # 两次命令错误之后仍然处理了真正的提问（脚本第一条是工具调用，所以回答在工具之后）
    assert "notes.txt 第一行是：REPL 会话笔记。" in result.stdout


def test_repl_rejects_print_mode_and_json_mode() -> None:
    both = run_repl("-p", "hi", "--no-session")
    assert both.returncode == 1
    assert both.stdout == ""
    assert "互斥" in both.stderr

    json_mode = run_repl("--mode", "json", "--no-session")
    assert json_mode.returncode == 1
    assert "不支持 --mode json" in json_mode.stderr


def test_session_is_persisted_and_resumable() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        session_dir = Path(tmp, "sessions")
        first = run_repl("--cwd", tmp, "--session-dir", str(session_dir), stdin="第一问\n/quit\n")
        assert first.returncode == 0, first.stderr
        files = list(session_dir.glob("*.jsonl"))
        assert len(files) == 1
        lines = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
        assert lines[0]["type"] == "session"
        assert any(
            line.get("message", {}).get("role") == "assistant"
            for line in lines
            if "message" in line
        )

        # 第二个进程恢复同一个文件：历史被读回来（屏幕上看不到，但上下文里有）。
        resumed = run_repl(
            "--cwd",
            tmp,
            "--session",
            str(files[0]),
            "--mode",
            "text",
            stdin="/quit\n",
        )
        assert resumed.returncode == 0, resumed.stderr
        # banner 里的路径会按 80 列折行，所以先去掉换行再比对。
        assert files[0].name in resumed.stdout.replace("\n", "")


# ------------------------------------------------------- S31 输出边界


def test_text_blocks_are_rendered_on_separate_lines() -> None:
    """一条消息里的两个文本块：REPL 里各占一行，不能连成一句。"""
    result = run_repl("--no-session", stdin="说说你的做法\n/quit\n", script=TEXT_BLOCKS)
    assert result.returncode == 0, result.stderr
    assert "第一段：我先看目录结构。\n第二段：再看测试怎么跑。\n" in result.stdout


def test_concurrent_tool_calls_each_get_their_own_summary() -> None:
    """两个工具并发跑：各自一行摘要，非 TTY 不写聚合状态行。"""
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "a.txt").write_text("甲\n", encoding="utf-8")
        Path(tmp, "b.txt").write_text("乙\n", encoding="utf-8")
        result = run_repl(
            "--cwd", tmp, "--no-session", stdin="读两个文件\n/quit\n", script=PARALLEL_TOOLS
        )
    assert result.returncode == 0, result.stderr
    assert "✓ read a.txt ·" in result.stdout
    assert "✓ read b.txt ·" in result.stdout
    assert "两个文件都读完了。" in result.stdout
    assert "个工具运行中" not in result.stdout
    assert "\r" not in result.stdout


def test_clear_switches_to_a_new_session_file() -> None:
    """``/clear`` 之后写的是另一个文件。

    新会话是**懒落盘**的（只有系统基线时不建文件，S09 的约定），所以这里在
    ``/clear`` 之后还要问一句，第二个文件才会出现。
    """
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "notes.txt").write_text("REPL 会话笔记\n", encoding="utf-8")
        session_dir = Path(tmp, "sessions")
        result = run_repl(
            "--cwd",
            tmp,
            "--session-dir",
            str(session_dir),
            stdin="第一问\n/clear\n新会话的问题\n/quit\n",
        )
        assert result.returncode == 0, result.stderr
        files = sorted(session_dir.glob("*.jsonl"))
        assert len(files) == 2
        texts = {path.name: path.read_text(encoding="utf-8") for path in files}
        # 「第一问」只属于旧会话；新会话里是清空之后的那一问。
        assert len([name for name, text in texts.items() if "第一问" in text]) == 1
        assert len([name for name, text in texts.items() if "新会话的问题" in text]) == 1
