"""WebSocket 的测试服务端：一帧一条 JSON-RPC 消息。"""

from __future__ import annotations

import json
from typing import Any

from http_server import McpHttpServer
from websockets.asyncio.server import Server, ServerConnection, serve


class McpWebSocketServer:
    """在本机随机端口上提供单条 WebSocket 的 MCP 端点。"""

    def __init__(self) -> None:
        self.protocol = McpHttpServer()
        self._server: Server | None = None
        self._port = 0

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self._port}/mcp"

    async def __aenter__(self) -> McpWebSocketServer:
        self._server = await serve(self._handle, "127.0.0.1", 0)
        assert self._server.sockets
        self._port = int(self._server.sockets[0].getsockname()[1])
        return self

    async def __aexit__(self, *args: object) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
            await server.wait_closed()

    async def _handle(self, websocket: ServerConnection) -> None:
        async for raw in websocket:
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict):
                continue
            response: dict[str, Any] | None = self.protocol.handle_message(message, "ws-1")
            if response is not None:
                await websocket.send(json.dumps(response, ensure_ascii=False))
