"""Streamable HTTP 传输：一条 URL 上完成请求、通知与反向消息。

与 stdio 的区别不在编码，而在**谁发起连接**。stdio 是一个进程的双向管道；这里有
三种流量共用同一个 URL：

| 流量 | 方法 | 响应 |
|---|---|---|
| 客户端请求 | ``POST`` 一条 JSON-RPC 请求 | 单个 JSON，或一条 SSE 流，响应在流里 |
| 客户端通知 | ``POST`` 一条没有 id 的消息 | ``202 Accepted``，没有内容 |
| 服务端消息 | 客户端先 ``GET`` 打开一条 SSE 监听流 | 服务端随时推送通知与请求 |

## 三条必须记住的规则

1. **握手响应头决定会话**。服务端在 initialize 的响应头里给 ``Mcp-Session-Id``，
   之后每个请求都要带上它；不带，服务端会当成另一个客户端。关闭时用 ``DELETE``
   把这个会话结束掉。
2. **``Accept`` 必须同时列出两种类型**。只写 ``application/json`` 的服务端会拒绝
   需要流式响应的请求，只写 ``text/event-stream`` 则拿不到单次响应。
3. **请求发出后不能等整个响应体**。服务端可以把响应和后续通知放在同一条流里，
   流可能在响应之后继续开着。因此 ``send`` 只等到响应头，随后由后台任务读流并
   ``emit_message``；等待响应的是客户端那侧的超时定时器。

## 取消

``CancelToken`` 只读，传输在读取流的循环里轮询它：置位后立刻放弃这条流，不再
占用连接。协议层的 ``notifications/cancelled`` 由客户端负责发，传输不需要知道。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Coroutine
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

import httpx

from braid_ai.cancel import CancelToken
from braid_ai.sse import SseDecoder
from braid_ai.types import JsonValue
from braid_mcp.protocol import (
    JSON_RPC_ERROR_CODES,
    McpAbortError,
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

#: 单条请求的默认超时。工具调用可能跑几十秒，1 分钟是「服务端挂了能放开调用方」与
#: 「正常的长任务不被掐断」之间的折中；配置里的 ``timeout`` 会覆盖它。
DEFAULT_HTTP_TIMEOUT_MS = 60_000.0
#: 建连阶段的超时上限：连不上就不该等满整个请求超时。
CONNECT_TIMEOUT_S = 10.0
#: 会话头。initialize 的响应里给出，之后每个请求都带上。
SESSION_HEADER = "Mcp-Session-Id"
#: 握手后协商出的协议版本头。
PROTOCOL_HEADER = "MCP-Protocol-Version"
#: 服务端在关闭监听流时可能回的几种「不支持」状态码。它们不是错误。
LISTEN_UNSUPPORTED_STATUS = frozenset({404, 405, 406, 501})
#: 取消令牌的轮询间隔。``CancelToken`` 没有回调，只能轮询。
CANCEL_POLL_INTERVAL_S = 0.02


class McpTransportError(Exception):
    """HTTP 层的失败（连接、状态码、响应形状）。文本会直接进工具结果。"""


class McpAuthRequiredError(McpTransportError):
    """服务端要求鉴权且本端拿不到可用令牌。"""

    def __init__(self, message: str, *, resource_metadata: str | None = None) -> None:
        super().__init__(message)
        self.resource_metadata = resource_metadata


class McpSessionExpiredError(McpTransportError):
    """服务端已经不认这个会话（``404`` + 会话头）。

    规范要求客户端遇到这种情况重新 ``initialize``。传输层只负责把这个事实报上去：
    握手属于客户端，重连由上层的连接对象做。
    """


@runtime_checkable
class HttpAuth(Protocol):
    """传输需要的鉴权能力。OAuth 令牌提供者实现它，测试可以给更小的实现。"""

    async def authorization(self) -> str | None:
        """当前可用的 ``Authorization`` 头值；没有令牌时返回 ``None``。"""
        ...

    async def refresh(self) -> str | None:
        """主动刷新一次。成功返回新的头值，失败返回 ``None``。"""
        ...


@dataclass(slots=True)
class StreamableHttpTransportOptions:
    """远程 MCP 服务器的连接参数。

    ``headers`` 是配置里写死的请求头（例如租户标识）；``auth`` 是每次请求前求值的
    动态凭证。两者分开是因为前者属于服务器身份，后者会过期。
    """

    url: str
    headers: dict[str, str] = field(default_factory=dict[str, str])
    timeout_ms: float = DEFAULT_HTTP_TIMEOUT_MS
    auth: HttpAuth | None = None
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES
    #: 注入外部客户端（代理、测试用 ``MockTransport``）。给了就不关闭它。
    client: httpx.AsyncClient | None = None


class StreamableHttpTransport(TransportEvents):
    """基于 HTTP 的 MCP 传输。单客户端、可并发发多个请求。"""

    def __init__(self, options: StreamableHttpTransportOptions) -> None:
        super().__init__()
        self.options = options
        self._client: httpx.AsyncClient | None = None
        self._owns_client = options.client is None
        self._started = False
        self._closed = False
        self._session_id: str | None = None
        self._protocol_version: str | None = None
        self._listen_task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------- 状态

    @property
    def session_id(self) -> str | None:
        """服务端分配的会话 id；握手完成前为 ``None``。"""
        return self._session_id

    @property
    def protocol_version(self) -> str | None:
        """协商出的协议版本；由客户端在握手后告知。"""
        return self._protocol_version

    def set_protocol_version(self, version: str) -> None:
        self._protocol_version = version

    # ------------------------------------------------------------- 生命周期

    async def start(self) -> None:
        """准备 HTTP 客户端。真正的网络交互发生在第一条 ``send`` 里。"""
        if self._started:
            raise RuntimeError("MCP HTTP transport already started")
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

    async def send(self, message: JsonValue, options: SendOptions | None = None) -> None:
        """发出一条 JSON-RPC 消息。

        请求只等到响应头；通知与响应（对服务端请求的答复）等到响应结束——它们没有
        后续内容，等完不会阻塞任何人。
        """
        client = self._require_client()
        cancel = options.cancel if options is not None else None
        if cancel is not None and cancel.cancelled:
            raise McpConnectionClosedError("MCP request already settled")
        if not is_object(message):
            raise McpError(JSON_RPC_ERROR_CODES["invalid_request"], "Invalid MCP message")
        payload = json.dumps(message, ensure_ascii=False).encode("utf-8")
        is_request = "method" in message and "id" in message
        response = await self._post(client, payload, cancel=cancel)
        if is_request:
            self._spawn(self._read_body(response, cancel=cancel))
            return
        await self._discard(response)
        if message.get("method") == "notifications/initialized":
            self._start_listen_stream(client)

    async def close(self) -> None:
        """结束会话并关闭客户端。幂等。"""
        if self._closed:
            return
        self._closed = True
        tasks = [*self._tasks]
        if self._listen_task is not None:
            tasks.append(self._listen_task)
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks.clear()
        self._listen_task = None
        client = self._client
        self._client = None
        if client is not None:
            session_id = self._session_id
            self._session_id = None
            if session_id is not None:
                # 规范里 DELETE 是可选的收尾：服务端可能不支持，失败不改变关闭结果。
                with contextlib.suppress(Exception):
                    await client.delete(self.options.url, headers=self._static_headers(session_id))
            if self._owns_client:
                with contextlib.suppress(Exception):
                    await client.aclose()
        self.emit_close()

    # --------------------------------------------------------------- 请求

    def _require_client(self) -> httpx.AsyncClient:
        if self._closed:
            raise McpConnectionClosedError()
        if not self._started or self._client is None:
            raise McpConnectionClosedError("MCP HTTP transport is not started")
        return self._client

    async def _post(
        self,
        client: httpx.AsyncClient,
        payload: bytes,
        *,
        cancel: CancelToken | None = None,
    ) -> httpx.Response:
        """发一条 POST，401 时刷新一次令牌再试。返回状态码已检查过的响应。"""
        headers = await self._headers(accept="application/json, text/event-stream")
        response = await self._post_once(client, payload, headers, cancel=cancel)
        if response.status_code != 401:
            self._check_status(response)
            self._capture_session(response)
            return response
        www_authenticate = response.headers.get("www-authenticate")
        await response.aclose()
        refreshed = await self._refresh_auth()
        if not refreshed:
            hint = "；先运行 braid mcp login <服务器名> 完成授权" if self.options.auth else ""
            raise McpAuthRequiredError(
                f"MCP 服务器要求鉴权（HTTP 401）：{www_authenticate or '没有 WWW-Authenticate 头'}"
                f"{hint}",
                resource_metadata=_resource_metadata_from_header(www_authenticate),
            )
        headers = await self._headers(accept="application/json, text/event-stream")
        response = await self._post_once(client, payload, headers, cancel=cancel)
        if response.status_code == 401:
            await response.aclose()
            raise McpAuthRequiredError("MCP 服务器拒绝刷新后的令牌（HTTP 401）")
        self._check_status(response)
        self._capture_session(response)
        return response

    async def _post_once(
        self,
        client: httpx.AsyncClient,
        payload: bytes,
        headers: dict[str, str],
        *,
        cancel: CancelToken | None,
    ) -> httpx.Response:
        """发一次 POST，期间轮询取消令牌。

        不轮询的话，取消要等满请求超时才会生效——用户已经按了 Ctrl+C，进程却还
        挂在一个没人要的响应上。``client.post`` 返回的是「响应头已到达」，所以
        这一层只需要覆盖到那个时刻。
        """
        post = self._build_post(client, payload, headers)
        if cancel is None:
            try:
                return await client.send(post, stream=True)
            except httpx.HTTPError as error:
                raise McpTransportError(f"MCP HTTP 请求失败：{error}") from error
        task = asyncio.ensure_future(client.send(post, stream=True))
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=CANCEL_POLL_INTERVAL_S)
                if done:
                    try:
                        return task.result()
                    except httpx.HTTPError as error:
                        raise McpTransportError(f"MCP HTTP 请求失败：{error}") from error
                if cancel.cancelled:
                    task.cancel()
                    with contextlib.suppress(BaseException):
                        await task
                    raise McpAbortError(cancel.reason or "MCP request aborted")
        finally:
            if not task.done():
                task.cancel()

    def _build_post(
        self, client: httpx.AsyncClient, payload: bytes, headers: dict[str, str]
    ) -> httpx.Request:
        return client.build_request("POST", self.options.url, content=payload, headers=headers)

    def _check_status(self, response: httpx.Response) -> None:
        """状态码判定。把「怎么改配置」写进错误文本。"""
        status = response.status_code
        if 200 <= status < 300:
            return
        if status == 404:
            if self._session_id is not None:
                # 服务端已经不认这个会话：清掉 id，让上层重新握手。规范要求客户端
                # 在这种情况下重新 initialize，而不是把 404 当成"地址写错"。
                self._session_id = None
                raise McpSessionExpiredError(
                    f"MCP 会话已失效（{self.options.url} 返回 404），需要重新握手"
                )
            raise McpTransportError(
                f"MCP 服务器 {self.options.url} 返回 404：地址可能写错，"
                "或该服务端不支持 Streamable HTTP"
            )
        if status == 405:
            raise McpTransportError(
                f"MCP 服务器 {self.options.url} 不接受 POST（405）：它可能是旧版 HTTP+SSE 服务端"
            )
        if status == 406:
            raise McpTransportError(
                f"MCP 服务器 {self.options.url} 拒绝了 Accept 头（406）："
                "服务端要求 application/json 或 text/event-stream"
            )
        raise McpTransportError(f"MCP 服务器返回 HTTP {status}：{_body_snippet(response)}")

    def _capture_session(self, response: httpx.Response) -> None:
        session_id = response.headers.get(SESSION_HEADER)
        if session_id and self._session_id is None:
            self._session_id = session_id

    async def _discard(self, response: httpx.Response) -> None:
        """消费掉不关心的响应体并释放连接。"""
        try:
            await response.aread()
        finally:
            await response.aclose()

    # --------------------------------------------------------------- 响应体

    async def _read_body(self, response: httpx.Response, *, cancel: CancelToken | None) -> None:
        """读一条 POST 的响应体：SSE 流或单个 JSON。"""
        content_type = response.headers.get("content-type", "")
        if "text/event-stream" in content_type:
            await self._read_sse(response, cancel=cancel)
            return
        try:
            body = await response.aread()
        except httpx.HTTPError as error:
            self.emit_error(McpTransportError(f"读取 MCP 响应失败：{error}"))
            return
        finally:
            await response.aclose()
        self._dispatch_json(body)

    async def _read_sse(self, response: httpx.Response, *, cancel: CancelToken | None) -> None:
        """逐块读 SSE，把每个 ``data`` 载荷交给 JSON 分派。"""
        decoder = SseDecoder()
        try:
            async for chunk in _iter_chunks(response, cancel):
                for payload in decoder.feed(chunk):
                    self._dispatch_payload(payload)
            for payload in decoder.flush():
                self._dispatch_payload(payload)
        except httpx.HTTPError as error:
            self.emit_error(McpTransportError(f"读取 MCP 事件流失败：{error}"))
        finally:
            await response.aclose()

    def _dispatch_json(self, body: bytes) -> None:
        if not body.strip():
            return
        try:
            value: JsonValue = json.loads(body)
        except json.JSONDecodeError as error:
            self.emit_error(McpTransportError(f"MCP 服务器返回了非法 JSON：{error}"))
            return
        for message in value if isinstance(value, list) else [value]:
            self._emit_parsed(message)

    def _dispatch_payload(self, payload: str) -> None:
        if len(payload.encode("utf-8")) > self.options.max_message_bytes:
            self.emit_error(
                McpTransportError(f"MCP 事件超过 {self.options.max_message_bytes} 字节，已丢弃")
            )
            return
        try:
            value: JsonValue = json.loads(payload)
        except json.JSONDecodeError as error:
            self.emit_error(McpTransportError(f"MCP 事件流里有非法 JSON：{error}"))
            return
        self._emit_parsed(value)

    def _emit_parsed(self, value: JsonValue) -> None:
        try:
            message: TransportMessage = parse_json_rpc_message(value)
        except Exception as error:
            self.emit_error(error)
            return
        self.emit_message(message)

    # ------------------------------------------------------------- 监听流

    def _start_listen_stream(self, client: httpx.AsyncClient) -> None:
        """握完手后开一条 GET 监听流，接收服务端主动推送的通知与请求。

        不支持 GET 的服务端（404/405/501）直接放弃，不重试：这条流是可选能力，
        反复重连只会刷日志。
        """
        if self._listen_task is not None or self._closed:
            return
        self._listen_task = self._spawn(self._listen(client))

    async def _listen(self, client: httpx.AsyncClient) -> None:
        headers = await self._headers(accept="text/event-stream")
        request = client.build_request("GET", self.options.url, headers=headers)
        try:
            response = await client.send(request, stream=True)
        except httpx.HTTPError as error:
            self.emit_error(McpTransportError(f"MCP 监听流连接失败：{error}"))
            return
        if response.status_code in LISTEN_UNSUPPORTED_STATUS:
            await response.aclose()
            return
        if response.status_code != 200:
            await response.aclose()
            self.emit_error(McpTransportError(f"MCP 监听流被拒绝：HTTP {response.status_code}"))
            return
        await self._read_sse(response, cancel=None)

    # --------------------------------------------------------------- 请求头

    def _static_headers(self, session_id: str | None) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        headers.update(self.options.headers)
        if session_id is not None:
            headers[SESSION_HEADER] = session_id
        if self._protocol_version is not None:
            headers[PROTOCOL_HEADER] = self._protocol_version
        return headers

    async def _headers(self, *, accept: str) -> dict[str, str]:
        headers = self._static_headers(self._session_id)
        headers["Accept"] = accept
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
        token = await auth.refresh()
        return bool(token)

    # --------------------------------------------------------------- 后台任务

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)

        def discard(done: asyncio.Task[None]) -> None:
            self._tasks.discard(done)
            if done.cancelled():
                return
            error = done.exception()
            if isinstance(error, Exception):
                self.emit_error(error)

        task.add_done_callback(discard)
        return task


async def _iter_chunks(
    response: httpx.Response, cancel: CancelToken | None
) -> AsyncIterator[bytes]:
    """按块读响应体，并在每块之前检查取消令牌。"""
    async for chunk in response.aiter_bytes():
        if cancel is not None and cancel.cancelled:
            return
        yield chunk


def _has_header(headers: dict[str, str], name: str) -> bool:
    return any(key.lower() == name for key in headers)


def _body_snippet(response: httpx.Response, limit: int = 200) -> str:
    """错误消息里的响应体摘要。调用时响应体可能还没读。"""
    try:
        text = response.text
    except Exception:  # pragma: no cover - httpx 在流未消费时会抛错
        return "(响应体未读取)"
    text = " ".join(text.split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _resource_metadata_from_header(value: str | None) -> str | None:
    """从 ``WWW-Authenticate`` 里取 ``resource_metadata`` 的地址。"""
    if not value:
        return None
    for part in value.split(","):
        key, _, raw = part.partition("=")
        if key.strip().lower() != "resource_metadata":
            continue
        return raw.strip().strip('"')
    return None


__all__ = [
    "CONNECT_TIMEOUT_S",
    "DEFAULT_HTTP_TIMEOUT_MS",
    "LISTEN_UNSUPPORTED_STATUS",
    "PROTOCOL_HEADER",
    "SESSION_HEADER",
    "HttpAuth",
    "McpAuthRequiredError",
    "McpSessionExpiredError",
    "McpTransportError",
    "StreamableHttpTransport",
    "StreamableHttpTransportOptions",
]
