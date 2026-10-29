"""JSON-RPC 2.0 消息层：类型、判别、错误码与异常。

对应上游 ``pi/packages/mcp/src/protocol/jsonrpc.ts``。MCP 的传输内容就是 JSON-RPC：
请求（带 id）、通知（不带 id）、响应（result 或 error，必带 id）。客户端靠 id 把
响应配回等待中的请求，所以"id 是否合法、响应不能同时带 result 和 error"这类
判定必须先于任何业务逻辑。

边界分两层：形状判定函数（``is_json_rpc_*``）回答"这段 JSON 长得像不像一条
消息"；:func:`parse_json_rpc_message` 在判定通过后构造带类型的对象。传输层
只认后者——之后的所有代码都在类型化对象上工作，不再碰原始 dict。
"""

from __future__ import annotations

from typing import Any, cast

from typing_extensions import TypeIs

from pi_ai.types import JsonValue

# --------------------------------------------------------------------- 类型

#: JSON-RPC 的 id：字符串或有限数字。规范允许两者，MCP 客户端自己发数字。
type JsonRpcId = str | int

#: 任意一条 JSON-RPC 消息。服务端与客户端都可能发请求与通知（双向协议）。
type JsonRpcMessage = JsonRpcRequest | JsonRpcNotification | JsonRpcResponse


class JsonRpcRequest:
    """服务端→客户端或客户端→服务端的请求：必须带 id，等待响应。"""

    __slots__ = ("id", "jsonrpc", "method", "params")

    def __init__(self, id: JsonRpcId, method: str, params: JsonValue | None = None) -> None:
        self.jsonrpc = "2.0"
        self.id = id
        self.method = method
        self.params = params


class JsonRpcNotification:
    """单向通知：没有 id，不等待响应，发完即忘。"""

    __slots__ = ("jsonrpc", "method", "params")

    def __init__(self, method: str, params: JsonValue | None = None) -> None:
        self.jsonrpc = "2.0"
        self.method = method
        self.params = params


class JsonRpcErrorObject:
    """响应里的错误对象：数字码、人读消息、可选的附加数据。"""

    __slots__ = ("code", "data", "message")

    def __init__(self, code: int, message: str, data: JsonValue | None = None) -> None:
        self.code = code
        self.message = message
        self.data = data


class JsonRpcResponse:
    """对一条请求的响应：result 与 error 互斥，id 必须与请求一致。"""

    __slots__ = ("error", "id", "jsonrpc", "result")

    def __init__(
        self,
        id: JsonRpcId,
        result: JsonValue | None = None,
        error: JsonRpcErrorObject | None = None,
    ) -> None:
        self.jsonrpc = "2.0"
        self.id = id
        self.result = result
        self.error = error


# ------------------------------------------------------------------- 错误码

#: JSON-RPC 2.0 保留错误码。MCP 自己的错误用 -32000 起的实现自定义区间。
JSON_RPC_ERROR_CODES = {
    "parse_error": -32700,
    "invalid_request": -32600,
    "method_not_found": -32601,
    "invalid_params": -32602,
    "internal_error": -32603,
}

# -------------------------------------------------------------------- 异常


