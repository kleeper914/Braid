"""HTTP 服务的错误模型。

所有失败都折成 ``{"error": {"code", "message", "details"?}}``，HTTP 状态码由
:attr:`ApiError.status` 决定。客户端按 ``code`` 分支，``message`` 只给人看：
把 Python 异常文本直接当协议字段，客户端就没法区分"会话不存在"与"服务端崩了"。
"""

from __future__ import annotations

from braid_ai.types import JsonValue

__all__ = ["ApiError", "bad_request", "conflict", "not_found", "unauthorized"]


class ApiError(Exception):
    """一次可以被翻译成 HTTP 响应的失败。"""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, JsonValue] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details

    def to_wire(self) -> dict[str, JsonValue]:
        """错误体。``details`` 只在有内容时出现。"""
        body: dict[str, JsonValue] = {"code": self.code, "message": self.message}
        if self.details is not None:
            body["details"] = self.details
        return {"error": body}


def bad_request(message: str, **details: JsonValue) -> ApiError:
    return ApiError(400, "bad_request", message, details or None)


def unauthorized(message: str = "缺少或无效的 Bearer Token") -> ApiError:
    return ApiError(401, "unauthorized", message)


def not_found(message: str) -> ApiError:
    return ApiError(404, "not_found", message)


def conflict(message: str, **details: JsonValue) -> ApiError:
    return ApiError(409, "conflict", message, details or None)
