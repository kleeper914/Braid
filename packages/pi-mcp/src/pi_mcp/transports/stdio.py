"""stdio 传输：把一个子进程当作 MCP 服务端，stdin/stdout 各占一端。

对应上游 ``pi/packages/mcp/src/transports/stdio.ts``。两条必须记住的规则：

1. **framing 是"一行一个 JSON"**，以 ``\\n`` 分帧（容忍行尾 ``\\r``），与 LSP 的
   ``Content-Length`` 头完全不同，混用是最常见的移植错误。
2. **stderr 必须截留**（尾部 64 KiB + 可选回调）：服务端把报错都写在 stderr，
   不截留的话，你只会看到"请求超时"，看不到原因。

关闭顺序（规范的退让链）：先关 stdin 让服务端自行退出 → 宽限期 500ms 后
SIGTERM → 再等 ``close_timeout_ms`` 后 SIGKILL。整个进程组一起杀，否则经
``npx``/``uvx`` 这类包装器启动的服务端会在包装器死后留下一群孤儿。

两条结束路径都会播报 close（至多一次）：进程自己崩溃（stdout 读到 EOF），
或调用方走 :meth:`close` 的退让链。待处理的请求由客户端在 close 事件里统一
标记失败——传输层不关心谁在等它。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
from collections.abc import Callable

from pi_ai.types import JsonValue
from pi_mcp.protocol import McpConnectionClosedError, parse_json_rpc_message
from pi_mcp.transports.base import DEFAULT_MAX_MESSAGE_BYTES, SendOptions, TransportEvents

#: stderr 尾部保留的字节数：够看清崩溃原因，又不会随时间无限增长。
DEFAULT_MAX_STDERR_BYTES = 64 * 1024
#: close 时等待服务端自行退出的默认上限，超过则 SIGKILL。
DEFAULT_CLOSE_TIMEOUT_MS = 2_000
#: stdin 关闭后给服务端多久自行退出，然后才 SIGTERM。
STDIN_CLOSE_GRACE_MS = 500


class StdioTransportOptions:
    """stdio 传输的配置。字段与上游 ``StdioTransportOptions`` 一一对应。"""

    __slots__ = (
        "args",
        "close_timeout_ms",
        "command",
        "cwd",
        "env",
        "inherit_env",
        "max_message_bytes",
        "max_stderr_bytes",
        "on_stderr",
    )

    def __init__(
        self,
        command: str,
        args: list[str] | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        inherit_env: bool = True,
        on_stderr: Callable[[str], None] | None = None,
        max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        max_stderr_bytes: int = DEFAULT_MAX_STDERR_BYTES,
        close_timeout_ms: float = DEFAULT_CLOSE_TIMEOUT_MS,
    ) -> None:
        self.command = command
        self.args = list(args) if args else []
        self.cwd = cwd
        self.env = dict(env) if env else {}
        self.inherit_env = inherit_env
        #: stderr 每一块的回调（原样透传文本），接日志或调试输出。
        self.on_stderr = on_stderr
        self.max_message_bytes = max_message_bytes
        self.max_stderr_bytes = max_stderr_bytes
        self.close_timeout_ms = close_timeout_ms


class StdioTransport(TransportEvents):
    """基于子进程 stdio 的 MCP 传输。

    单消费者设计：客户端是唯一的读取方与唯一的写入方，因此缓冲区不需要锁。
    """

    def __init__(self, options: StdioTransportOptions) -> None:
        super().__init__()
        self.options = options
        self._process: asyncio.subprocess.Process | None = None
        self._stdout_buffer = bytearray()
        self._stderr_buffer = bytearray()
        self._started = False
        self._closed = False
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None

    @property
    def pid(self) -> int | None:
        """服务端进程 id；未启动或已退出后为 ``None``。"""
        process = self._process
        if process is None or process.returncode is not None:
            return None
        return process.pid

    @property
    def stderr(self) -> str:
        """截留的 stderr 尾部文本。诊断"服务端为什么不理我"的第一入口。"""
        return self._stderr_buffer.decode("utf-8", errors="replace")

    async def start(self) -> None:
        """启动子进程并开始读 stdout。命令不存在时立即抛错（fast-fail）。"""
        if self._started:
            raise RuntimeError("MCP stdio transport already started")
        if self._closed:
            raise McpConnectionClosedError()
        self._started = True
        env: dict[str, str] | None
        if self.options.inherit_env:
            merged = dict(os.environ)
            merged.update(self.options.env)
            env = merged
        else:
            env = dict(self.options.env)
        self._process = await asyncio.create_subprocess_exec(
            self.options.command,
            *self.options.args,
            cwd=self.options.cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            # 独立进程组：close 时能整组终止，包装器（npx/uvx）的子进程不残留。
            start_new_session=sys.platform != "win32",
        )
        assert self._process.stdout is not None
        assert self._process.stderr is not None
        loop = asyncio.get_running_loop()
        self._reader_task = loop.create_task(self._read_stdout())
        self._stderr_task = loop.create_task(self._read_stderr())

    async def send(self, message: JsonValue, options: SendOptions | None = None) -> None:
        """把一条消息写进子进程的 stdin，一行一个 JSON。

        写入前检查取消令牌：请求已取消（超时/abort/关闭）时，迟到的发送没有
        意义，还可能让服务端为一个没人等的请求白干活。
        """
        process = self._process
        if (
            not self._started
            or self._closed
            or process is None
            or process.stdin is None
            or process.returncode is not None
        ):
            raise McpConnectionClosedError()
        if options is not None and options.cancel is not None and options.cancel.cancelled:
            raise McpConnectionClosedError("MCP request already settled")
        payload = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        assert process.stdin is not None
        process.stdin.write(payload)
        await process.stdin.drain()

    async def close(self) -> None:
        """按退让链关闭：stdin → 宽限 → SIGTERM → close_timeout → SIGKILL。幂等。"""
        if self._closed:
            return
        self._closed = True
        process = self._process
        if process is None or process.returncode is not None:
            await self._finish()
            return
        stdin = process.stdin
        if stdin is not None:
            with contextlib.suppress(BrokenPipeError, OSError):
                stdin.close()
        close_timeout = self.options.close_timeout_ms / 1000
        grace = min(STDIN_CLOSE_GRACE_MS / 1000, close_timeout)
        try:
            # 规范顺序：先给服务端时间自行退出。
            await asyncio.wait_for(process.wait(), timeout=grace)
        except TimeoutError:
            self._kill_group(signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), timeout=close_timeout)
            except TimeoutError:
                self._kill_group(signal.SIGKILL)
                await process.wait()
        # 服务端无视 stdin 关闭时，它的子进程还在；对整组补一次 SIGTERM 清场。
        self._kill_group(signal.SIGTERM)
        await self._finish()

    def _kill_group(self, sig: signal.Signals) -> None:
        """向整个进程组发信号；组不存在（已退出）时降级为对子进程本身发。"""
        process = self._process
        if process is None or sys.platform == "win32":
            return
        try:
            os.killpg(os.getpgid(process.pid), sig)
        except (ProcessLookupError, PermissionError):
            with contextlib.suppress(ProcessLookupError):
                process.send_signal(sig)

    async def _finish(self) -> None:
        """close 路径的收尾：停掉读取任务，冲掉残余缓冲，播报关闭。"""
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._reader_task, self._stderr_task):
            if task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._reader_task = None
        self._stderr_task = None
        if self._stdout_buffer:
            self.emit_error(
                Exception("MCP stdio server closed with an incomplete JSON-RPC message")
            )
            self._stdout_buffer.clear()
        self.emit_close()

    async def _on_eof(self) -> None:
        """进程自行退出（stdout EOF）的收尾路径。"""
        if self._closed:
            return
        self._closed = True
        if self._stdout_buffer:
            self.emit_error(
                Exception("MCP stdio server closed with an incomplete JSON-RPC message")
            )
            self._stdout_buffer.clear()
        # 进程死了，stderr 必然也到了 EOF；等它把最后几字节写进尾部缓冲。
        if self._stderr_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._stderr_task
        self._stderr_task = None
        self._reader_task = None
        self.emit_close()

    async def _read_stdout(self) -> None:
        """逐块读 stdout，按行分帧并解析成 JSON-RPC 消息。

        坏行变成 error 事件，读取循环继续——一行垃圾不应该杀死整个连接。
        """
        process = self._process
        assert process is not None and process.stdout is not None
        max_bytes = self.options.max_message_bytes
        try:
            while chunk := await process.stdout.read(65536):
                self._stdout_buffer.extend(chunk)
                while True:
                    newline = self._stdout_buffer.find(b"\n")
                    if newline < 0:
                        if len(self._stdout_buffer) > max_bytes:
                            self._stdout_buffer.clear()
                            self.emit_error(
                                Exception(f"MCP stdio message exceeds {max_bytes} bytes")
                            )
                        break
                    line = bytes(self._stdout_buffer[:newline])
                    del self._stdout_buffer[: newline + 1]
                    self._dispatch_line(line)
        except asyncio.CancelledError:
            raise
        await self._on_eof()

    def _dispatch_line(self, line: bytes) -> None:
        """处理一行：去 ``\\r``、跳过空行、解析 JSON、判别消息形状。"""
        if len(line) > self.options.max_message_bytes:
            self.emit_error(
                Exception(f"MCP stdio message exceeds {self.options.max_message_bytes} bytes")
            )
            return
        text = line.decode("utf-8", errors="replace").rstrip("\r")
        if not text.strip():
            return
        try:
            value = json.loads(text)
        except json.JSONDecodeError as error:
            self.emit_error(Exception(f"MCP stdio server sent invalid JSON: {error}"))
            return
        try:
            message = parse_json_rpc_message(value)
        except Exception as error:
            self.emit_error(error)
            return
        self.emit_message(message)

    async def _read_stderr(self) -> None:
        """逐块读 stderr：截留尾部（上限环形覆盖）+ 回调透传。"""
        process = self._process
        assert process is not None and process.stderr is not None
        max_bytes = self.options.max_stderr_bytes
        while chunk := await process.stderr.read(4096):
            self._stderr_buffer.extend(chunk)
            if len(self._stderr_buffer) > max_bytes:
                del self._stderr_buffer[:-max_bytes]
            if self.options.on_stderr is not None:
                self.options.on_stderr(chunk.decode("utf-8", errors="replace"))


__all__ = [
    "DEFAULT_CLOSE_TIMEOUT_MS",
    "DEFAULT_MAX_STDERR_BYTES",
    "STDIN_CLOSE_GRACE_MS",
    "StdioTransport",
    "StdioTransportOptions",
]
