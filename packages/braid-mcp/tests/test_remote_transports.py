"""旧版 HTTP+SSE 与 WebSocket 的端到端契约。"""

from __future__ import annotations

from sse_server import McpSseServer
from ws_server import McpWebSocketServer

from braid_mcp import (
    McpClient,
    McpClientOptions,
    SseTransport,
    SseTransportOptions,
    WebSocketTransport,
    WebSocketTransportOptions,
)


def options() -> McpClientOptions:
    return McpClientOptions(name="braid-test", version="0.1.0", request_timeout_ms=5000)


async def test_legacy_sse_roundtrip() -> None:
    with McpSseServer() as server:
        transport = SseTransport(SseTransportOptions(url=server.url))
        client = McpClient(options())
        await client.connect(transport)
        try:
            assert transport.endpoint == server.url.replace("/sse", "/messages?session=1")
            tools = await client.list_tools()
            assert [tool.name for tool in tools] == ["echo", "add"]
            result = await client.call_tool("add", {"a": 20, "b": 22})
            assert [getattr(block, "text", "") for block in result.content] == ["42"]
        finally:
            await client.close()


async def test_websocket_roundtrip() -> None:
    async with McpWebSocketServer() as server:
        transport = WebSocketTransport(WebSocketTransportOptions(url=server.url))
        client = McpClient(options())
        await client.connect(transport)
        try:
            tools = await client.list_tools()
            assert [tool.name for tool in tools] == ["echo", "add"]
            result = await client.call_tool("echo", {"text": "hello"})
            assert [getattr(block, "text", "") for block in result.content] == ["hello"]
        finally:
            await client.close()
