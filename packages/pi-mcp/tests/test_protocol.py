"""S19 测试：协议层（JSON-RPC 判别、wire 往返、错误对象）。"""

from __future__ import annotations

import pytest

from pi_mcp.protocol import (
    JSON_RPC_ERROR_CODES,
    JsonRpcErrorObject,
    JsonRpcNotification,
    JsonRpcRequest,
    JsonRpcResponse,
    McpError,
    McpTimeoutError,
    is_json_rpc_id,
    is_json_rpc_notification,
    is_json_rpc_request,
    is_json_rpc_response,
    message_to_wire,
    parse_json_rpc_message,
)


class TestGuards:
    def test_request_shape(self) -> None:
        assert is_json_rpc_request({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert is_json_rpc_request({"jsonrpc": "2.0", "id": "abc", "method": "ping", "params": {}})
        assert not is_json_rpc_request({"jsonrpc": "2.0", "method": "ping"})  # 没有 id → 通知
        assert not is_json_rpc_request(
            {"jsonrpc": "2.0", "id": True, "method": "ping"}
        )  # bool 冒充 id
        assert not is_json_rpc_request({"jsonrpc": "1.0", "id": 1, "method": "ping"})
        assert not is_json_rpc_request({"jsonrpc": "2.0", "id": 1, "method": 5})

    def test_notification_shape(self) -> None:
        assert is_json_rpc_notification({"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert not is_json_rpc_notification({"jsonrpc": "2.0", "id": 1, "method": "ping"})

    def test_response_shape(self) -> None:
        assert is_json_rpc_response({"jsonrpc": "2.0", "id": 1, "result": {}})
        assert is_json_rpc_response(
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "x"}}
        )
        # result 与 error 互斥。
        assert not is_json_rpc_response(
            {"jsonrpc": "2.0", "id": 1, "result": {}, "error": {"code": 1, "message": "x"}}
        )
        assert not is_json_rpc_response({"jsonrpc": "2.0", "id": 1})
        # error 形状不完整。
        assert not is_json_rpc_response(
            {"jsonrpc": "2.0", "id": 1, "error": {"code": "x", "message": "y"}}
        )
        assert not is_json_rpc_response({"jsonrpc": "2.0", "id": 1, "error": {"code": 1}})

    def test_id_guard_rejects_bool_and_nan(self) -> None:
        assert is_json_rpc_id(1)
        assert is_json_rpc_id("req-1")
        assert not is_json_rpc_id(True)
        assert not is_json_rpc_id(float("nan"))
        assert not is_json_rpc_id(float("inf"))
        assert not is_json_rpc_id(None)
        assert not is_json_rpc_id([1])


class TestParseAndWire:
    def test_parse_request_roundtrip(self) -> None:
        wire = {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "echo"}}
        message = parse_json_rpc_message(wire)
        assert isinstance(message, JsonRpcRequest)
        assert message.id == 7
        assert message.method == "tools/call"
        assert message.params == {"name": "echo"}
        assert message_to_wire(message) == wire

    def test_parse_notification_params_omitted_when_none(self) -> None:
        message = JsonRpcNotification("notifications/initialized")
        assert message_to_wire(message) == {"jsonrpc": "2.0", "method": "notifications/initialized"}

    def test_parse_error_response(self) -> None:
        message = parse_json_rpc_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "error": {"code": -32601, "message": "nope", "data": {"hint": 1}},
            }
        )
        assert isinstance(message, JsonRpcResponse)
        assert message.error is not None
        assert message.error.code == -32601
        assert message.error.data == {"hint": 1}
        assert message_to_wire(message) == {
            "jsonrpc": "2.0",
            "id": 3,
            "error": {"code": -32601, "message": "nope", "data": {"hint": 1}},
        }

    def test_success_response_result_null_becomes_empty_object(self) -> None:
        # 上游约定：handler 返回 undefined/null 时按 {} 回，响应里不出现 null。
        message = JsonRpcResponse(1, result=None)
        assert message_to_wire(message) == {"jsonrpc": "2.0", "id": 1, "result": {}}

    def test_parse_rejects_garbage(self) -> None:
        with pytest.raises(McpError) as exc_info:
            parse_json_rpc_message(["not", "an", "object"])
        assert exc_info.value.code == JSON_RPC_ERROR_CODES["invalid_request"]
        with pytest.raises(McpError):
            parse_json_rpc_message("string message")


class TestErrors:
    def test_mcp_error_keeps_code_and_data(self) -> None:
        error = McpError(1234, "tool failed", {"retryable": False})
        assert error.code == 1234
        assert error.data == {"retryable": False}
        assert str(error) == "tool failed"

    def test_timeout_error_carries_duration(self) -> None:
        error = McpTimeoutError(50)
        assert error.timeout_ms == 50
        assert "50ms" in str(error)

    def test_error_codes_table(self) -> None:
        assert JSON_RPC_ERROR_CODES["parse_error"] == -32700
        assert JSON_RPC_ERROR_CODES["method_not_found"] == -32601
        assert JSON_RPC_ERROR_CODES["internal_error"] == -32603
        # JSON-RPC 2.0 规范保留区间：-32700 到 -32603。
        assert all(-32768 <= code <= -32000 for code in JSON_RPC_ERROR_CODES.values())


def test_json_rpc_error_object_defaults() -> None:
    error = JsonRpcErrorObject(code=1, message="m")
    assert error.data is None
