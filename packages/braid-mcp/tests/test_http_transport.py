"""Streamable HTTP 传输的线格式测试：真套接字、真 SSE、真 DELETE。

六个必须成立的契约：

1. 握手拿到会话 id，之后的请求都带 ``Mcp-Session-Id`` 与 ``MCP-Protocol-Version``；
2. 响应既可以是 SSE 流，也可以是单个 JSON；
3. 通知只回 202，客户端不当它是响应；
4. GET 监听流上的服务端通知能到达客户端监听器；
5. 关闭时发 DELETE 结束会话，监听流随之停掉；
6. 取消令牌能让一条正在等待的请求立刻结束，不必等满超时。
"""

from __future__ import annotations

import asyncio
import time

import pytest
from http_server import PROTOCOL_VERSION, McpHttpServer

from braid_ai.cancel import CancelToken
from braid_mcp import (
    McpAbortError,
    McpClient,
    McpClientOptions,
    McpConnectionClosedError,
    McpError,
    McpRequestOptions,
    McpSessionExpiredError,
    StreamableHttpTransport,
    StreamableHttpTransportOptions,
)


class RotatingAuth:
    """先给过期令牌，刷新后给有效令牌。实现的是真实的 ``HttpAuth`` 接口。"""

    def __init__(self, good_token: str) -> None:
        self._good = good_token
        self._current = "Bearer stale"
        self.refresh_count = 0

    async def authorization(self) -> str:
        return self._current

    async def refresh(self) -> str:
        self.refresh_count += 1
        self._current = f"Bearer {self._good}"
        return self._current


async def connect(
    server: McpHttpServer, **options: object
) -> tuple[McpClient, StreamableHttpTransport]:
    transport = StreamableHttpTransport(
        StreamableHttpTransportOptions(url=server.url, **options)  # type: ignore[arg-type]
    )
    client = McpClient(
        McpClientOptions(name="braid-test", version="0.1.0", request_timeout_ms=5000)
    )
    await client.connect(transport)
    return client, transport


async def wait_until(predicate: object, timeout: float = 5.0) -> bool:
    """异步等待一个条件成立。测试里不能用阻塞等待——那会把事件循环一起停住。"""
    assert callable(predicate)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return bool(predicate())


def header(headers: dict[str, str], name: str) -> str | None:
    """HTTP 头名大小写不敏感；``http.server`` 保留发送时的大小写。"""
    lowered = name.lower()
    return next((value for key, value in headers.items() if key.lower() == lowered), None)


async def test_handshake_carries_session_and_protocol_headers() -> None:
    with McpHttpServer() as server:
        client, transport = await connect(server)
        session_id = transport.session_id
        try:
            assert client.protocol_version == PROTOCOL_VERSION
            assert session_id is not None
            tools = await client.list_tools()
            assert [tool.name for tool in tools] == ["echo", "add"]
            result = await client.call_tool("add", {"a": 20, "b": 22})
            assert result.is_error is False
            assert [getattr(block, "text", "") for block in result.content] == ["42"]
        finally:
            await client.close()

        initialize_headers = server.headers_seen[0]
        assert header(initialize_headers, "Mcp-Session-Id") is None
        later = server.headers_seen[-1]
        assert header(later, "Mcp-Session-Id") == session_id
        assert header(later, "MCP-Protocol-Version") == PROTOCOL_VERSION
        assert header(later, "Accept") == "application/json, text/event-stream"


async def test_plain_json_response_is_accepted() -> None:
    with McpHttpServer(sse=False) as server:
        client, _ = await connect(server)
        try:
            tools = await client.list_tools()
            assert [tool.name for tool in tools] == ["echo", "add"]
        finally:
            await client.close()


async def test_notification_is_posted_without_expecting_a_response() -> None:
    with McpHttpServer() as server:
        client, _ = await connect(server)
        try:
            await client.notify("notifications/initialized", None)
        finally:
            await client.close()
        methods = [record.get("method") for record in server.requests]
        assert methods.count("notifications/initialized") == 2  # 握手一次 + 显式一次


