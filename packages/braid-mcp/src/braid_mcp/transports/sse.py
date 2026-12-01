"""旧版 HTTP+SSE 传输：GET 打开事件流，POST 发送消息。

这是 MCP 在 Streamable HTTP 之前的远程传输。它和 Streamable HTTP 的差别不在
编码，而在**两条连接的分工**：

1. 客户端先 ``GET`` 服务端地址，保持一条 ``text/event-stream`` 长连接；
2. 服务端发来第一条 ``event: endpoint`` 帧，告诉客户端往哪里 ``POST`` 消息；
3. 客户端把 JSON-RPC 消息 POST 到该地址，服务端用 ``202`` 接收；
4. 响应与服务端主动消息全部从那条 GET 流里回来。

Streamable HTTP 把请求与响应放在同一条 POST 上，因此两者不能共用一个客户端；
想把旧服务端当成新服务端连，只会得到 ``405``。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin

import httpx

from braid_ai.sse import SseDecoder, SseEvent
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
from braid_mcp.transports.http import (
    CONNECT_TIMEOUT_S,
    HttpAuth,
    McpAuthRequiredError,
    McpTransportError,
)

#: 等待服务端给出 ``endpoint`` 帧的上限。
ENDPOINT_TIMEOUT_S = 15.0


@dataclass(slots=True)
class SseTransportOptions:
    """旧版 HTTP+SSE 服务端的连接参数。"""

    url: str
    headers: dict[str, str] = field(default_factory=dict[str, str])
    timeout_ms: float = 60_000.0
    auth: HttpAuth | None = None
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES
    client: httpx.AsyncClient | None = None
    endpoint_timeout_s: float = ENDPOINT_TIMEOUT_S


class SseTransport(TransportEvents):
    """旧的 HTTP+SSE 传输。单客户端，一条 GET 流承载全部入站消息。"""

    def __init__(self, options: SseTransportOptions) -> None:
        super().__init__()
        self.options = options
        self._client: httpx.AsyncClient | None = None
        self._owns_client = options.client is None
        self._started = False
        self._closed = False
        self._endpoint: str | None = None
        self._endpoint_ready = asyncio.Event()
        self._read_task: asyncio.Task[None] | None = None

    @property
    def endpoint(self) -> str | None:
        """服务端指定的消息接收地址；尚未收到 ``endpoint`` 帧时为 ``None``。"""
        return self._endpoint

    async def start(self) -> None:
        if self._started:
            raise RuntimeError("MCP SSE transport already started")
        if self._closed:
            raise McpConnectionClosedError()
        self._started = True
        if self._client is None:
            timeout_s = max(self.options.timeout_ms / 1000, 1.0)
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(
                    connect=min(CONNECT_TIMEOUT_S, timeout_s),
                    read=timeout_s,
                    write=timeout_s,
                    pool=timeout_s,
                ),
                follow_redirects=False,
            )
        self._read_task = self._spawn(self._open_stream())
        try:
            await asyncio.wait_for(self._endpoint_ready.wait(), self.options.endpoint_timeout_s)
        except TimeoutError as error:
            raise McpTransportError(
                f"MCP SSE 服务端在 {self.options.endpoint_timeout_s:g} 秒内没有给出 endpoint 帧"
            ) from error

    async def send(self, message: JsonValue, options: SendOptions | None = None) -> None:
        client = self._require_client()
        endpoint = self._endpoint
        if endpoint is None:
            raise McpConnectionClosedError("MCP SSE endpoint 尚未就绪")
        cancel = options.cancel if options is not None else None
        if cancel is not None and cancel.cancelled:
            raise McpConnectionClosedError("MCP request already settled")
        if not is_object(message):
            raise McpError(JSON_RPC_ERROR_CODES["invalid_request"], "Invalid MCP message")
        payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
        headers = await self._headers()
        response = await self._post(client, endpoint, payload, headers)
        if response.status_code == 401:
            www_authenticate = response.headers.get("www-authenticate")
            await response.aclose()
            refreshed = await self._refresh_auth()
            if not refreshed:
                raise McpAuthRequiredError(
                    "MCP SSE 服务端要求鉴权（HTTP 401）："
                    f"{www_authenticate or '没有 WWW-Authenticate 头'}"
                )
            response = await self._post(client, endpoint, payload, await self._headers())
            if response.status_code == 401:
                await response.aclose()
                raise McpAuthRequiredError("MCP SSE 服务端拒绝刷新后的令牌（HTTP 401）")
        await self._discard(response)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        task, self._read_task = self._read_task, None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        client, self._client = self._client, None
        if client is not None and self._owns_client:
            with contextlib.suppress(Exception):
                await client.aclose()
        self.emit_close()

    # --------------------------------------------------------------- 内部

    async def _open_stream(self) -> None:
        client = self._require_client()
        headers = await self._headers()
        headers["Accept"] = "text/event-stream"
        request = client.build_request("GET", self.options.url, headers=headers)
        try:
            response = await client.send(request, stream=True)
        except httpx.HTTPError as error:
            self.emit_error(McpTransportError(f"MCP SSE 连接失败：{error}"))
            self.emit_close()
            return
        if response.status_code == 401:
            await response.aclose()
            self.emit_error(McpAuthRequiredError("MCP SSE 服务端要求鉴权（HTTP 401）"))
            self.emit_close()
            return
        if response.status_code != 200:
            await response.aclose()
            self.emit_error(McpTransportError(f"MCP SSE 服务端返回 HTTP {response.status_code}"))
            self.emit_close()
            return
        decoder = SseDecoder()
        try:
            async for chunk in response.aiter_bytes():
                for event in decoder.feed_events(chunk):
                    self._handle_event(event)
            for event in decoder.flush_events():
                self._handle_event(event)
        except httpx.HTTPError as error:
            self.emit_error(McpTransportError(f"读取 MCP SSE 事件流失败：{error}"))
        finally:
            await response.aclose()
            self.emit_close()

    def _handle_event(self, event: SseEvent) -> None:
        if event.event == "endpoint":
            if self._endpoint is None:
                self._endpoint = urljoin(self.options.url, event.data.strip())
                self._endpoint_ready.set()
            return
        if event.event != "message":
            return
        if len(event.data.encode("utf-8")) > self.options.max_message_bytes:
            self.emit_error(
                McpTransportError(f"MCP SSE 事件超过 {self.options.max_message_bytes} 字节，已丢弃")
            )
            return
        try:
            value: JsonValue = json.loads(event.data)
        except json.JSONDecodeError as error:
            self.emit_error(McpTransportError(f"MCP SSE 事件里有非法 JSON：{error}"))
            return
        try:
            message: TransportMessage = parse_json_rpc_message(value)
        except Exception as error:
            self.emit_error(error)
            return
        self.emit_message(message)

    async def _post(
        self, client: httpx.AsyncClient, endpoint: str, payload: bytes, headers: dict[str, str]
    ) -> httpx.Response:
        try:
            return await client.post(endpoint, content=payload, headers=headers)
        except httpx.HTTPError as error:
            raise McpTransportError(f"MCP SSE 消息发送失败：{error}") from error

    async def _discard(self, response: httpx.Response) -> None:
        try:
            await response.aread()
        finally:
            await response.aclose()
        if response.status_code >= 300:
            raise McpTransportError(
                f"MCP SSE 服务端拒绝消息：HTTP {response.status_code} "
                f"{' '.join(response.text.split())[:200]}"
            )

    async def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.options.headers,
        }
        auth = self.options.auth
        if auth is not None and not _has_header(headers, "authorization"):
            token = await auth.authorization()
            if token:
                headers["Authorization"] = token
        return headers

    async def _refresh_auth(self) -> bool:
        auth = self.options.auth
        if auth is None:
            return False
        return bool(await auth.refresh())

    def _require_client(self) -> httpx.AsyncClient:
        if self._closed:
            raise McpConnectionClosedError()
        if not self._started or self._client is None:
            raise McpConnectionClosedError("MCP SSE transport is not started")
        return self._client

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


__all__ = ["ENDPOINT_TIMEOUT_S", "SseTransport", "SseTransportOptions"]
