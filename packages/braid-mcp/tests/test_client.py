"""测试：McpClient（内存传输对的用例矩阵）。

覆盖契约：握手顺序、id 配对、未知 id、分页跟随、JSON-RPC 错误透传、
超时与取消（含 initialize 不可取消）、进度续期、structuredContent 任意 JSON、
transport 错误不失败等待中请求、旧版本接受/新版本拒绝、close 幂等与关闭广播、
roots/list 应答与通知分发。
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from typing import Any

import pytest
from memory_transport import InMemoryTransport, create_in_memory_transport_pair

from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue
from braid_mcp import (
    JSON_RPC_ERROR_CODES,
    LATEST_PROTOCOL_VERSION,
    McpAbortError,
    McpClient,
    McpClientOptions,
    McpConnectionClosedError,
    McpError,
    McpRequestOptions,
    McpTimeoutError,
    Root,
)

# ---------------------------------------------------------------- 测试服务端


class FakeServer:
    """挂在内存传输另一端的脚本化服务端：记录消息、按方法分发处理器。"""

    def __init__(self, transport: InMemoryTransport) -> None:
        self.transport = transport
        self.messages: list[JsonValue] = []
        self.handlers: dict[str, Callable[[dict[str, JsonValue] | None], Any]] = {}
        transport.on_message(self._on_message)
        self._tasks: set[asyncio.Task[None]] = set()

    def set_handler(
        self, method: str, handler: Callable[[dict[str, JsonValue] | None], Any]
    ) -> None:
        self.handlers[method] = handler

    def _on_message(self, message: JsonValue) -> None:
        self.messages.append(message)
        if not isinstance(message, dict) or "id" not in message or "method" not in message:
            return
        task = asyncio.get_running_loop().create_task(self._respond(message))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _respond(self, message: dict[str, JsonValue]) -> None:
        handler = self.handlers.get(str(message["method"]))
        try:
            if handler is None:
                raise McpError(-32601, f"Method not found: {message['method']}")
            result = handler(message.get("params"))
            if inspect.isawaitable(result):
                result = await result
            await self.transport.send({"jsonrpc": "2.0", "id": message["id"], "result": result})
        except McpError as error:
            error_wire: dict[str, JsonValue] = {"code": error.code, "message": str(error)}
            if error.data is not None:
                error_wire["data"] = error.data
            await self.transport.send({"jsonrpc": "2.0", "id": message["id"], "error": error_wire})
        except Exception as error:
            await self.transport.send(
                {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": -32603, "message": str(error)},
                }
            )


async def make_server() -> tuple[InMemoryTransport, FakeServer]:
    client_transport, server_transport = create_in_memory_transport_pair()
    # server 端也要 start，否则对端 send 一律失败。
    await server_transport.start()
    server = FakeServer(server_transport)
    server.set_handler(
        "initialize",
        lambda _params: {
            "protocolVersion": LATEST_PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": True}},
            "serverInfo": {"name": "test-server", "version": "1.0.0"},
            "instructions": "Use test tools.",
        },
    )
    return client_transport, server


async def connect(**option_overrides: Any) -> tuple[McpClient, FakeServer]:
    client_transport, server = await make_server()
    options = McpClientOptions(name="test-client", version="2.0.0", **option_overrides)
    client = McpClient(options)
    await client.connect(client_transport)
    return client, server


async def settle() -> None:
    """让消息投递、处理器任务与响应发送整条链跑完（跨数拍）。"""
    await asyncio.sleep(0.02)


# ---------------------------------------------------------------- 握手


class TestInitialize:
    async def test_initialize_before_exposing_server_information(self) -> None:
        client, server = await connect()
        assert client.connection_state == "connected"
        assert client.protocol_version == LATEST_PROTOCOL_VERSION
        assert client.server_info is not None
        assert (client.server_info.name, client.server_info.version) == ("test-server", "1.0.0")
        assert client.server_capabilities == {"tools": {"listChanged": True}}
        assert client.instructions == "Use test tools."
        # 消息顺序是契约：先 initialize 请求，收到 result 后才发 initialized 通知。
        assert server.messages == [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "2.0.0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        ]
        await client.close()

    async def test_older_protocol_version_accepted(self) -> None:
        client_transport, server = await make_server()
        server.set_handler(
            "initialize",
            lambda _params: {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "serverInfo": {"name": "old-server", "version": "0.1.0"},
            },
        )
        client = McpClient(McpClientOptions(name="test-client", version="1.0.0"))
        await client.connect(client_transport)
        assert client.protocol_version == "2024-11-05"
        await client.close()

    async def test_unsupported_protocol_version_rejected_and_closed(self) -> None:
        client_transport, server = await make_server()
        server.set_handler(
            "initialize",
            lambda _params: {
                "protocolVersion": "1999-01-01",
                "capabilities": {},
                "serverInfo": {"name": "ancient-server", "version": "0.1.0"},
            },
        )
        client = McpClient(McpClientOptions(name="test-client", version="1.0.0"))
        with pytest.raises(RuntimeError, match="unsupported protocol version"):
            await client.connect(client_transport)
        assert client.connection_state == "closed"

    async def test_invalid_initialize_result_rejected(self) -> None:
        client_transport, server = await make_server()
        server.set_handler(
            "initialize",
            lambda _params: {"protocolVersion": LATEST_PROTOCOL_VERSION, "capabilities": {}},
        )
        client = McpClient(McpClientOptions(name="test-client", version="1.0.0"))
        with pytest.raises(McpError, match="Invalid MCP initialize result"):
            await client.connect(client_transport)
        assert client.connection_state == "closed"

    async def test_timed_out_initialize_sends_no_cancelled_notification(self) -> None:
        client_transport, server = await make_server()
        server.set_handler("initialize", lambda _params: asyncio.Event().wait())  # 永不返回
        client = McpClient(
            McpClientOptions(name="test-client", version="1.0.0", request_timeout_ms=5)
        )
        with pytest.raises(McpTimeoutError):
            await client.connect(client_transport)
        await settle()
        # 规范禁止取消 initialize：连 notifications/cancelled 都不发。
        assert not any(
            isinstance(message, dict) and message.get("method") == "notifications/cancelled"
            for message in server.messages
        )

    async def test_request_before_connect_fails(self) -> None:
        client = McpClient(McpClientOptions(name="c", version="1"))
        with pytest.raises(McpConnectionClosedError):
            await client.ping()

    async def test_double_connect_rejected(self) -> None:
        client, _server = await connect()
        other_transport, _other_server = await make_server()
        with pytest.raises(RuntimeError, match="state"):
            await client.connect(other_transport)
        await client.close()


# ---------------------------------------------------------------- 工具


class TestTools:
    async def test_paginates_and_preserves_definitions(self) -> None:
        client, server = await connect()

        def tools_list(params: dict[str, JsonValue] | None) -> dict[str, JsonValue]:
            cursor = (params or {}).get("cursor")
            if cursor is None:
                return {
                    "tools": [
                        {
                            "name": "search",
                            "description": "Search",
                            "inputSchema": {"type": "object"},
                        }
                    ],
                    "nextCursor": "page-2",
                }
            return {
                "tools": [
                    {
                        "name": "read",
                        "inputSchema": {"type": "object"},
                        "outputSchema": {"type": "object"},
                        "annotations": {"readOnlyHint": True},
                    }
                ],
                # 有些服务端用空串结束分页，视同没有下一页。
                "nextCursor": "",
            }

        server.set_handler("tools/list", tools_list)
        tools = await client.list_tools()
        assert [(tool.name, tool.description, tool.input_schema) for tool in tools] == [
            ("search", "Search", {"type": "object"}),
            ("read", None, {"type": "object"}),
        ]
        assert tools[1].output_schema == {"type": "object"}
        assert tools[1].annotations is not None
        assert tools[1].annotations.get("readOnlyHint") is True
        await client.close()

    async def test_duplicate_cursor_is_an_error(self) -> None:
        client, server = await connect()
        server.set_handler(
            "tools/list",
            lambda _params: {
                "tools": [{"name": "x", "inputSchema": {"type": "object"}}],
                "nextCursor": "same",
            },
        )
        with pytest.raises(RuntimeError, match="duplicate cursor"):
            await client.list_tools()
        await client.close()

    async def test_invalid_tool_entry_rejected(self) -> None:
        client, server = await connect()
        server.set_handler(
            "tools/list", lambda _params: {"tools": [{"name": 5, "inputSchema": {}}]}
        )
        with pytest.raises(McpError, match="Invalid entry in MCP tools/list result"):
            await client.list_tools()
        await client.close()

    async def test_call_tool_returns_structured_content(self) -> None:
        client, server = await connect()
        server.set_handler(
            "tools/call",
            lambda params: {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": {"count": (params or {}).get("arguments", {}).get("count")},
            },
        )
        result = await client.call_tool("count", {"count": 3})
        assert result.content[0].text == "ok"  # type: ignore[union-attr]
        assert result.structured_content == {"count": 3}
        assert result.is_error is False
        await client.close()

    async def test_json_rpc_error_from_tool_surfaced(self) -> None:
        client, server = await connect()
        server.set_handler(
            "tools/call",
            lambda _params: (_ for _ in ()).throw(
                McpError(1234, "tool failed", {"retryable": False})
            ),
        )
        with pytest.raises(McpError) as exc_info:
            await client.call_tool("fail")
        assert exc_info.value.code == 1234
        assert exc_info.value.data == {"retryable": False}
        await client.close()

    async def test_missing_content_defaults_to_empty_list(self) -> None:
        client, server = await connect()
        server.set_handler("tools/call", lambda _params: {"structuredContent": {"ok": True}})
        result = await client.call_tool("structured")
        assert result.content == []
        assert result.structured_content == {"ok": True}
        server.set_handler("tools/call", lambda _params: {"content": "not a list"})
        with pytest.raises(McpError, match="Invalid MCP tools/call result"):
            await client.call_tool("broken")
        await client.close()

    async def test_structured_content_any_json_value(self) -> None:
        client, server = await connect()
        for structured in ([[{"id": 1}], 2], None, "text", 3, False):
            server.set_handler(
                "tools/call", lambda _params, s=structured: {"content": [], "structuredContent": s}
            )
            result = await client.call_tool("structured")
            assert result.structured_content == structured
        await client.close()

    async def test_request_ids_are_monotonic(self) -> None:
        client, server = await connect()
        server.set_handler("ping", lambda _params: {})
        await client.ping()
        await client.ping()
        request_ids = [m["id"] for m in server.messages if isinstance(m, dict) and "id" in m]
        assert request_ids == [1, 2, 3]
        await client.close()


# ---------------------------------------------------------------- 超时与取消


class TestTimeoutAndCancel:
    async def test_timeout_fails_request(self) -> None:
        client, server = await connect()
        server.set_handler("tools/call", lambda _params: asyncio.Event().wait())
        with pytest.raises(McpTimeoutError) as exc_info:
            await client.call_tool("wait", {}, McpRequestOptions(timeout_ms=5))
        assert exc_info.value.timeout_ms == 5
        await settle()
        # 可取消的请求在超时后要通知服务端撤回。
        cancelled = [
            m
            for m in server.messages
            if isinstance(m, dict) and m.get("method") == "notifications/cancelled"
        ]
        assert cancelled == [
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": 2, "reason": "Request timed out"},
            }
        ]
        await client.close()

    async def test_abort_cancels_request_and_notifies_server(self) -> None:
        client, server = await connect()
        server.set_handler("tools/call", lambda _params: asyncio.Event().wait())
        token = CancelToken()
        pending = asyncio.ensure_future(
            client.call_tool("wait", {}, McpRequestOptions(cancel=token))
        )
        await asyncio.sleep(0.05)
        token.cancel("stop")
        with pytest.raises(McpAbortError, match="stop"):
            await pending
        await settle()
        cancelled = [
            m
            for m in server.messages
            if isinstance(m, dict) and m.get("method") == "notifications/cancelled"
        ]
        assert cancelled == [
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": 2, "reason": "stop"},
            }
        ]
        await client.close()

    async def test_abort_before_send_fails_immediately(self) -> None:
        client, _server = await connect()
        token = CancelToken()
        token.cancel("already gone")
        with pytest.raises(McpAbortError):
            await client.ping(McpRequestOptions(cancel=token))
        await client.close()

    async def test_progress_renews_timeout(self) -> None:
        client, server = await connect()

        async def slow_with_progress(params: dict[str, JsonValue] | None) -> dict[str, JsonValue]:
            token = (params or {}).get("_meta", {}).get("progressToken")  # type: ignore[union-attr]
            # 20 条进度、每条间隔 20ms：总时长 400ms 是 200ms 超时的两倍，
            # 每次间隔又只占超时的十分之一，机器再慢也不会被调度误差掐断。
            for step in range(1, 21):
                await asyncio.sleep(0.02)
                await server.transport.send(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/progress",
                        "params": {"progressToken": token, "progress": step, "total": 20},
                    }
                )
            return {"content": [{"type": "text", "text": "done"}]}

        server.set_handler("tools/call", slow_with_progress)
        progress_events: list[dict[str, JsonValue]] = []
        result = await client.call_tool(
            "slow",
            {},
            McpRequestOptions(timeout_ms=200, on_progress=progress_events.append),
        )
        assert result.content[0].text == "done"  # type: ignore[union-attr]
        # 400ms 的总时长超过 200ms 的超时：没有进度续期这次调用就会死。
        assert [event["progress"] for event in progress_events] == list(range(1, 21))
        assert all(event["progressToken"] == 2 for event in progress_events)
        await client.close()


# ---------------------------------------------------------------- 错误与关闭


class TestErrorsAndClose:
    async def test_transport_error_reported_without_failing_pending(self) -> None:
        client_transport, server = await make_server()
        client = McpClient(McpClientOptions(name="test-client", version="1.0.0"))
        await client.connect(client_transport)
        errors: list[Exception] = []
        client.on_error(errors.append)
        gate = asyncio.Event()

        async def wait_forever_until_released(_params: JsonValue | None) -> dict[str, JsonValue]:
            await gate.wait()
            return {"content": []}

        server.set_handler("tools/call", wait_forever_until_released)
        call = asyncio.ensure_future(client.call_tool("wait"))
        await asyncio.sleep(0.05)
        # 传输层乱流（如杂散日志）：只上报，不影响等待中的请求。
        client_transport.emit_error(Exception("stray log line"))
        gate.set()
        result = await call
        assert result.content == []
        assert [str(error) for error in errors] == ["stray log line"]
        await client.close()

    async def test_unknown_response_id_reported_and_dropped(self) -> None:
        client, server = await connect()
        errors: list[Exception] = []
        client.on_error(errors.append)
        await server.transport.send({"jsonrpc": "2.0", "id": 999, "result": {}})
        await settle()
        assert len(errors) == 1
        assert "unknown MCP request 999" in str(errors[0])
        # 连接仍然可用。
        server.set_handler("ping", lambda _params: {})
        await client.ping()
        await client.close()

    async def test_transport_drop_rejects_pending_and_fires_close_once(self) -> None:
        client, server = await connect()
        close_events: list[int] = []
        client.on_close(lambda: close_events.append(1))
        server.set_handler("tools/call", lambda _params: asyncio.Event().wait())
        pending = asyncio.ensure_future(client.call_tool("wait"))
        await asyncio.sleep(0.05)
        await server.transport.close()
        with pytest.raises(McpConnectionClosedError, match="MCP connection closed"):
            await pending
        assert client.connection_state == "closed"
        await client.close()
        assert close_events == [1]

    async def test_close_is_idempotent(self) -> None:
        client, _server = await connect()
        close_events: list[int] = []
        client.on_close(lambda: close_events.append(1))
        await client.close()
        await client.close()
        assert client.connection_state == "closed"
        assert close_events == [1]
        with pytest.raises(McpConnectionClosedError):
            await client.ping()


# ---------------------------------------------------------------- 服务端请求与通知


class TestServerRequestsAndNotifications:
    async def test_answers_roots_list_and_dispatches_notifications(self) -> None:
        client_transport, server = await make_server()
        client = McpClient(
            McpClientOptions(
                name="test-client",
                version="1.0.0",
                roots=[Root(uri="file:///workspace", name="workspace")],
            )
        )
        await client.connect(client_transport)
        changed: list[JsonValue | None] = []
        client.on_notification("notifications/tools/list_changed", changed.append)
        await server.transport.send({"jsonrpc": "2.0", "id": "roots", "method": "roots/list"})
        await server.transport.send(
            {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
        )
        await settle()
        answers = [
            message
            for message in server.messages
            if isinstance(message, dict) and message.get("id") == "roots" and "result" in message
        ]
        assert answers == [
            {
                "jsonrpc": "2.0",
                "id": "roots",
                "result": {"roots": [{"uri": "file:///workspace", "name": "workspace"}]},
            }
        ]
        assert changed == [None]
        await client.close()

    async def test_unknown_server_method_gets_method_not_found(self) -> None:
        client, server = await connect()
        await server.transport.send(
            {"jsonrpc": "2.0", "id": "x", "method": "sampling/createMessage"}
        )
        await settle()
        answers = [
            message
            for message in server.messages
            if isinstance(message, dict) and message.get("id") == "x" and "error" in message
        ]
        assert answers == [
            {
                "jsonrpc": "2.0",
                "id": "x",
                "error": {
                    "code": JSON_RPC_ERROR_CODES["method_not_found"],
                    "message": "Method not found: sampling/createMessage",
                },
            }
        ]
        await client.close()

    async def test_invalid_incoming_message_reported_not_fatal(self) -> None:
        client, server = await connect()
        errors: list[Exception] = []
        client.on_error(errors.append)
        # 从 server 端注入一条畸形消息：客户端必须上报且不死。
        await server.transport.send({"totally": "not json-rpc"})
        await settle()
        assert len(errors) == 1
        assert "invalid JSON-RPC message" in str(errors[0])
        assert client.connection_state == "connected"
        await client.close()