async def test_server_notification_on_listen_stream_reaches_listener() -> None:
    with McpHttpServer() as server:
        client, _ = await connect(server)
        received: list[object] = []
        unsubscribe = client.on_notification(
            "notifications/tools/list_changed", lambda params: received.append(params)
        )
        try:
            assert await wait_until(server.listen_opened.is_set), "客户端没有打开 GET 监听流"
            server.add_tool(
                {
                    "name": "later",
                    "description": "后加的工具",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            )
            server.push({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            assert await wait_until(lambda: bool(received)), "监听流上的通知没有到达客户端"
            tools = await client.list_tools()
            assert [tool.name for tool in tools] == ["echo", "add", "later"]
        finally:
            unsubscribe()
            await client.close()


async def test_close_deletes_the_session() -> None:
    with McpHttpServer() as server:
        client, transport = await connect(server)
        session_id = transport.session_id
        assert session_id is not None
        await client.close()
        assert await wait_until(lambda: bool(server.deleted_sessions))
        assert server.deleted_sessions == [session_id]
        assert transport.session_id is None


async def test_wrong_path_reports_404_with_actionable_text() -> None:
    with McpHttpServer() as server:
        transport = StreamableHttpTransport(
            StreamableHttpTransportOptions(url=f"http://127.0.0.1:{server.port}/nope")
        )
        client = McpClient(McpClientOptions(name="braid-test", version="0.1.0"))
        with pytest.raises(Exception) as error:
            await client.connect(transport)
        assert "404" in str(error.value)
        await client.close()


async def test_cancel_token_interrupts_a_waiting_request() -> None:
    """取消必须在「响应还没回来」时就生效，而不是等满请求超时。"""
    with McpHttpServer(slow_call_seconds=3.0) as server:
        client, _ = await connect(server)
        token = CancelToken()
        started = time.monotonic()
        call = asyncio.ensure_future(
            client.call_tool("add", {"a": 1, "b": 2}, McpRequestOptions(cancel=token))
        )
        await asyncio.sleep(0.2)
        token.cancel("Aborted by user")
        with pytest.raises(McpAbortError):
            await call
        assert time.monotonic() - started < 2.0
        await client.close()


async def test_auth_refresh_recovers_from_401() -> None:
    with McpHttpServer(require_auth="good-token") as server:
        auth = RotatingAuth("good-token")
        client, _ = await connect(server, auth=auth)
        try:
            tools = await client.list_tools()
            assert [tool.name for tool in tools] == ["echo", "add"]
            assert auth.refresh_count == 1
        finally:
            await client.close()


async def test_closed_transport_rejects_further_sends() -> None:
    with McpHttpServer() as server:
        transport = StreamableHttpTransport(StreamableHttpTransportOptions(url=server.url))
        client = McpClient(McpClientOptions(name="braid-test", version="0.1.0"))
        await client.connect(transport)
        await client.close()
        with pytest.raises(McpConnectionClosedError):
            await transport.send({"jsonrpc": "2.0", "method": "ping"})


async def test_expired_session_is_reported_and_cleared() -> None:
    """服务端回收会话后回 404：传输层报「会话失效」并清掉 id，上层据此重新握手。"""
    with McpHttpServer() as server:
        client, transport = await connect(server)
        try:
            await client.list_tools()
            assert transport.session_id is not None
            server.drop_sessions()
            with pytest.raises(McpSessionExpiredError):
                await client.list_tools()
            assert transport.session_id is None
        finally:
            await client.close()


async def test_server_error_response_is_raised_as_mcp_error() -> None:
    with McpHttpServer() as server:
        client, _ = await connect(server)
        try:
            with pytest.raises(McpError) as error:
                await client.request("no/such/method", None)
            assert error.value.code == -32601
        finally:
            await client.close()
