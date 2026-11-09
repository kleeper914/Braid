"""信号收尾：``SIGTERM`` / ``SIGHUP`` 到达时会话必须收尾，而不是被直接打死。

三个模式各验一遍，全部用**真子进程 + 真信号**：进程内递送信号与内核投递是两件
不同的事，``os.kill`` 才是服务化部署里进程管理器做的事。

1. RPC 运行中收到 ``SIGTERM``：退出码 143，客户端仍收到 ``agent_settled``，
   会话文件每行都是合法 JSON，最后一条助手消息是 ``aborted``；
2. RPC 空闲时收到 ``SIGTERM``：同样 143，会话文件完好；
3. ``SIGHUP`` → 129；
4. print（``--mode json``）运行中收到 ``SIGTERM``：143 + ``aborted``；
5. REPL 停在输入上收到 ``SIGTERM``：143，不挂在原地；
6. 信号退出之后锁已经放开：同一个会话文件能在本进程重新打开。
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from _rpc_process import HELLO, ROOT, SLOW, RpcProcess

from braid_coding_agent.session import SessionManager

REPL_SCRIPT = ROOT / "fixtures" / "scripts" / "repl.json"

#: 信号驱动的退出码：128 + 信号编号。
SIGTERM_CODE = 143
SIGHUP_CODE = 129

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows 没有 SIGHUP，SIGTERM 的投递方式也不同"
)


def session_files(session_dir: Path) -> list[Path]:
    return sorted(session_dir.glob("*.jsonl"))


def parse_entries(path: Path) -> list[dict[str, object]]:
    """整份会话文件逐行解析——信号退出写坏任何一行，这里就会炸。"""
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def assistant_stop_reasons(entries: list[dict[str, object]]) -> list[str]:
    reasons: list[str] = []
    for entry in entries:
        message = entry.get("message")
        if isinstance(message, dict) and message.get("role") == "assistant":
            reasons.append(str(message.get("stopReason")))
    return reasons


def started_then_signal(rpc: RpcProcess, signum: int) -> int:
    """等一次 run 真的开始（第一批文本增量），再递信号并等它退出。"""
    rpc.send({"id": "p", "type": "prompt", "message": "说一段长话"})
    rpc.read_until(
        lambda record: (
            record.get("type") == "message_update"
            and record["assistantMessageEvent"]["type"] == "text_delta"
        )
    )
    rpc.signal(signum)
    return rpc.wait(timeout=60)


# ------------------------------------------------------------------ RPC


def test_sigterm_mid_run_settles_the_session_and_still_reports_settled(tmp_path: Path) -> None:
    session_dir = tmp_path / "sessions"
    rpc = RpcProcess(
        "--model", "faux/faux-1", "--script", str(SLOW), "--session-dir", str(session_dir)
    )
    try:
        code = started_then_signal(rpc, signal.SIGTERM)
    finally:
        if rpc.process.poll() is None:
            rpc.kill()

    assert code == SIGTERM_CODE
    # 客户端照样收到收尾事件：这正是修复前缺失的东西。
    types = [record.get("type") for record in rpc.records]
    assert "agent_settled" in types
    assert next(r for r in rpc.records if r["type"] == "agent_settled")["aborted"] is True

    (path,) = session_files(session_dir)
    entries = parse_entries(path)
    assert entries[0]["type"] == "session"
    assert assistant_stop_reasons(entries) == ["aborted"]
    # 锁随进程消失：同一份文件现在可以在本进程重新打开。
    reopened = SessionManager.open(str(path))
    assert reopened.get_entry_count() == len(entries) - 1
    reopened.release_lock()


def test_sigterm_while_idle_exits_with_143_and_keeps_the_file_readable(tmp_path: Path) -> None:
    session_dir = tmp_path / "sessions"
    rpc = RpcProcess(
        "--model", "faux/faux-1", "--script", str(HELLO), "--session-dir", str(session_dir)
    )
    try:
        rpc.send({"id": "s", "type": "get_state"})
        rpc.read_until(lambda record: record.get("id") == "s")
        rpc.signal(signal.SIGTERM)
        code = rpc.wait(timeout=60)
    finally:
        if rpc.process.poll() is None:
            rpc.kill()

    assert code == SIGTERM_CODE
    assert "agent_settled" not in [record.get("type") for record in rpc.records]
    # 空闲退出不写文件：这条会话只有一份系统基线，还没落盘。
    assert session_files(session_dir) == []


def test_sighup_maps_to_129(tmp_path: Path) -> None:
    session_dir = tmp_path / "sessions"
    rpc = RpcProcess(
        "--model", "faux/faux-1", "--script", str(SLOW), "--session-dir", str(session_dir)
    )
    try:
        code = started_then_signal(rpc, signal.SIGHUP)
    finally:
        if rpc.process.poll() is None:
            rpc.kill()

    assert code == SIGHUP_CODE
    (path,) = session_files(session_dir)
    assert assistant_stop_reasons(parse_entries(path)) == ["aborted"]


def test_stdin_eof_still_exits_zero() -> None:
    """加了信号处理不能改变原本的正常退出：关 stdin 仍然是 0。"""
    rpc = RpcProcess("--model", "faux/faux-1", "--script", str(HELLO), "--no-session")
    try:
        rpc.send({"id": "s", "type": "get_state"})
        rpc.read_until(lambda record: record.get("id") == "s")
    finally:
        code = rpc.close()

    assert code == 0


# ------------------------------------------------------------------ print


def test_print_mode_settles_after_sigterm(tmp_path: Path) -> None:
    session_dir = tmp_path / "sessions"
    rpc = RpcProcess(
        "-p",
        "说一段长话",
        "--model",
        "faux/faux-1",
        "--script",
        str(SLOW),
        "--session-dir",
        str(session_dir),
        mode="json",
    )
    try:
        # print 模式会先把管道 stdin 读到 EOF 再发请求。
        rpc.close_stdin()
        rpc.read_until(lambda record: record.get("type") == "agent_start")
        rpc.read_until(
            lambda record: (
                record.get("type") == "message_update"
                and record["assistantMessageEvent"]["type"] == "text_delta"
            )
        )
        rpc.signal(signal.SIGTERM)
        code = rpc.wait(timeout=60)
    finally:
        if rpc.process.poll() is None:
            rpc.kill()

    assert code == SIGTERM_CODE
    (path,) = session_files(session_dir)
    entries = parse_entries(path)
    assert assistant_stop_reasons(entries) == ["aborted"]


# ------------------------------------------------------------------ REPL


def test_repl_exits_on_sigterm_instead_of_hanging(tmp_path: Path) -> None:
    """交互界面停在输入上时收到 ``SIGTERM``：收尾之后按 143 退出，不留在原地。"""
    session_dir = tmp_path / "sessions"
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--repl",
            "--model",
            "faux/faux-1",
            "--script",
            str(REPL_SCRIPT),
            "--session-dir",
            str(session_dir),
            "--cwd",
            str(tmp_path),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(ROOT),
    )
    try:
        assert process.stdout is not None
        banner = process.stdout.readline()
        assert "braid" in banner, banner
        process.send_signal(signal.SIGTERM)
        code = process.wait(timeout=60)
    finally:
        if process.poll() is None:
            process.kill()

    assert code == SIGTERM_CODE
    assert process.stdout is not None
    rest = process.stdout.read()
    assert "收到 SIGTERM，正在收尾" in rest
