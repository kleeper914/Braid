"""LSP 的线上格式：``Content-Length`` 分帧与四类失败。

LSP 复用 JSON-RPC 2.0，但它把消息贴在一条字节流上，因此需要一个分帧层：

```text
Content-Length: 137\r\n
\r\n
{"jsonrpc":"2.0","id":1,"result":{...}}
```

只认 ``Content-Length``。规范还允许 ``Content-Type``，但没有任何一个主流语言服务器
会发它；写一个"能容忍未知头部"的解析器不增加兼容性，只增加一条没被测试过的分支。
未知头部按规范跳过，缺失长度、长度非法、正文不是 JSON、正文不是对象，一律
:class:`LspProtocolError`——这些说明对面不是一个可用的语言服务器，继续读下去只会
拿到半截消息。

四类失败分开，是因为调用方对它们的处置不同：

| 异常 | 含义 | 调用方的动作 |
|---|---|---|
| :class:`LspServerGone` | 进程退出或管道关闭 | 丢弃客户端，下次调用重启 |
| :class:`LspProtocolError` | 对面说的不是 LSP | 同上，并把原因写进工具结果 |
| :class:`LspResponseError` | 服务器明确回了 ``error`` | 原样把方法与错误码给模型，通常重试无用 |
| :class:`LspTimeout` | 在预算内没等到响应 | 关掉客户端（可能卡在分析里），下次重启 |
"""

from __future__ import annotations

import json
from typing import Final

from braid_ai.types import JsonValue

#: 一条消息的长度上限（字节）。语言服务器不会发超过这个量的单条消息；真发了，说明
#: 流已经错位，继续读会把后续消息当成正文。
MAX_MESSAGE_BYTES: Final[int] = 32 * 1024 * 1024

#: 单行头部的长度上限。``StreamReader.readline`` 超过它直接抛 ``ValueError``。
MAX_HEADER_LINE_BYTES: Final[int] = 8 * 1024


class LspError(Exception):
    """LSP 层失败的基类。工具把它翻成 ``is_error`` 结果。"""


class LspServerGone(LspError):
    """语言服务器进程已经退出或关闭了输出管道。"""


class LspProtocolError(LspError):
    """对面发来的字节不符合 LSP 分帧或 JSON-RPC 形状。"""


class LspResponseError(LspError):
    """服务器对某个请求回了 ``error``。"""

    def __init__(self, method: str, code: int, message: str) -> None:
        super().__init__(f"{method} failed ({code}): {message}")
        self.method = method
        self.code = code
        self.message = message


class LspTimeout(LspError):
    """在预算内没有等到响应。"""

    def __init__(self, method: str, seconds: float) -> None:
        super().__init__(f"{method} timed out after {seconds:g}s")
        self.method = method
        self.seconds = seconds


def encode_message(payload: dict[str, JsonValue]) -> bytes:
    """把一条 JSON-RPC 消息封成 LSP 帧。

    ``ensure_ascii=False`` 让中文路径按 UTF-8 发出，字节数按编码后的长度算——
    长度写错会让对面永远等下去。
    """
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def decode_message(body: bytes) -> dict[str, JsonValue]:
    """把正文解析成 JSON 对象。数组或标量一律视为协议错误。"""
    try:
        parsed: JsonValue = json.loads(body)
    except json.JSONDecodeError as exc:
        preview = body[:200].decode("utf-8", errors="replace")
        raise LspProtocolError(f"消息不是合法 JSON：{exc}；开头是 {preview!r}") from exc
    if not isinstance(parsed, dict):
        raise LspProtocolError(f"消息必须是 JSON 对象，收到 {type(parsed).__name__}")
    return parsed


__all__ = [
    "MAX_HEADER_LINE_BYTES",
    "MAX_MESSAGE_BYTES",
    "LspError",
    "LspProtocolError",
    "LspResponseError",
    "LspServerGone",
    "LspTimeout",
    "decode_message",
    "encode_message",
]
