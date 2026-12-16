"""全屏 TUI 的真实 pty 端到端契约。

在伪终端里跑 ``braid --tui --model faux/faux-1``，断言输入框提示、Enter 提交、
进入/退出 alternate screen 与 Ctrl+D 退出码。视图细节由无头测试覆盖。
"""

from __future__ import annotations

import fcntl
import json
import os
import pty
import select
import shutil
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "fixtures"
STARTED = b"\x1b[?1049h"
#: 伪终端默认 0 行 0 列，程序会退回 80x24；显式给高一点的窗口，
#: 让会话记录里的工具行与回答同时可见。
PTY_ROWS = 40
PTY_COLUMNS = 100


def _run_tui_in_pty(
    *,
    first_keys: bytes,
    exit_after: bytes | None = None,
    hold_seconds: float = 0.0,
    steps: tuple[tuple[bytes, bytes], ...] = (),
    script: str = "fixtures/scripts/hello.json",
    exit_keys: bytes = b"\x04",
    timeout: float = 15.0,
    permission_mode: str | None = None,
    resume_path: str | None = None,
    extra_args: tuple[str, ...] = (),
) -> tuple[int, bytes]:
    """进入 alternate screen 后发 first_keys。

    steps 是 (出现标记, 要发的键) 序列：标记在输出里出现后发对应键，用于驱动
    多段交互（例如打开选择框 → ↓ → Enter）。最后按 Ctrl+D 退出。
    resume_path 给了就用 ``--session`` 续接那份会话，否则 ``--no-session``。
    """
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(
            slave,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", PTY_ROWS, PTY_COLUMNS, 0, 0),
        )
        command = [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--tui",
            "--model",
            "faux/faux-1",
            "--script",
            script,
        ]
        if resume_path is None:
            command.append("--no-session")
        else:
            command.extend(["--session", resume_path])
        if permission_mode is not None:
            command.extend(["--permission-mode", permission_mode])
        command.extend(extra_args)
        process = subprocess.Popen(
            command,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=str(ROOT),
        )
        os.close(slave)
        output = bytearray()
        deadline = time.monotonic() + timeout
        first_sent = False
        exit_sent = False
        first_sent_at = 0.0
        step_index = 0
        step_at = 0.0
        while time.monotonic() < deadline:
            readable, _, _ = select.select([master], [], [], 0.2)
            if readable:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                output.extend(chunk)
            text = bytes(output)
            if not first_sent and STARTED in text:
                os.write(master, first_keys)
                first_sent = True
                first_sent_at = time.monotonic()
            if first_sent and step_index < len(steps):
                marker, keys = steps[step_index]
                if marker in text and time.monotonic() - step_at >= 0.25:
                    os.write(master, keys)
                    step_index += 1
                    step_at = time.monotonic()
            if first_sent and not exit_sent:
                steps_done = step_index == len(steps)
                held = time.monotonic() - first_sent_at >= hold_seconds
                ready = steps_done and held and (exit_after is None or exit_after in text)
                if ready:
                    os.write(master, exit_keys)
                    exit_sent = True
            if process.poll() is not None:
                while True:
                    readable, _, _ = select.select([master], [], [], 0.1)
                    if not readable:
                        break
                    try:
                        chunk = os.read(master, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
                break
        code = process.wait(timeout=timeout)
        return code, bytes(output)
    finally:
        os.close(master)


def test_tui_enters_and_leaves_alternate_screen_on_ctrl_d() -> None:
    code, output = _run_tui_in_pty(first_keys=b"")
    assert b"\x1b[?1049h" in output, "启动时应进入 alternate screen"
    assert b"\x1b[?1049l" in output, "退出时应恢复主屏幕"
    assert code == 0


def test_tui_shows_completion_popup_while_typing_slash() -> None:
    """输入 / 命令前缀时应立即弹出候选，选中项高亮，且不遮挡输入提示。"""
    _, output = _run_tui_in_pty(first_keys=b"/mod", hold_seconds=0.6)
    assert b"braid> " in output, "补全弹出时输入提示仍应可见"
    assert "命令补全".encode() in output, "应显示补全浮层"
    assert b"/model [provider/id]" in output, "应列出候选命令"
    assert b"/models" in output, "应列出候选命令"
    assert b"\x1b[?1049h" in output


def test_tui_wraps_input_in_visible_box() -> None:
    """输入框应像 Claude Code 那样用边框圈起来，标题与提示都在框内。"""
    _, output = _run_tui_in_pty(first_keys=b"", hold_seconds=0.4)
    assert "消息".encode() in output, "输入框应显示 消息 标题"
    # Frame 画出 ┌─┐ / └─┘ 边框（Vt100 里可能是 box drawing 字符）。
    assertions = [b"\xe2\x94\x8c", b"\xe2\x94\x94", b"\xe2\x94\x80"]  # ┌ └ ─
    assert any(mark in output for mark in assertions), "输入框应有可见边框"
    assert b"braid> " in output, "框内应保留 braid> 提示"


def test_tui_model_selection_dialog_navigates_and_closes() -> None:
    """/model 弹出选择框，↑↓ 切换高亮，Enter 确认后选择框关闭。"""
    _, output = _run_tui_in_pty(
        first_keys=b"/model\r",
        steps=(
            ("选择模型".encode(), b"\x1b[B"),  # 打开后 ↓ 选下一个
            (b"deepseek/deepseek-v4-pro", b"\r"),  # Enter 确认
        ),
        exit_after="模型切换".encode(),
        hold_seconds=0.4,
    )
    assert b"\x1b[?1049h" in output
    assert "选择模型".encode() in output, "应弹出模型选择框"
    assert "Enter 确认".encode() in output, "框内应给出操作键提示"
    assert b"deepseek/deepseek-flash" in output, "应列出模型候选"
    assert "模型切换".encode() in output, "Enter 应切换模型并给出反馈"


def test_tui_transcript_is_readable_and_scrollable() -> None:
    """思考可读无乱码，且工具/思考/输出都能随 PageUp 回滚查看。"""
    # 首条：发送提示；随后等待回答出现，按 PageUp 上滚，再退出。
    code, output = _run_tui_in_pty(
        first_keys="请读取 notes.txt\r".encode(),
        steps=((b"\xe5\x8d\x81\xe4\xb8\x80\xe8\xa1\x8c\xe5\x9b\x9e\xe7\xad\x94", b"\x1b[5~"),),
        script="fixtures/scripts/tui_transcript.json",
        hold_seconds=0.8,
    )
    assert b"braid> " in output
    assert "✻".encode() in output, "思考应以 ✻ 标记出现在会话记录"
    assert "先理解用户要读取文件".encode() in output, "思考内容应可读"
    assert "●".encode() in output and "⎿".encode() in output, "工具与结果应有层级标记"
    assert "第一行回答".encode() in output, "模型输出应在会话记录中"
    # 控制字节不会被当作可见文本：转义序列只出现在 CSI/OSC 指令位置，由
    # prompt_toolkit 的终端写入器产生；渲染层的片段在 test_tui_golden 里断言。
    assert b"\x1b[?1049h" in output
    assert code == 0


def test_tui_rewind_opens_history_picker(tmp_path: Path) -> None:
    """/rewind 回车弹出对话历史选择框，不把占位符填进输入行。"""
    target = tmp_path / "notes.jsonl"
    shutil.copy(FIXTURES / "sessions" / "notes.jsonl", target)
    code, output = _run_tui_in_pty(
        first_keys=b"",
        resume_path=str(target),
        steps=(("还剩三条".encode(), b"/rewind\r"),),
        exit_after="回退到哪一轮提问".encode(),
        extra_args=("--no-checkpoint",),
        hold_seconds=0.8,
    )
    assert "回退到哪一轮提问".encode() in output, "应弹出回退清单"
    assert "共 1 轮".encode() in output, "清单应列出可回退的轮次"
    assert "Enter 确认".encode() in output, "框内应给出操作键提示"
    assert "之后 2 条".encode() in output, "每一项应写明回退的代价"
    assert b"\x1b[?1049h" in output
    assert code == 0


def test_tui_shows_input_prompt_and_submit_with_enter() -> None:
    """输入框必须有可见提示，Enter 必须把消息交给会话。"""
    code, output = _run_tui_in_pty(first_keys="你好\r".encode(), exit_after="faux 模型".encode())
    assert b"braid> " in output, "输入框应显示 braid> 提示"
    assert "你好".encode() in output, "键入内容应回显"
    assert "faux 模型".encode() in output, "Enter 应提交消息并得到 faux 回答"
    assert b"\x1b[?1049l" in output, "退出时应恢复主屏幕"
    assert code == 0


def test_tui_approval_prompt_allows_once_and_runs_tool(tmp_path: Path) -> None:
    """权限请求以浮层出现，按 y 批准后工具真正执行。"""
    config = tmp_path / "ask.json"
    config.write_text(
        json.dumps({"permission": {"ask": ["Bash(echo braid-ok)"]}}),
        encoding="utf-8",
    )
    code, output = _run_tui_in_pty(
        first_keys="运行命令\r".encode(),
        steps=(("权限请求".encode(), b"y"),),
        script="fixtures/scripts/tui_approval.json",
        permission_mode="default",
        extra_args=("--config", str(config)),
        exit_after=b"braid-ok",
        hold_seconds=1.0,
    )
    assert "权限请求".encode() in output, "应弹出权限请求浮层"
    assert "允许一次".encode() in output, "浮层应列出批准选项"
    assert "命中规则".encode() in output, "浮层应说明命中的规则"
    assert b"braid-ok" in output, "批准后应执行命令并展示输出"
    assert code == 0


def test_tui_thinking_card_collapses_then_expands_with_ctrl_t() -> None:
    """思考是独立卡片：默认折叠末尾三行，Ctrl+T 展开全文。"""
    code, output = _run_tui_in_pty(
        first_keys="请读取 notes.txt\r".encode(),
        steps=(("第六行思考".encode(), b"\x14"),),
        script="fixtures/scripts/tui_long.json",
        exit_after="先理解用户要读取文件".encode(),
        hold_seconds=1.0,
    )
    assert "✻ 思考".encode() in output, "思考应渲染成独立卡片"
    assert "Ctrl+T 展开全文".encode() in output, "折叠卡片应提示展开键"
    assert "先理解用户要读取文件".encode() in output, "Ctrl+T 应展开被折叠的早期思考"
    assert code == 0


def test_tui_shows_activity_line_while_turn_runs() -> None:
    """回合进行中，状态栏与输入框之间出现 spinner、阶段与中断提示。"""
    code, output = _run_tui_in_pty(
        first_keys="跑一下\r".encode(),
        script="fixtures/scripts/tui_slow_tool.json",
        exit_after="命令已经执行完成。".encode(),
        hold_seconds=0.3,
    )
    assert "Ctrl+C 中断".encode() in output, "执行行应提示中断键"
    assert "执行 bash".encode() in output, "工具运行时应显示阶段与工具名"
    assert b"slow-done" in output, "工具执行完仍应展示结果"
    assert code == 0


def test_tui_starting_on_a_session_shows_its_history(tmp_path: Path) -> None:
    """``--session`` 启动时，记录区一开始就是那份会话的内容。"""
    target = tmp_path / "old.jsonl"
    shutil.copy(FIXTURES / "sessions" / "basic.jsonl", target)

    code, output = _run_tui_in_pty(
        first_keys=b"",
        resume_path=str(target),
        exit_after="换个思路".encode(),
        hold_seconds=0.5,
    )

    assert "帮我看看 README 的章节结构。".encode() in output, "应显示历史里的提问"
    assert "README 一共四章".encode() in output, "应显示历史里的回答"
    assert "放弃的那条分支概括如下".encode() in output, "回退留下的分支摘要应有标记"
    assert code == 0


def test_tui_resume_switches_and_shows_the_other_conversation(tmp_path: Path) -> None:
    """/resume 选出另一份会话后，屏幕上换成那份会话的完整记录。"""
    shutil.copy(FIXTURES / "sessions" / "basic.jsonl", tmp_path / "old.jsonl")
    shutil.copy(FIXTURES / "sessions" / "notes.jsonl", tmp_path / "notes.jsonl")

    code, output = _run_tui_in_pty(
        first_keys=b"/resume\r",
        resume_path=str(tmp_path / "old.jsonl"),
        steps=(("选择会话".encode(), b"\r"),),
        exit_after="还剩三条".encode(),
        hold_seconds=0.6,
    )

    assert "选择会话".encode() in output, "应弹出会话选择框"
    assert "查一下 TODOS 里还剩什么。".encode() in output, "应显示选中的那份会话的提问"
    assert "还剩三条：写测试、补文档、加示例。".encode() in output, "应显示那份会话的回答"
    assert code == 0
