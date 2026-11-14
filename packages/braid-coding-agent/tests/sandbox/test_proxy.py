"""出口代理：真实回环连接上的放行、拒绝与隧道。

不用 mock 的 socket：代理的价值全在协议细节上（``CONNECT`` 的 200/403、absolute-form
的改写、拒绝时先回 403 再断），用假 socket 测这些等于测自己写的假实现。
本机回环不依赖外网，测试可以离线跑。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from braid_coding_agent.sandbox.policy import NetworkPolicy
from braid_coding_agent.sandbox.proxy import EgressProxy


@asynccontextmanager
async def _upstream(body: bytes = b"hello") -> AsyncIterator[int]:
    """一个最小的 HTTP 服务端：读到请求头就回固定正文，然后关连接。"""

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()
            return
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    try:
        yield int(server.sockets[0].getsockname()[1])
    finally:
        server.close()
        await server.wait_closed()


@asynccontextmanager
async def _echo() -> AsyncIterator[int]:
    """回环 echo 服务端，用来验证 CONNECT 隧道真的通了。"""

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while True:
            chunk = await reader.read(4096)
            if not chunk:
                writer.close()
                return
            writer.write(chunk)
            await writer.drain()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    try:
        yield int(server.sockets[0].getsockname()[1])
    finally:
        server.close()
        await server.wait_closed()


async def _send(port: int, payload: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(payload)
    await writer.drain()
    data = await reader.read()
    writer.close()
    await writer.wait_closed()
    return data


async def test_allowed_host_is_forwarded() -> None:
    async with _upstream(b"payload") as upstream_port:
        proxy = EgressProxy(NetworkPolicy(mode="proxy", allow=("127.0.0.1",)))
        await proxy.start()
        try:
            response = await _send(
                proxy.port,
                f"GET http://127.0.0.1:{upstream_port}/x HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{upstream_port}\r\n\r\n".encode(),
            )
        finally:
            await proxy.close()
    assert b"200 OK" in response
    assert b"payload" in response
    assert proxy.denials == ()


async def test_denied_host_gets_403_and_is_recorded() -> None:
    proxy = EgressProxy(NetworkPolicy(mode="proxy", allow=("allowed.example",)))
    await proxy.start()
    try:
        response = await _send(
            proxy.port,
            b"GET http://blocked.example/secret HTTP/1.1\r\nHost: blocked.example\r\n\r\n",
        )
    finally:
        await proxy.close()
    assert b"403 Forbidden" in response
    assert b"braid network policy" in response
    denials = proxy.denials
    assert len(denials) == 1
    assert denials[0].host == "blocked.example"
    assert denials[0].port == 80
    assert denials[0].method == "GET"
    assert "不在允许列表" in denials[0].reason


async def test_connect_tunnel_carries_bytes() -> None:
    async with _echo() as echo_port:
        proxy = EgressProxy(NetworkPolicy(mode="proxy", allow=("127.0.0.1",)))
        await proxy.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer.write(
                f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{echo_port}\r\n\r\n".encode()
            )
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            assert b"200 Connection Established" in head
            writer.write(b"ping-through-tunnel")
            await writer.drain()
            assert await reader.readexactly(len(b"ping-through-tunnel")) == b"ping-through-tunnel"
            writer.close()
            await writer.wait_closed()
        finally:
            await proxy.close()


async def test_connect_to_denied_host_is_refused() -> None:
    proxy = EgressProxy(NetworkPolicy(mode="proxy", allow=("allowed.example",)))
    await proxy.start()
    try:
        response = await _send(
            proxy.port, b"CONNECT blocked.example:443 HTTP/1.1\r\nHost: blocked.example:443\r\n\r\n"
        )
    finally:
        await proxy.close()
    assert b"403 Forbidden" in response
    denial = proxy.denials[0]
    assert denial.method == "CONNECT"
    assert denial.port == 443


async def test_deny_mode_blocks_everything_even_when_allowlisted() -> None:
    proxy = EgressProxy(NetworkPolicy(mode="deny", allow=("allowed.example",)))
    await proxy.start()
    try:
        response = await _send(
            proxy.port, b"GET http://allowed.example/ HTTP/1.1\r\nHost: allowed.example\r\n\r\n"
        )
    finally:
        await proxy.close()
    assert b"403 Forbidden" in response
    assert "deny" in proxy.denials[0].reason


async def test_origin_form_request_is_rejected_with_explanation() -> None:
    proxy = EgressProxy(NetworkPolicy(mode="proxy"))
    await proxy.start()
    try:
        response = await _send(proxy.port, b"GET /local HTTP/1.1\r\nHost: x\r\n\r\n")
    finally:
        await proxy.close()
    assert b"400 Bad Request" in response
    assert "绝对 URI".encode() in response


async def test_take_denials_drains_the_log() -> None:
    proxy = EgressProxy(NetworkPolicy(mode="deny"))
    await proxy.start()
    try:
        await _send(proxy.port, b"GET http://a.example/ HTTP/1.1\r\nHost: a.example\r\n\r\n")
        first = proxy.take_denials()
        assert len(first) == 1
        assert proxy.take_denials() == ()
    finally:
        await proxy.close()


async def test_denial_log_is_capped() -> None:
    proxy = EgressProxy(NetworkPolicy(mode="deny"), max_denials=2)
    await proxy.start()
    try:
        for index in range(4):
            await _send(
                proxy.port,
                f"GET http://h{index}.example/ HTTP/1.1\r\nHost: h{index}.example\r\n\r\n".encode(),
            )
    finally:
        await proxy.close()
    assert len(proxy.denials) == 2


async def test_closed_proxy_refuses_connections() -> None:
    proxy = EgressProxy(NetworkPolicy(mode="proxy"))
    await proxy.start()
    port = proxy.port
    await proxy.close()
    with pytest.raises(OSError):
        await asyncio.open_connection("127.0.0.1", port)
