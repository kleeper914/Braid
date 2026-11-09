"""会话文件锁：两个真实进程抢同一个会话文件。

进程内用例在 ``packages/braid-coding-agent/tests/session/test_lock.py``；这里只验
**真子进程**才能观察到的事：

1. 一个进程占着会话文件时，第二个进程（print / RPC 两种入口）在装配阶段退出码 1，
   stderr 里有占用者 pid 与"同一个会话文件同一时刻只能有一个写入者"；
2. 被拒的那次不碰文件：字节完全不变；
3. 占用者退出之后同一份文件立刻可以继续写；
4. 进程被 ``SIGKILL`` 打死也不留死锁：锁由内核在描述符关闭时释放。
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from _rpc_process import HELLO, ROOT

from braid_ai.types import UserMessage
from braid_coding_agent.session import SessionManager

HOLDER = Path(__file__).resolve().parent / "_session_holder.py"


def make_session(tmp: Path) -> Path:
    """用库造一个已经有对话的会话文件，写完立刻放手（代表"上一个进程退出了"）。"""
    manager = SessionManager.create("/proj", str(tmp / "sessions"))
    manager.append_message(UserMessage(timestamp=1_760_000_000_000, content="上一轮"))
    path = manager.get_session_file()
    assert path is not None
    manager.release_lock()
    return Path(path)


@dataclass
class Holder:
    """占着锁的子进程。"""

    process: subprocess.Popen[str]
    pid: int

    def release(self) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write("\n")
        self.process.stdin.flush()
        self.process.stdin.close()
        assert self.process.wait(timeout=30) == 0

    def kill(self) -> None:
        self.process.kill()
        self.process.wait(timeout=30)


def hold(session_file: Path) -> Holder:
    """起一个占着锁的进程，等到它打出 ``READY <pid>`` 再返回。"""
    process = subprocess.Popen(
        [sys.executable, str(HOLDER), str(session_file)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(ROOT),
    )
    assert process.stdout is not None
    line = process.stdout.readline()
    assert line.startswith("READY "), f"持有者没起来：{line!r}"
    return Holder(process=process, pid=int(line.split()[1]))


def run_print(session_file: Path, prompt: str = "追加一句") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--session",
            str(session_file),
            "-p",
            prompt,
            "--model",
            "faux/faux-1",
            "--script",
            str(HELLO),
        ],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=60,
    )


def test_second_process_is_refused_and_names_the_holder(tmp_path: Path) -> None:
    session_file = make_session(tmp_path)
    before = session_file.read_bytes()
    holder = hold(session_file)
    try:
        result = run_print(session_file)

        assert result.returncode == 1
        assert result.stdout == ""
        assert "同一个会话文件同一时刻只能有一个写入者" in result.stderr
        assert f"进程 {holder.pid}" in result.stderr
        assert str(session_file) in result.stderr
        # 被拒的那次不写文件：字节与占用者打开时完全一样。
        assert session_file.read_bytes() == before
    finally:
        holder.release()

    # 占用者退出后锁自动释放，同一个文件可以继续写。
    after = run_print(session_file)
    assert after.returncode == 0, after.stderr
    assert len(session_file.read_bytes()) > len(before)


def test_rpc_mode_is_refused_at_startup(tmp_path: Path) -> None:
    """RPC 也在装配阶段停下：协议流上一行都不该出现。"""
    session_file = make_session(tmp_path)
    holder = hold(session_file)
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "braid_coding_agent.cli",
                "--mode",
                "rpc",
                "--session",
                str(session_file),
                "--model",
                "faux/faux-1",
                "--script",
                str(HELLO),
            ],
            input="",
            capture_output=True,
            text=True,
            cwd=str(ROOT),
            timeout=60,
        )
    finally:
        holder.release()

    assert result.returncode == 1
    assert result.stdout == ""
    assert "同一个会话文件同一时刻只能有一个写入者" in result.stderr


def test_a_killed_holder_does_not_leave_a_stale_lock(tmp_path: Path) -> None:
    """``SIGKILL`` 之后锁文件还在，但锁已经由内核释放——不存在"死进程占着不放"。"""
    session_file = make_session(tmp_path)
    holder = hold(session_file)
    holder.kill()

    assert session_file.with_name(session_file.name + ".lock").exists()
    result = run_print(session_file)
    assert result.returncode == 0, result.stderr


def test_lock_file_sits_next_to_the_session_and_records_the_pid(tmp_path: Path) -> None:
    session_file = make_session(tmp_path)
    holder = hold(session_file)
    try:
        lock_path = session_file.with_name(session_file.name + ".lock")
        assert lock_path.exists()
        assert str(holder.pid) in lock_path.read_text(encoding="utf-8")
    finally:
        holder.release()