class McpError(Exception):
    """对端返回的 JSON-RPC 错误，或本端构造的协议级错误。

    ``code`` 与 ``data`` 保留原样：调用方（例如把 MCP 工具结果映射进转录的适配层）
    需要拿它们做分类，丢掉就只能靠字符串匹配。
    """

    def __init__(self, code: int, message: str, data: JsonValue | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.data = data


class McpConnectionClosedError(Exception):
    """连接已关闭：后续请求立即失败，等待中的请求也会收到它。"""

    def __init__(self, message: str = "MCP connection closed") -> None:
        super().__init__(message)


class McpTimeoutError(Exception):
    """请求在 ``timeout_ms`` 内没有得到响应。"""

    def __init__(self, timeout_ms: float) -> None:
        super().__init__(f"MCP request timed out after {timeout_ms}ms")
        self.timeout_ms = timeout_ms


class McpAbortError(Exception):
    """请求被调用方主动取消（AbortSignal 语义；与超时、连接关闭区分开）。"""

    def __init__(self, message: str = "MCP request aborted") -> None:
        super().__init__(message)


# -------------------------------------------------------------------- 判定


def is_object(value: JsonValue | None) -> TypeIs[dict[str, JsonValue]]:
    """JSON 对象判定。数组在 JSON-RPC 里不能当对象用，这里显式排除。"""
    return isinstance(value, dict)


def is_json_rpc_id(value: JsonValue | None) -> TypeIs[JsonRpcId]:
    """id 必须是字符串或有限数字；``True``/``False`` 是 ``int`` 的子类，显式排除。"""
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        return True
    return (
        isinstance(value, (int, float))
        and value == value
        and value not in (float("inf"), float("-inf"))
    )


def _has_valid_error(value: dict[str, JsonValue]) -> bool:
    """error 形状完整：数字码（bool 是 int 的子类，排除）+ 字符串消息。"""
    error = value.get("error")
    if not is_object(error):
        return False
    code = error.get("code")
    return (
        isinstance(code, int)
        and not isinstance(code, bool)
        and isinstance(error.get("message"), str)
    )


def is_json_rpc_request(value: JsonValue | None) -> bool:
    """``jsonrpc="2.0"`` + 合法 id + 字符串 method。"""
    return (
        is_object(value)
        and value.get("jsonrpc") == "2.0"
        and is_json_rpc_id(value.get("id"))
        and isinstance(value.get("method"), str)
    )


def is_json_rpc_notification(value: JsonValue | None) -> bool:
    """通知与请求的区分只有一点：有没有 id。"""
    return (
        is_object(value)
        and value.get("jsonrpc") == "2.0"
        and "id" not in value
        and isinstance(value.get("method"), str)
    )


def is_json_rpc_response(value: JsonValue | None) -> bool:
    """响应必须有合法 id，且 result 与 error 恰好出现其一、error 形状完整。"""
    if not (is_object(value) and value.get("jsonrpc") == "2.0" and is_json_rpc_id(value.get("id"))):
        return False
    if "result" in value:
        return "error" not in value
    return _has_valid_error(value)


# -------------------------------------------------------------------- 构造


def message_to_wire(message: JsonRpcMessage) -> dict[str, JsonValue]:
    """把消息对象折成可序列化的 wire 形状。

    ``params``/``data`` 为 ``None`` 时省略字段（与 TS 侧的条件展开一致），
    服务端不会收到显式的 ``null``。
    """
    if isinstance(message, JsonRpcRequest):
        wire: dict[str, JsonValue] = {"jsonrpc": "2.0", "id": message.id, "method": message.method}
        if message.params is not None:
            wire["params"] = message.params
        return wire
    if isinstance(message, JsonRpcNotification):
        wire = {"jsonrpc": "2.0", "method": message.method}
        if message.params is not None:
            wire["params"] = message.params
        return wire
    wire = {"jsonrpc": "2.0", "id": message.id}
    if message.error is not None:
        error: dict[str, JsonValue] = {"code": message.error.code, "message": message.error.message}
        if message.error.data is not None:
            error["data"] = message.error.data
        wire["error"] = error
    else:
        wire["result"] = message.result if message.result is not None else {}
    return wire


def parse_json_rpc_message(value: Any) -> JsonRpcMessage:
    """把一段已解析的 JSON 收窄成消息对象；形状不对就抛协议错误。

    传输层（stdio）用它拒绝每一行无法判别的输出——坏行变成 error 事件，
    而不是让整个读取循环崩掉。
    """
    if is_json_rpc_request(value):
        assert is_object(value)
        return JsonRpcRequest(
            id=cast(JsonRpcId, value["id"]),
            method=cast(str, value["method"]),
            params=value.get("params"),
        )
    if is_json_rpc_notification(value):
        assert is_object(value)
        return JsonRpcNotification(method=cast(str, value["method"]), params=value.get("params"))
    if is_json_rpc_response(value):
        assert is_object(value)
        error: JsonRpcErrorObject | None = None
        raw_error = value.get("error")
        if is_object(raw_error):
            code = raw_error.get("code")
            message = raw_error.get("message")
            assert isinstance(code, int) and not isinstance(code, bool)
            assert isinstance(message, str)
            error = JsonRpcErrorObject(code=code, message=message, data=raw_error.get("data"))
        return JsonRpcResponse(
            id=cast(JsonRpcId, value["id"]),
            result=value.get("result"),
            error=error,
        )
    raise McpError(JSON_RPC_ERROR_CODES["invalid_request"], "Invalid JSON-RPC message")


__all__ = [
    "JSON_RPC_ERROR_CODES",
    "JsonRpcErrorObject",
    "JsonRpcId",
    "JsonRpcMessage",
    "JsonRpcNotification",
    "JsonRpcRequest",
    "JsonRpcResponse",
    "McpAbortError",
    "McpConnectionClosedError",
    "McpError",
    "McpTimeoutError",
    "is_json_rpc_id",
    "is_json_rpc_notification",
    "is_json_rpc_request",
    "is_json_rpc_response",
    "is_object",
    "message_to_wire",
    "parse_json_rpc_message",
]
