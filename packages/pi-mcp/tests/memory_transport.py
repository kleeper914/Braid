"""测试用的内存传输对：send 直接投递给对端的监听器。

对应上游 ``src/transports/in-memory.ts`` + ``src/testing/index.ts``。投递用
``loop.call_soon`` 模拟"下一拍送达"，保持与真实传输一致的异步边界——
同步投递会掩盖客户端在事件循环里才暴露的竞态（响应早于 Future 创建等）。

还暴露 ``emit_error`` 与原始 ``deliver``，供测试注入传输层故障与畸形消息。
"""

from __future__ import annotations

import asyncio
import copy

from pi_ai.types import JsonValue
from pi_mcp.protocol import McpConnectionClosedError
from pi_mcp.transports.base import SendOptions, TransportEvents


class InMemoryTransport(TransportEvents):
    """把消息从一个端直接递到另一个端的传输；仅用于测试。"""

    def __init__(self) -> None:
        super().__init__()
        self._peer: InMemoryTransport | None = None
        self._started = False
        self._closed = False
        #: 已发送的全部消息（深拷贝快照），供测试断言消息序列。
        self.sent: list[JsonValue] = []

    def connect_peer(self, peer: InMemoryTransport) -> None:
        if self._peer is not None:
            raise RuntimeError("In-memory MCP transport already has a peer")
        self._peer = peer

    async def start(self) -> None:
        if self._closed:
            raise McpConnectionClosedError()
        self._started = True

    async def send(self, message: JsonValue, options: SendOptions | None = None) -> None:
        del options
        if not self._started or self._closed:
            raise McpConnectionClosedError()
        peer = self._peer
        if peer is None or not peer._started or peer._closed:
            raise McpConnectionClosedError("In-memory MCP peer is not connected")
        self.sent.append(copy.deepcopy(message))
        copy_message = copy.deepcopy(message)
        # 下一拍送达。send 返回前等一拍：与真实传输一致（drain 返回时字节已在管道里，
        # 对端"已经收到"），否则 connect 刚返回时 initialized 通知还没到对端。
        asyncio.get_running_loop().call_soon(peer._deliver, copy_message)
        await asyncio.sleep(0)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.emit_close()
        if self._peer is not None:
            await self._peer.close()

    def emit_error(self, error: Exception) -> None:
        """测试注入口：模拟传输层故障（不经过对端）。"""
        super().emit_error(error)

    def _deliver(self, message: JsonValue) -> None:
        if self._closed:
            return
        self.emit_message(message)


def create_in_memory_transport_pair() -> tuple[InMemoryTransport, InMemoryTransport]:
    """一对接好的传输：返回 ``(client_side, server_side)``。两端的 start 由调用方负责。"""
    client = InMemoryTransport()
    server = InMemoryTransport()
    client.connect_peer(server)
    server.connect_peer(client)
    return client, server
