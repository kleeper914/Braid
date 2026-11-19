"""``braid serve`` 子进程驱动：给 ``tests/serve`` 下的进程级用例共用。

文件名不以 ``test_`` 开头，pytest 不会收集它。

启动行是 stdout 上的一行 JSON（见 ``server/run.py``）。测试必须从它拿端口：
``--port 0`` 由系统分配，写死端口会在并行跑测试时撞车。

stderr 用后台线程泵走：服务端会把访问日志与警告写到那里，管道写满会让子进程
阻塞在日志上，看起来像"服务卡住了"。
"""

from __future__ import annotations

import json
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[2]
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"
SLOW = ROOT / "fixtures" / "scripts" / "slow.json"

#: 启动行的等待上限。模型加载与 MCP 连接都在这一步之前完成。
START_TIMEOUT = 60.0


class ServeProcess:
    """一个跑在子进程里的 HTTP 服务。

    ``args`` 是传给 ``braid serve`` 的额外参数，模型与 faux 脚本由调用方决定。
    """

    def __init__(
        self,
        *args: str,
        token: str | None = "test-token",
        env: dict[str, str] | None = None,
    ) -> None:
        command = [sys.executable, "-m", "braid_coding_agent.cli", "serve"]
        if token is not None:
            command.extend(["--token", token])
        command.extend(args)
        self.token = token
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=str(ROOT),
            env=env,
        )
        self._lines: queue.Queue[str | None] = queue.Queue()
        self.stderr: list[str] = []
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()
        self.info = self._read_startup()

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

    def _read_startup(self) -> dict[str, Any]:
        try:
            line = self._lines.get(timeout=START_TIMEOUT)
        except queue.Empty:
            self.kill()
            raise TimeoutError(f"服务端没有打印启动行，stderr：{''.join(self.stderr)}") from None
        if line is None:
            raise RuntimeError(f"服务端提前退出，stderr：{''.join(self.stderr)}")
        info = json.loads(line)
        if info.get("type") != "listening":
            raise AssertionError(f"启动行形状不对: {line!r}")
        return info

    # ------------------------------------------------------------ 客户端

    @property
    def url(self) -> str:
        return str(self.info["url"])

    @property
    def port(self) -> int:
        return int(self.info["port"])

    def client(self) -> httpx.Client:
        """不带令牌的原始客户端，供认证与错误形状的用例使用。"""
        return httpx.Client(base_url=self.url, timeout=30.0)

    def authed(self) -> httpx.Client:
        """带令牌的原始客户端。"""
        return httpx.Client(
            base_url=self.url,
            timeout=30.0,
            headers={"Authorization": f"Bearer {self.token}"} if self.token else {},
        )

    # ------------------------------------------------------------ 生命周期

    def __enter__(self) -> ServeProcess:
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    def stop(self) -> int:
        """发 SIGTERM 并等退出，返回退出码。"""
        if self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
        code = self.process.wait(timeout=30)
        time.sleep(0.05)
        return code

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=30)

    def stderr_text(self) -> str:
        return "".join(self.stderr)
