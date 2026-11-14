"""出口代理：一个只放行白名单域名的本地 HTTP 代理。

沙箱负责「只能连本机」，这个代理负责「本机这个端口能把话带给谁」。两者合起来才是
一次完整的网络边界：内核挡住直接出站，代理按域名放行。

## 为什么是代理而不是 DNS 过滤或防火墙

- 域名知道得最晚的地方就是代理：``CONNECT api.example.com:443`` 明确写出目标主机，
  而 DNS 过滤只看得到解析请求，防火墙只看得到 IP。
- 代理不需要 root、不需要改系统配置，进程级启停，随会话生命周期存在。
- 它对被代理的程序是**标准协议**。curl、git、npm、pip、requests 都读 ``HTTPS_PROXY``，
  因此没有为每个工具写一份适配。

## 它拦不住什么

不读环境变量、直接 ``connect()`` 的程序（自写的 socket 客户端、部分 Go 程序的
``GODEBUG`` 配置）可以绕过它。所以：

- ``mode = "workspace-write"`` 时，Seatbelt 只放行代理端口，绕过代理也没用（强边界）；
- ``mode = "network-only"`` 时，代理就是全部边界（协作式，文档与工具结果都这么说）。

## TLS 不落地

``CONNECT`` 只做字节隧道：代理看到的是目标主机名，看不到加密内容，也不做 MITM。
放行判定只看 ``host:port``。
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from urllib.parse import SplitResult, urlsplit

from braid_ai.types import JsonValue
from braid_coding_agent.sandbox.policy import NetworkPolicy, normalize_host, split_host_port

#: 请求头上限。超过就断开：一个 8KB 的请求行不是正常客户端。
MAX_HEAD_BYTES = 64 * 1024
#: 拒绝记录的条数上限。工具结果只需要几条样例，积少成多没有意义。
MAX_DENIALS = 32
#: 隧道与转发阶段每次读的字节数。
CHUNK = 64 * 1024


@dataclass(slots=True, frozen=True)
class NetworkDenial:
    """一次被拒绝的出站连接。``reason`` 会原样进入工具结果。"""

    host: str
    port: int
    method: str
    reason: str

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "host": self.host,
            "port": self.port,
            "method": self.method,
            "reason": self.reason,
        }


class EgressProxy:
    """本地 HTTP 代理。``start()`` 之前 :attr:`port` 为 0（由系统分配）。"""

    def __init__(
        self,
        policy: NetworkPolicy,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        max_denials: int = MAX_DENIALS,
    ) -> None:
        self._policy = policy
        self._host = host
        self._requested_port = port
        self._max_denials = max_denials
        self._server: asyncio.AbstractServer | None = None
        self._port = 0
        self._denials: list[NetworkDenial] = []
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def policy(self) -> NetworkPolicy:
        return self._policy

    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        return f"http://{self._host}:{self._port}"

    @property
    def denials(self) -> tuple[NetworkDenial, ...]:
        return tuple(self._denials)

    def take_denials(self) -> tuple[NetworkDenial, ...]:
        """取走自上次调用以来新增的拒绝记录。``bash`` 每次执行后调用一次。"""
        if not self._denials:
            return ()
        taken = tuple(self._denials)
        self._denials.clear()
        return taken

    async def start(self) -> None:
        if self._server is not None:
            return
        self._server = await asyncio.start_server(
            self._handle_client, self._host, self._requested_port
        )
        socket = self._server.sockets[0] if self._server.sockets else None
        self._port = int(socket.getsockname()[1]) if socket is not None else self._requested_port

    async def close(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()
        tasks = [task for task in self._tasks if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------- 连接处理

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            await self._serve(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError, TimeoutError):
            pass
        finally:
            if task is not None:
                self._tasks.discard(task)
            writer.close()
            with contextlib.suppress(ConnectionError, TimeoutError):
                await writer.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except asyncio.LimitOverrunError:
            await _write_response(writer, 431, "请求头过长")
            return
        if not head:
            return
        lines = head.decode("latin-1").split("\r\n")
        request_line = lines[0]
        parts = request_line.split(" ")
        if len(parts) < 2:
            await _write_response(writer, 400, "无法解析的请求行")
            return
        method, target = parts[0], parts[1]

        if method.upper() == "CONNECT":
            host, port = split_host_port(target, default_port=443)
            if await self._denied(writer, method, host, port):
                return
            await self._tunnel(reader, writer, head, host, port)
            return

        parsed = urlsplit(target)
        if not parsed.scheme or not parsed.hostname:
            # 代理只接 absolute-form（``GET http://host/path``）。收到 origin-form
            # 说明有程序把代理当成了目标服务器本身，回一条明确的错误。
            await _write_response(writer, 400, "代理只接受绝对 URI 请求（http://host/...）")
            return
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if await self._denied(writer, method, parsed.hostname, port):
            return
        await self._forward(reader, writer, head, parsed.hostname, port, parsed)

    async def _denied(
        self, writer: asyncio.StreamWriter, method: str, host: str, port: int
    ) -> bool:
        """判定并记录。返回 ``True`` 表示已经写好拒绝响应。"""
        reason = self._policy.check(host, port)
        if reason is None:
            return False
        denial = NetworkDenial(host=normalize_host(host), port=port, method=method, reason=reason)
        if len(self._denials) < self._max_denials:
            self._denials.append(denial)
        await _write_response(
            writer,
            403,
            f"braid network policy: {reason}",
        )
        return True

    async def _tunnel(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        head: bytes,
        host: str,
        port: int,
    ) -> None:
        """``CONNECT``：回 200 之后原样双向转发字节。"""
        del head
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=10
            )
        except (OSError, TimeoutError) as exc:
            await _write_response(writer, 502, f"无法连接 {host}:{port}：{exc}")
            return
        try:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await _pump_both(reader, writer, upstream_reader, upstream_writer)
        finally:
            upstream_writer.close()
            with contextlib.suppress(ConnectionError, TimeoutError):
                await upstream_writer.wait_closed()

    async def _forward(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        head: bytes,
        host: str,
        port: int,
        parsed: SplitResult,
    ) -> None:
        """普通 HTTP：把请求行改回 origin-form 后转发，响应原样回传。"""
        try:
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=10
            )
        except (OSError, TimeoutError) as exc:
            await _write_response(writer, 502, f"无法连接 {host}:{port}：{exc}")
            return
        try:
            upstream_writer.write(_origin_form_head(head, parsed))
            await upstream_writer.drain()
            await _pump_both(reader, writer, upstream_reader, upstream_writer)
        finally:
            upstream_writer.close()
            with contextlib.suppress(ConnectionError, TimeoutError):
                await upstream_writer.wait_closed()


def _origin_form_head(head: bytes, parsed: SplitResult) -> bytes:
    """把 ``GET http://h/p?q HTTP/1.1`` 改成 ``GET /p?q HTTP/1.1``，并强制短线连接。"""
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"
    if len(parts) >= 3:
        parts[1] = path
        lines[0] = " ".join(parts)
    rewritten: list[str] = [lines[0]]
    for line in lines[1:]:
        lowered = line.lower()
        if lowered.startswith("proxy-connection:"):
            continue
        if lowered.startswith("connection:"):
            continue
        rewritten.append(line)
    rewritten.append("Connection: close")
    rewritten.extend(["", ""])
    return "\r\n".join(rewritten).encode("latin-1")


async def _pump_both(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    upstream_reader: asyncio.StreamReader,
    upstream_writer: asyncio.StreamWriter,
) -> None:
    """两个方向的字节搬运。任一方向结束就整体收尾。"""

    async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await reader.read(CHUNK)
                if not chunk:
                    return
                writer.write(chunk)
                await writer.drain()
        except (ConnectionError, TimeoutError):
            return

    tasks = [
        asyncio.create_task(pipe(client_reader, upstream_writer)),
        asyncio.create_task(pipe(upstream_reader, client_writer)),
    ]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    await asyncio.gather(*done, *pending, return_exceptions=True)


async def _write_response(writer: asyncio.StreamWriter, status: int, body: str) -> None:
    payload = body.encode("utf-8")
    reason = {400: "Bad Request", 403: "Forbidden", 431: "Request Header Fields Too Large"}.get(
        status, "Error"
    )
    head = (
        f"HTTP/1.1 {status} {reason}\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n"
        f"Content-Length: {len(payload)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("latin-1")
    with contextlib.suppress(ConnectionError, TimeoutError):
        writer.write(head + payload)
        await writer.drain()


__all__ = ["MAX_DENIALS", "EgressProxy", "NetworkDenial"]
