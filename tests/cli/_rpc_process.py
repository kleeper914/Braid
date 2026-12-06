"""RPC 子进程驱动：给 ``tests/cli`` 下的进程级用例共用。

这是测试辅助模块（文件名不以 ``test_`` 开头），pytest 不会收集它。

两个设计点：

- **stdout 用后台线程泵进队列**。``select`` 与 ``TextIOWrapper`` 的预读会互相
  打脸：有缓冲数据时 select 仍报不可读，于是"等一条记录"会莫名超时。队列没有
  这个问题，而且天然带超时。
- **一条记录一行**。读出来立刻 ``json.loads``，解析失败就让测试炸在原地——RPC
  的 framing 一旦坏了，后面所有断言都没有意义。
"""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"
SLOW = ROOT / "fixtures" / "scripts" / "slow.json"

#: 一条记录的等待上限。faux 是确定性的；真实端点由各用例自己放宽。
RECORD_TIMEOUT = 30.0


class RpcProcess:
    """一个以 ``--mode`` 驱动的 CLI 子进程（默认 RPC）。

    ``args`` 是传给 CLI 的额外参数，会排在 ``--mode <mode>`` 之后；模型与脚本由
    调用方决定，因为这个驱动同时服务 faux 用例与真实端点用例。

    ``mode="json"`` 时同一个驱动也能测 print 模式：stdout 依旧是"一行一条 JSON"，
    只是不接受命令，提示从命令行给。
    """

    def __init__(self, *args: str, timeout: float = RECORD_TIMEOUT, mode: str = "rpc") -> None:
        # 子进程默认继承父进程的 ``BRAID_AGENT_DIR``；没有设置时给它一份临时目录，
        # 避免并发用例共用真实 ``~/.braid`` 里的 MCP 配置与缓存。
        self._agent_dir = tempfile.TemporaryDirectory(prefix="braid-rpc-agent-")
        env = os.environ.copy()
        env.setdefault("BRAID_AGENT_DIR", self._agent_dir.name)
        self.process = subprocess.Popen(
            [sys.executable, "-m", "braid_coding_agent.cli", "--mode", mode, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=str(ROOT),
            env=env,
        )
        self.timeout = timeout
        self.records: list[dict[str, Any]] = []
        self.stderr: list[str] = []
        self._lines: queue.Queue[str | None] = queue.Queue()
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

    # -------------------------------------------------------------- 管道

    def _pump_stdout(self) -> None:
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def _pump_stderr(self) -> None:
        assert self.process.stderr is not None
        for line in self.process.stderr:
            self.stderr.append(line)

    def send(self, command: dict[str, Any]) -> None:
        self.send_raw(json.dumps(command, ensure_ascii=False) + "\n")

    def send_raw(self, text: str) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(text)
        self.process.stdin.flush()

    def read(self, timeout: float | None = None) -> dict[str, Any]:
        line = self._lines.get(timeout=self.timeout if timeout is None else timeout)
        if line is None:
            raise EOFError(f"RPC 进程提前退出，stderr：{''.join(self.stderr)}")
        record: dict[str, Any] = json.loads(line)
        self.records.append(record)
        return record

    def read_until(self, predicate: Any, timeout: float | None = None) -> dict[str, Any]:
        """读到第一条满足 ``predicate`` 的记录（含它）。"""
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while (remaining := deadline - time.monotonic()) > 0:
            record = self.read(timeout=remaining)
            if predicate(record):
                return record
        raise TimeoutError("等待的记录没有出现")

    def read_for(self, seconds: float) -> list[dict[str, Any]]:
        """在 ``seconds`` 内读到 EOF 或超时为止，返回期间收到的记录。"""
        deadline = time.monotonic() + seconds
        collected: list[dict[str, Any]] = []
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                collected.append(self.read(timeout=remaining))
            except (TimeoutError, queue.Empty, EOFError):
                break
        return collected

    # ------------------------------------------------------------ 生命周期

    def close(self) -> int:
        """关 stdin（= 请求退出）并等进程结束，返回退出码。"""
        assert self.process.stdin is not None
        self.process.stdin.close()
        code = self.process.wait(timeout=self.timeout * 2)
        self._drain()
        self._agent_dir.cleanup()
        return code

    def close_stdin(self) -> None:
        """只关 stdin、不等退出。

        print 模式在 ``sys.stdin`` 不是终端时会先把它读到 EOF 再发请求，管道一直
        开着就永远等不到那次请求。
        """
        assert self.process.stdin is not None
        self.process.stdin.close()

    def signal(self, signum: int = signal.SIGTERM) -> None:
        """给子进程发一个信号。真实信号只能由操作系统投递，进程内测试替代不了。"""
        self.process.send_signal(signum)

    def wait(self, timeout: float | None = None) -> int:
        """等进程退出并返回退出码（不关 stdin），顺手把管道里剩下的记录读完。

        进程退出与读线程把最后几行塞进队列之间有一个时间差：信号退出时最后写出的
        恰好是 ``agent_settled`` 这类收尾事件，不等就断言会漏。
        """
        code = self.process.wait(timeout=self.timeout if timeout is None else timeout)
        self._drain()
        self._agent_dir.cleanup()
        return code

    def _drain(self) -> None:
        """把 stdout 泵线程剩下的行读完（遇到 EOF 哨兵或超时为止）。"""
        deadline = time.monotonic() + self.timeout
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                return
            if line is None:
                return
            self.records.append(json.loads(line))

    def kill(self) -> None:
        self.process.kill()
        self.process.wait(timeout=self.timeout)
        self._agent_dir.cleanup()


def types(records: list[dict[str, Any]]) -> list[str]:
    return [str(record.get("type")) for record in records]


def assistant_messages(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """转录里所有助手消息（取 ``message_end`` 里的权威版本）。"""
    return [
        record["message"]
        for record in records
        if record.get("type") == "message_end" and record["message"]["role"] == "assistant"
    ]


def text_of(message: dict[str, Any]) -> str:
    return "".join(
        block.get("text", "") for block in message["content"] if block.get("type") == "text"
    )
