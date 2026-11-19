"""SDK 的异常类型。

服务端把所有失败折成 ``{"error": {"code", "message", "details"}}``。SDK 只做一件事：
把它抬成一个带状态码与错误码的异常，调用方按 ``code`` 分支，不用去解析字符串。
"""

from __future__ import annotations

from typing import Any

from braid_ai.types import JsonValue

__all__ = ["BraidApiError"]


class BraidApiError(Exception):
    """一次 HTTP 调用失败。

    :param status: HTTP 状态码。连接层面的失败（拒绝连接、超时）由 ``httpx`` 自己抛，
        不属于这个异常。
    :param code: 服务端的错误码，例如 ``not_found`` / ``conflict`` / ``unauthorized``。
    """

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details

    @classmethod
    def from_payload(cls, status: int, payload: JsonValue) -> BraidApiError:
        """从服务端的错误体构造。形状不对时按 ``internal`` 处理，保留原始文本。"""
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                code = error.get("code")
                message = error.get("message")
                details = error.get("details")
                return cls(
                    status,
                    code if isinstance(code, str) else "internal",
                    message if isinstance(message, str) else "请求失败",
                    details if isinstance(details, dict) else None,
                )
        return cls(status, "internal", f"服务端返回了非错误格式的响应: {payload!r}")
