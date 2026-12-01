"""WebSocket 传输：一条双向连接承载全部 JSON-RPC 消息。

WebSocket 没有 HTTP 的分帧与会话头，消息边界由 WebSocket 帧本身给出，因此传输层
比 Streamable HTTP 简单：收到一帧就解析一条 JSON-RPC 消息，发出一条就写一帧。

HTTP 升级阶段的鉴权失败以 :class:`~websockets.exceptions.InvalidStatus` 抛出，
传输层把它翻译成 :class:`McpAuthRequiredError`，上层据此把服务器状态记为
``needs_auth``，与远程 HTTP 服务器保持一致。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from braid_ai.types import JsonValue
from braid_mcp.protocol import (
    JSON_RPC_ERROR_CODES,
    McpConnectionClosedError,
    McpError,
    is_object,
    parse_json_rpc_message,
)
from braid_mcp.transports.base import (
    DEFAULT_MAX_MESSAGE_BYTES,
    SendOptions,
    TransportEvents,
    TransportMessage,
)
from braid_mcp.transports.http import HttpAuth, McpAuthRequiredError, McpTransportError


@dataclass(slots=True)
class WebSocketTransportOptions:
    """WebSocket 服务端的连接参数。``url`` 使用 ``ws://`` 或 ``wss://``。"""

    url: str
    headers: dict[str, str] = field(default_factory=dict[str, str])
    timeout_ms: float = 60_000.0
    auth: HttpAuth | None = None
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES
    open_timeout_s: float = 15.0


class WebSocketTransport(TransportEvents):
    """一条 WebSocket 连接的 MCP 传输。"""

    def __init__(self, options: WebSocketTransportOptions) -> None:
        super().__init__()
        self.options = options
        self._ws: ClientConnection | None = None
        self._closed = False
        self._read_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._ws is not None:
            raise RuntimeError("MCP WebSocket transport already started")
        if self._closed:
            raise McpConnectionClosedError()
        headers = dict(self.options.headers)
        auth = self.options.auth
        if auth is not None and not _has_header(headers, "authorization"):
            token = await auth.authorization()
            if token:
                headers["Authorization"] = token
        try:
            self._ws = await connect(
                self.options.url,
                additional_headers=headers,
                open_timeout=self.options.open_timeout_s,
                max_size=self.options.max_message_bytes,
            )
        except InvalidStatus as error:
            status = error.response.status_code
            if status in (401, 403):
                raise McpAuthRequiredError(
                    f"MCP WebSocket 服务端要求鉴权（HTTP {status}）"
                ) from error
            raise McpTransportError(f"MCP WebSocket 连接被拒绝（HTTP {status}）") from error
        except (OSError, TimeoutError) as error:
            raise McpTransportError(f"MCP WebSocket 连接失败：{error}") from error
        self._read_task = self._spawn(self._read_loop(self._ws))

    async def send(self, message: JsonValue, options: SendOptions | None = None) -> None:
        ws = self._require_socket()
        cancel = options.cancel if options is not None else None
        if cancel is not None and cancel.cancelled:
            raise McpConnectionClosedError("MCP request already settled")
        if not is_object(message):
            raise McpError(JSON_RPC_ERROR_CODES["invalid_request"], "Invalid MCP message")
        try:
            await ws.send(json.dumps(message, ensure_ascii=False))
        except ConnectionClosed as error:
            raise McpConnectionClosedError("MCP WebSocket 已关闭") from error

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        task, self._read_task = self._read_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        ws, self._ws = self._ws, None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        self.emit_close()

    # --------------------------------------------------------------- 内部

    async def _read_loop(self, ws: ClientConnection) -> None:
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                try:
                    value: JsonValue = json.loads(raw)
                except json.JSONDecodeError as error:
                    self.emit_error(McpTransportError(f"MCP WebSocket 收到非法 JSON：{error}"))
                    continue
                try:
                    message: TransportMessage = parse_json_rpc_message(value)
                except Exception as error:
                    self.emit_error(error)
                    continue
                self.emit_message(message)
        except ConnectionClosed:
            pass
        finally:
            self.emit_close()

    def _require_socket(self) -> ClientConnection:
        if self._closed or self._ws is None:
            raise McpConnectionClosedError()
        return self._ws

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.get_running_loop().create_task(coro)

        def discard(done: asyncio.Task[None]) -> None:
            if done.cancelled():
                return
            error = done.exception()
            if isinstance(error, Exception):
                self.emit_error(error)

        task.add_done_callback(discard)
        return task


def _has_header(headers: dict[str, str], name: str) -> bool:
    return any(key.lower() == name for key in headers)


__all__ = ["WebSocketTransport", "WebSocketTransportOptions"]
