"""MCP 客户端：initialize 握手、请求配对、工具列表与调用。

客户端要同时处理三个方向的流：

1. **自己发出的请求**：靠单调递增的 id 配对响应；超时、取消、连接关闭都要
   把等待中的 Future 结算掉——任何一个漏了，调用方就永远挂在 ``await`` 上。
2. **服务端发来的请求**（ping、roots/list）：注册处理器，回 result 或 error。
3. **服务端发来的通知**（progress、cancelled、自定义）：分发给监听器。

:mod:`braid_ai.cancel` 的 ``CancelToken`` 是只读标志位、没有回调，因此每个带
取消令牌的请求挂一个**轮询观察任务**（20ms 间隔），令牌置位后走与超时相同的
取消路径（结算 Future + 通知服务端 ``notifications/cancelled``）。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import math
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue
from braid_mcp.protocol import (
    JSON_RPC_ERROR_CODES,
    JsonRpcId,
    JsonRpcNotification,
    JsonRpcRequest,
    JsonRpcResponse,
    McpAbortError,
    McpConnectionClosedError,
    McpError,
    McpTimeoutError,
    is_json_rpc_id,
    is_object,
    message_to_wire,
    parse_json_rpc_message,
)
from braid_mcp.transports.base import McpTransport, ProtocolVersionAware, SendOptions
from braid_mcp.types import (
    LATEST_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    BlobResourceContents,
    CallToolResult,
    ClientCapabilities,
    GetPromptResult,
    Implementation,
    InitializeResult,
    McpPrompt,
    McpResource,
    McpResourceTemplate,
    McpTool,
    ReadResourceResult,
    Root,
    TextResourceContents,
    initialize_result_from_wire,
    parse_call_tool_result,
    parse_get_prompt_result,
    parse_prompt,
    parse_resource,
    parse_resource_contents,
    parse_resource_template,
    parse_tool,
)

logger = logging.getLogger(__name__)

#: 请求默认超时：30 秒。服务端挂了（没退出也没响应）时，靠它把调用方放出来。
DEFAULT_REQUEST_TIMEOUT_MS = 30_000.0
#: 分页跟随的页数上限：防御服务端 cursor 循环。
MAX_LIST_PAGES = 1_000
#: 取消令牌的轮询间隔。CancelToken 没有回调，观察任务靠它感知取消。
CANCEL_POLL_INTERVAL_S = 0.02

type ClientState = Literal["idle", "connecting", "connected", "closed"]

#: 服务端请求处理器：返回 JSON 值（或 ``None``，按 ``{}`` 回）。抛 :class:`McpError`
#: 时错误对象原样回给服务端，其余异常折成 internal_error。
type RequestHandler = Callable[[JsonValue | None, "RequestContext"], Awaitable[JsonValue | None]]
#: 通知监听器：收到该方法的 notification params。
type NotificationListener = Callable[[JsonValue | None], None]
#: 错误监听器：传输层与协议层的非致命错误（坏行、未知 id、服务端乱码）。
type ErrorListener = Callable[[Exception], None]
#: 关闭监听器：连接结束（传输断开或主动 close），至多触发一次。
type CloseListener = Callable[[], None]


@dataclass(slots=True)
class RequestContext:
    """服务端请求的处理上下文。``signal`` 在收到 ``notifications/cancelled``
    或连接关闭时置位；处理器在长计算里自查。"""

    signal: CancelToken


@dataclass(slots=True)
class McpClientOptions:
    """客户端配置：握手身份、能力、协议版本、默认超时与 roots。"""

    name: str
    version: str
    title: str | None = None
    capabilities: ClientCapabilities | None = None
    #: 请求的默认超时毫秒数；单条请求可用 ``McpRequestOptions.timeout_ms`` 覆盖。
    request_timeout_ms: float = DEFAULT_REQUEST_TIMEOUT_MS
    #: 声明给服务端的工作目录根；也可以给一个（可等待的）工厂函数。
    roots: Sequence[Root] | Callable[[], Sequence[Root] | Awaitable[Sequence[Root]]] | None = None


@dataclass(slots=True)
class McpRequestOptions:
    """单条请求的选项：超时、取消令牌、进度回调。"""

    timeout_ms: float | None = None
    cancel: CancelToken | None = None
    on_progress: Callable[[dict[str, JsonValue]], None] | None = None


class _PendingRequest:
    """一条等待响应的请求：Future + 超时句柄 + 取消观察 + 发送令牌。"""

    __slots__ = (
        "cancel_send",
        "cancellable",
        "future",
        "on_progress",
        "progress_token",
        "timeout_handle",
        "timeout_ms",
        "watcher",
    )

    def __init__(
        self,
        future: asyncio.Future[JsonValue],
        *,
        timeout_ms: float,
        cancellable: bool,
        on_progress: Callable[[dict[str, JsonValue]], None] | None,
        progress_token: JsonRpcId | None,
    ) -> None:
        self.future = future
        self.timeout_ms = timeout_ms
        # 规范禁止取消 initialize：握手没有退路，只能等结果或超时。
        self.cancellable = cancellable
        self.on_progress = on_progress
        self.progress_token = progress_token
        self.timeout_handle: asyncio.TimerHandle | None = None
        self.watcher: asyncio.Task[None] | None = None
        #: 请求结算后置位：传输不得再分发（或重试）这条消息。
        self.cancel_send = CancelToken()


class McpClient:
    """一个到 MCP 服务端的连接。

    生命周期：``connect`` → ``list_tools`` / ``call_tool`` / ``request`` →
    ``close``。``connect`` 完成前（initialize 握手中）不能发其他请求；
    ``close`` 之后一切都失败。
    """

    def __init__(self, options: McpClientOptions) -> None:
        self.options = options
        self._state: ClientState = "idle"
        self._transport: McpTransport | None = None
        self._next_request_id = 1
        self._server_info: Implementation | None = None
        self._server_capabilities_raw: dict[str, JsonValue] = {}
        self._instructions: str | None = None
        self._protocol_version: str | None = None
        self._pending: dict[JsonRpcId, _PendingRequest] = {}
        self._progress_requests: dict[JsonRpcId, JsonRpcId] = {}
        self._incoming: dict[JsonRpcId, CancelToken] = {}
        self._request_handlers: dict[str, RequestHandler] = {}
        self._notification_listeners: dict[str, list[NotificationListener]] = {}
        self._error_listeners: list[ErrorListener] = []
        self._close_listeners: list[CloseListener] = []
        self._transport_disposers: list[Callable[[], None]] = []
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._request_handlers["ping"] = self._handle_ping
        if options.roots is not None:
            self._request_handlers["roots/list"] = self._handle_roots_list

    # ------------------------------------------------------------- 状态

    @property
    def connection_state(self) -> ClientState:
        """idle → connecting → connected → closed，单向。"""
        return self._state

    @property
    def server_info(self) -> Implementation | None:
        """握手得到的服务端身份；未连接时为 ``None``。"""
        return self._server_info

    @property
    def server_capabilities(self) -> dict[str, JsonValue]:
        """握手得到的服务端能力原始对象（例如 ``{"tools": {"listChanged": True}}``）。"""
        return dict(self._server_capabilities_raw)

    @property
    def instructions(self) -> str | None:
        """服务端在握手时给出的使用说明。"""
        return self._instructions

    @property
    def protocol_version(self) -> str | None:
        """协商出的协议版本。"""
        return self._protocol_version

    # ------------------------------------------------------------- 连接

    async def connect(self, transport: McpTransport) -> InitializeResult:
        """启动传输、完成 initialize 握手。失败时自动关闭连接并原样抛错。

        握手顺序是契约：先发 ``initialize`` 请求并等到 result，确认服务端选了
        我们支持的协议版本，然后才发 ``notifications/initialized`` 通知。服务端
        在收到该通知前不应该被请求打扰。
        """
        if self._state != "idle":
            raise RuntimeError(f"Cannot connect MCP client in {self._state} state")
        self._state = "connecting"
        self._transport = transport
        self._transport_disposers = [
            transport.on_message(self._handle_message),
            # 传输层错误只上报：等待中的请求在连接真正关闭时统一失败。
            transport.on_error(self._emit_error),
            transport.on_close(self._handle_transport_close),
        ]
        try:
            await transport.start()
            capabilities: dict[str, JsonValue] = (
                self.options.capabilities.to_wire() if self.options.capabilities else {}
            )
            if self.options.roots is not None and "roots" not in capabilities:
                capabilities["roots"] = {}
            client_info: dict[str, JsonValue] = {
                "name": self.options.name,
                "version": self.options.version,
            }
            if self.options.title is not None:
                client_info["title"] = self.options.title
            raw = await self._request_internal(
                "initialize",
                {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": capabilities,
                    "clientInfo": client_info,
                },
                None,
                allow_connecting=True,
            )
            initialize_result = initialize_result_from_wire(self._validate_initialize_result(raw))
            if initialize_result.protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
                selected = initialize_result.protocol_version
                raise RuntimeError(f"MCP server selected unsupported protocol version {selected}")
            self._protocol_version = initialize_result.protocol_version
            self._server_info = initialize_result.server_info
            self._server_capabilities_raw = initialize_result.capabilities.raw
            self._instructions = initialize_result.instructions
            # HTTP 传输要把协商版本放进后续每个请求头；stdio 不需要，所以这是可选能力。
            if isinstance(transport, ProtocolVersionAware):
                transport.set_protocol_version(initialize_result.protocol_version)
            await self._notify_internal("notifications/initialized", None, allow_connecting=True)
            self._state = "connected"
            return initialize_result
        except Exception:
            await self._close_quietly()
            raise

    def _validate_initialize_result(self, result: JsonValue) -> dict[str, JsonValue]:
        """initialize 的 result 形状校验：版本、能力、服务端信息缺一不可。"""
        if not is_object(result):
            raise McpError(JSON_RPC_ERROR_CODES["invalid_request"], "Invalid MCP initialize result")
        server_info = result.get("serverInfo")
        if (
            not isinstance(result.get("protocolVersion"), str)
            or not is_object(result.get("capabilities"))
            or not is_object(server_info)
            or not isinstance(server_info.get("name"), str)
            or not isinstance(server_info.get("version"), str)
        ):
            raise McpError(JSON_RPC_ERROR_CODES["invalid_request"], "Invalid MCP initialize result")
        return result

    # ------------------------------------------------------------- 公开 API

    async def request(
        self,
        method: str,
        params: dict[str, JsonValue] | None = None,
        options: McpRequestOptions | None = None,
    ) -> JsonValue:
        """发一条请求并等待响应。响应的 result 原样返回；JSON-RPC error 抛
        :class:`McpError`。必须在 connected 状态调用。"""
        return await self._request_internal(method, params, options, allow_connecting=False)

    async def notify(self, method: str, params: dict[str, JsonValue] | None = None) -> None:
        """发一条通知（没有 id，不等待响应）。"""
        await self._notify_internal(method, params, allow_connecting=False)

    def set_request_handler(self, method: str, handler: RequestHandler) -> Callable[[], None]:
        """注册服务端请求的处理器（ping 已内建）。返回退订函数。"""

        def unsubscribe() -> None:
            self._request_handlers.pop(method, None)

        self._request_handlers[method] = handler
        return unsubscribe

    def on_notification(self, method: str, listener: NotificationListener) -> Callable[[], None]:
        """订阅某个方法的服务端通知。返回退订函数。"""
        listeners = self._notification_listeners.setdefault(method, [])
        listeners.append(listener)
        return lambda: listeners.remove(listener)

    def on_error(self, listener: ErrorListener) -> Callable[[], None]:
        """订阅非致命错误。返回退订函数。"""
        self._error_listeners.append(listener)
        return lambda: self._error_listeners.remove(listener)

    def on_close(self, listener: CloseListener) -> Callable[[], None]:
        """订阅连接关闭（传输断开或主动 close），至多触发一次。"""
        self._close_listeners.append(listener)
        return lambda: self._close_listeners.remove(listener)

    async def ping(self, options: McpRequestOptions | None = None) -> None:
        """存活检查：服务端必须原样回一个空结果。"""
        await self.request("ping", None, options)

    async def list_tools(self, options: McpRequestOptions | None = None) -> list[McpTool]:
        """列出服务端全部工具，自动跟随 ``nextCursor`` 分页。

        分页跟随有两条防线：cursor 重复视为服务端失控（报错），页数到
        ``MAX_LIST_PAGES`` 仍不结束也报错——否则一个循环 cursor 会把客户端挂死。
        部分服务端用 ``null`` 或空串结束分页，视同没有下一页。
        """
        items = await self._list_all("tools/list", "tools", _is_tool_shape, options)
        return [parse_tool(item) for item in items]

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, JsonValue] | None = None,
        options: McpRequestOptions | None = None,
    ) -> CallToolResult:
        """调用一个工具。结果按 MCP 语义解析；``isError=True`` 的结果**不是异常**，
        它是工具语义上的失败，由调用方决定如何呈现给模型。"""
        params: dict[str, JsonValue] = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        value = await self.request("tools/call", params, options)
        if not is_object(value) or ("content" in value and not isinstance(value["content"], list)):
            raise McpError(JSON_RPC_ERROR_CODES["invalid_request"], "Invalid MCP tools/call result")
        return parse_call_tool_result(value)

    async def list_resources(self, options: McpRequestOptions | None = None) -> list[McpResource]:
        """列出服务端资源，自动跟随分页。须先确认服务端声明了 ``resources`` 能力。"""
        items = await self._list_all("resources/list", "resources", _is_resource_shape, options)
        return [parse_resource(item) for item in items]

    async def list_resource_templates(
        self, options: McpRequestOptions | None = None
    ) -> list[McpResourceTemplate]:
        """列出带参数的资源模板。部分服务端不支持该子能力，会回 ``-32601``。"""
        items = await self._list_all(
            "resources/templates/list", "resourceTemplates", _is_resource_template_shape, options
        )
        return [parse_resource_template(item) for item in items]

    async def read_resource(
        self, uri: str, options: McpRequestOptions | None = None
    ) -> ReadResourceResult:
        """读取一个资源。返回一项或多项文本／二进制内容。"""
        value = await self.request("resources/read", {"uri": uri}, options)
        if not is_object(value):
            raise McpError(
                JSON_RPC_ERROR_CODES["invalid_request"], "Invalid MCP resources/read result"
            )
        entries = value.get("contents")
        if not isinstance(entries, list):
            raise McpError(
                JSON_RPC_ERROR_CODES["invalid_request"], "Invalid MCP resources/read result"
            )
        contents: list[TextResourceContents | BlobResourceContents] = []
        for item in entries:
            if not is_object(item):
                raise McpError(
                    JSON_RPC_ERROR_CODES["invalid_request"],
                    "Invalid entry in MCP resources/read result",
                )
            contents.append(parse_resource_contents(item))
        return ReadResourceResult(contents=contents)

    async def list_prompts(self, options: McpRequestOptions | None = None) -> list[McpPrompt]:
        """列出服务端提示词模板，自动跟随分页。"""
        items = await self._list_all("prompts/list", "prompts", _is_prompt_shape, options)
        return [parse_prompt(item) for item in items]

    async def get_prompt(
        self,
        name: str,
        arguments: dict[str, JsonValue] | None = None,
        options: McpRequestOptions | None = None,
    ) -> GetPromptResult:
        """取出一条提示词模板的完整消息。参数按服务端声明的 ``arguments`` 传入。"""
        params: dict[str, JsonValue] = {"name": name}
        if arguments is not None:
            params["arguments"] = arguments
        value = await self.request("prompts/get", params, options)
        if not is_object(value):
            raise McpError(
                JSON_RPC_ERROR_CODES["invalid_request"], "Invalid MCP prompts/get result"
            )
        return parse_get_prompt_result(value)

    async def close(self) -> None:
        """关闭连接。幂等：等待中的请求收到连接关闭错误，传输随后关闭。"""
        transport = self._transport
        self._transport = None
        self._dispose_transport_listeners()
        self._mark_closed(McpConnectionClosedError())
        if transport is not None:
            await transport.close()

    # ------------------------------------------------------------- 请求内核

    async def _request_internal(
        self,
        method: str,
        params: dict[str, JsonValue] | None,
        options: McpRequestOptions | None,
        *,
        allow_connecting: bool,
    ) -> JsonValue:
        transport = self._require_transport(allow_connecting)
        cancel = options.cancel if options is not None else None
        if cancel is not None and cancel.cancelled:
            raise McpAbortError(cancel.reason or "Aborted")
        request_id: JsonRpcId = self._next_request_id
        self._next_request_id += 1
        on_progress = options.on_progress if options is not None else None
        progress_token: JsonRpcId | None = request_id if on_progress is not None else None
        request_params: dict[str, JsonValue] | None = params
        if progress_token is not None:
            meta: dict[str, JsonValue] = {}
            if isinstance(params, dict) and isinstance(params.get("_meta"), dict):
                meta.update(params["_meta"])  # type: ignore[arg-type]
            meta["progressToken"] = progress_token
            request_params = {**(params or {}), "_meta": meta}
        timeout_ms = (
            options.timeout_ms
            if options is not None and options.timeout_ms is not None
            else self.options.request_timeout_ms
        )
        loop = asyncio.get_running_loop()
        future: asyncio.Future[JsonValue] = loop.create_future()
        entry = _PendingRequest(
            future,
            timeout_ms=timeout_ms,
            cancellable=method != "initialize",
            on_progress=on_progress,
            progress_token=progress_token,
        )
        self._pending[request_id] = entry
        if progress_token is not None:
            self._progress_requests[progress_token] = request_id
        if cancel is not None:
            entry.watcher = loop.create_task(self._watch_cancel(request_id, entry, cancel))
        self._arm_timeout(request_id, entry)
        try:
            await transport.send(
                message_to_wire(JsonRpcRequest(request_id, method, request_params)),
                SendOptions(cancel=entry.cancel_send),
            )
        except Exception as error:
            self._cancel_pending(request_id, error, notify_server=False)
        return await future

    async def _notify_internal(
        self,
        method: str,
        params: dict[str, JsonValue] | None,
        *,
        allow_connecting: bool,
    ) -> None:
        transport = self._require_transport(allow_connecting)
        await transport.send(message_to_wire(JsonRpcNotification(method, params)))

    def _require_transport(self, allow_connecting: bool) -> McpTransport:
        transport = self._transport
        if transport is not None and (
            self._state == "connected" or (allow_connecting and self._state == "connecting")
        ):
            return transport
        raise McpConnectionClosedError(f"MCP client is {self._state}")

    async def _watch_cancel(
        self, request_id: JsonRpcId, entry: _PendingRequest, token: CancelToken
    ) -> None:
        """轮询取消令牌；置位后走与超时相同的取消路径。"""
        try:
            while not token.cancelled:
                await asyncio.sleep(CANCEL_POLL_INTERVAL_S)
        except asyncio.CancelledError:
            return
        reason = token.reason or "Aborted"
        self._cancel_pending(
            request_id,
            McpAbortError(reason),
            notify_server=entry.cancellable,
            reason_for_server=reason,
        )

    def _arm_timeout(self, request_id: JsonRpcId, entry: _PendingRequest) -> None:
        """（重）设超时定时器。进度通知会续期——服务端还在干活就别掐它。"""
        if entry.timeout_handle is not None:
            entry.timeout_handle.cancel()
        if not math.isfinite(entry.timeout_ms) or entry.timeout_ms <= 0:
            return
        loop = asyncio.get_running_loop()
        entry.timeout_handle = loop.call_later(
            entry.timeout_ms / 1000, self._on_timeout, request_id, entry
        )

    def _on_timeout(self, request_id: JsonRpcId, entry: _PendingRequest) -> None:
        self._cancel_pending(
            request_id,
            McpTimeoutError(entry.timeout_ms),
            notify_server=entry.cancellable,
            reason_for_server="Request timed out",
        )

    def _cancel_pending(
        self,
        request_id: JsonRpcId,
        error: Exception,
        *,
        notify_server: bool,
        reason_for_server: str | None = None,
    ) -> None:
        entry = self._pending.get(request_id)
        if entry is None:
            return
        self._remove_pending(request_id, entry)
        if not entry.future.done():
            entry.future.set_exception(error)
        if notify_server and self._transport is not None:
            self._spawn(self._send_cancelled_notification(request_id, reason_for_server))

    def _remove_pending(self, request_id: JsonRpcId, entry: _PendingRequest) -> None:
        self._pending.pop(request_id, None)
        if entry.timeout_handle is not None:
            entry.timeout_handle.cancel()
            entry.timeout_handle = None
        if entry.progress_token is not None:
            self._progress_requests.pop(entry.progress_token, None)
        if entry.watcher is not None and entry.watcher is not asyncio.current_task():
            entry.watcher.cancel()
        entry.watcher = None
        entry.cancel_send.cancel()

    def _reject_pending(self, error: Exception) -> None:
        """结算全部等待中的请求（连接关闭时）。"""
        for request_id, entry in list(self._pending.items()):
            self._remove_pending(request_id, entry)
            if not entry.future.done():
                entry.future.set_exception(error)

    async def _send_cancelled_notification(self, request_id: JsonRpcId, reason: str | None) -> None:
        transport = self._transport
        if transport is None:
            return
        params: dict[str, JsonValue] = {"requestId": request_id}
        if reason:
            params["reason"] = reason
        try:
            await transport.send(
                message_to_wire(JsonRpcNotification("notifications/cancelled", params))
            )
        except Exception as error:
            self._emit_error(error)

    # ------------------------------------------------------------- 入站分派

    def _handle_message(self, value: object) -> None:
        """传输层送来一条消息：响应配对、请求处理、通知分发。"""
        if isinstance(value, (JsonRpcRequest, JsonRpcNotification, JsonRpcResponse)):
            message = value
        else:
            try:
                message = parse_json_rpc_message(value)
            except McpError:
                self._emit_error(
                    McpError(
                        JSON_RPC_ERROR_CODES["invalid_request"], "Received invalid JSON-RPC message"
                    )
                )
                return
        if isinstance(message, JsonRpcResponse):
            self._handle_response(message)
        elif isinstance(message, JsonRpcRequest):
            self._spawn(self._handle_request(message))
        else:
            self._handle_notification(message)

    def _handle_response(self, message: JsonRpcResponse) -> None:
        entry = self._pending.get(message.id)
        if entry is None:
            # 未知 id：可能是迟到响应、重复响应或对端 bug。记录后丢弃。
            self._emit_error(Exception(f"Received response for unknown MCP request {message.id}"))
            return
        self._remove_pending(message.id, entry)
        if message.error is not None:
            if not entry.future.done():
                entry.future.set_exception(
                    McpError(message.error.code, message.error.message, message.error.data)
                )
        elif not entry.future.done():
            entry.future.set_result(message.result)

    async def _handle_request(self, message: JsonRpcRequest) -> None:
        transport = self._transport
        if transport is None:
            return
        handler = self._request_handlers.get(message.method)
        if handler is None:
            await self._send_response_error(
                transport,
                message.id,
                McpError(
                    JSON_RPC_ERROR_CODES["method_not_found"], f"Method not found: {message.method}"
                ),
            )
            return
        signal = CancelToken()
        self._incoming[message.id] = signal
        try:
            result = await handler(message.params, RequestContext(signal=signal))
            try:
                await transport.send(
                    message_to_wire(
                        JsonRpcResponse(message.id, result=result if result is not None else {})
                    )
                )
            except Exception as error:
                self._emit_error(error)
        except McpError as error:
            await self._send_response_error(transport, message.id, error)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._send_response_error(
                transport, message.id, McpError(JSON_RPC_ERROR_CODES["internal_error"], str(error))
            )
        finally:
            self._incoming.pop(message.id, None)

    async def _send_response_error(
        self, transport: McpTransport, request_id: JsonRpcId, error: McpError
    ) -> None:
        try:
            await transport.send(_error_response_wire(request_id, error))
        except Exception as send_error:
            self._emit_error(send_error)

    def _handle_notification(self, message: JsonRpcNotification) -> None:
        if message.method == "notifications/progress":
            self._handle_progress(message.params)
        elif message.method == "notifications/cancelled":
            self._handle_cancelled(message.params)
        for listener in list(self._notification_listeners.get(message.method, [])):
            try:
                listener(message.params)
            except Exception as error:
                self._emit_error(error)

    def _handle_progress(self, params: JsonValue | None) -> None:
        """进度通知：重置该请求的超时（服务端还活着），再转给 on_progress。"""
        if not is_object(params) or not is_json_rpc_id(params.get("progressToken")):
            return
        progress = params.get("progress")
        if isinstance(progress, bool) or not isinstance(progress, (int, float)):
            return
        token = params["progressToken"]
        assert is_json_rpc_id(token)
        request_id = self._progress_requests.get(token)
        if request_id is None:
            return
        entry = self._pending.get(request_id)
        if entry is None:
            return
        self._arm_timeout(request_id, entry)
        if entry.on_progress is not None:
            try:
                entry.on_progress(params)
            except Exception as error:
                self._emit_error(error)

    def _handle_cancelled(self, params: JsonValue | None) -> None:
        """服务端撤回了自己的请求：给处理器置位取消令牌，由它自行收尾。"""
        if not is_object(params):
            return
        request_id = params.get("requestId")
        assert is_json_rpc_id(request_id)
        token = self._incoming.get(request_id)
        if token is not None:
            token.cancel(str(params.get("reason") or "Cancelled by server"))

    # ------------------------------------------------------------- 关闭

    def _handle_transport_close(self) -> None:
        self._mark_closed(McpConnectionClosedError())

    def _mark_closed(self, error: Exception) -> None:
        """置 closed 态、结算全部请求、取消正在服务的请求、播报关闭（一次）。"""
        was_closed = self._state == "closed"
        self._state = "closed"
        self._reject_pending(error)
        for token in self._incoming.values():
            token.cancel(str(error))
        self._incoming.clear()
        if was_closed:
            return
        for task in list(self._background_tasks):
            task.cancel()
        for listener in list(self._close_listeners):
            try:
                listener()
            except Exception as listener_error:
                self._emit_error(listener_error)

    def _emit_error(self, error: Exception) -> None:
        for listener in list(self._error_listeners):
            try:
                listener(error)
            except Exception:
                # 监听器自身的异常不能反噬传输的读取任务，否则连接会无声卡死。
                logger.exception("MCP client error listener raised")

    def _dispose_transport_listeners(self) -> None:
        for dispose in self._transport_disposers:
            dispose()
        self._transport_disposers = []

    async def _close_quietly(self) -> None:
        with contextlib.suppress(Exception):
            await self.close()

    # ------------------------------------------------------------- 分页

    async def _list_all(
        self,
        method: str,
        key: str,
        is_item: Callable[[dict[str, JsonValue]], bool],
        options: McpRequestOptions | None,
    ) -> list[dict[str, JsonValue]]:
        items: list[dict[str, JsonValue]] = []
        cursors: set[str] = set()
        cursor: str | None = None
        for _page in range(MAX_LIST_PAGES):
            page_items, next_cursor = await self._list_page(method, key, is_item, cursor, options)
            items.extend(page_items)
            if next_cursor is None:
                return items
            if next_cursor in cursors:
                raise RuntimeError(f"MCP {method} returned duplicate cursor: {next_cursor}")
            cursors.add(next_cursor)
            cursor = next_cursor
        raise RuntimeError(f"MCP {method} exceeded {MAX_LIST_PAGES} pages")

    async def _list_page(
        self,
        method: str,
        key: str,
        is_item: Callable[[dict[str, JsonValue]], bool],
        cursor: str | None,
        options: McpRequestOptions | None,
    ) -> tuple[list[dict[str, JsonValue]], str | None]:
        params: dict[str, JsonValue] | None = {"cursor": cursor} if cursor is not None else None
        value = await self.request(method, params, options)
        if not is_object(value):
            raise McpError(JSON_RPC_ERROR_CODES["invalid_request"], f"Invalid MCP {method} result")
        raw_items = value.get(key)
        if not isinstance(raw_items, list):
            raise McpError(JSON_RPC_ERROR_CODES["invalid_request"], f"Invalid MCP {method} result")
        validated: list[dict[str, JsonValue]] = []
        for item in raw_items:
            if not is_object(item) or not is_item(item):
                raise McpError(
                    JSON_RPC_ERROR_CODES["invalid_request"], f"Invalid entry in MCP {method} result"
                )
            validated.append(item)
        next_cursor_value = value.get("nextCursor")
        # 有些服务端用 null 或空串结束分页，视同没有下一页。
        if next_cursor_value is None or next_cursor_value == "":
            return validated, None
        if not isinstance(next_cursor_value, str):
            raise McpError(JSON_RPC_ERROR_CODES["invalid_request"], f"Invalid MCP {method} cursor")
        return validated, next_cursor_value

    # ------------------------------------------------------------- 内建处理器

    async def _handle_ping(
        self, params: JsonValue | None, context: RequestContext
    ) -> JsonValue | None:
        del params, context
        return {}

    async def _handle_roots_list(
        self, params: JsonValue | None, context: RequestContext
    ) -> JsonValue | None:
        del params, context
        configured = self.options.roots
        roots: Sequence[Root] = []
        if configured is not None:
            value = configured() if callable(configured) else configured
            if inspect.isawaitable(value):
                value = await value
            roots = list(value)
        return {"roots": [_root_to_wire(root) for root in roots]}

    # ------------------------------------------------------------- 后台任务

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        """启动后台任务并持有强引用，防止被垃圾回收中途掐断。"""
        task = asyncio.get_running_loop().create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task


def _error_response_wire(request_id: JsonRpcId, error: McpError) -> dict[str, JsonValue]:
    """错误响应的 wire 形状（result 与 error 互斥）。"""
    wire: dict[str, JsonValue] = {"jsonrpc": "2.0", "id": request_id}
    error_wire: dict[str, JsonValue] = {"code": error.code, "message": str(error)}
    if error.data is not None:
        error_wire["data"] = error.data
    wire["error"] = error_wire
    return wire


def _root_to_wire(root: Root) -> dict[str, JsonValue]:
    wire: dict[str, JsonValue] = {"uri": root.uri}
    if root.name is not None:
        wire["name"] = root.name
    return wire


def _is_tool_shape(item: dict[str, JsonValue]) -> bool:
    """工具条目最小校验：name 字符串 + inputSchema 对象。"""
    return isinstance(item.get("name"), str) and is_object(item.get("inputSchema"))


def _is_resource_shape(item: dict[str, JsonValue]) -> bool:
    return isinstance(item.get("uri"), str)


def _is_resource_template_shape(item: dict[str, JsonValue]) -> bool:
    return isinstance(item.get("uriTemplate"), str)


def _is_prompt_shape(item: dict[str, JsonValue]) -> bool:
    arguments = item.get("arguments", [])
    return isinstance(item.get("name"), str) and isinstance(arguments, list)


__all__ = [
    "CANCEL_POLL_INTERVAL_S",
    "DEFAULT_REQUEST_TIMEOUT_MS",
    "MAX_LIST_PAGES",
    "ClientState",
    "McpClient",
    "McpClientOptions",
    "McpRequestOptions",
    "RequestContext",
]
