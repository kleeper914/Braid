"""传输层契约：任何 MCP 传输都要能 start、send、close，并回报消息/错误/关闭。

客户端只依赖这三个方法与三个回调，所以换一种传输（stdio、未来的 streamable HTTP、
测试用的内存对）不需要改客户端一行代码。

回调是同步调用：传输在自己的读取任务里 emit，监听器（客户端）内部分派。
``emit_close`` 至多触发一次——"连接关闭了"是状态跃迁，重复播报只会让上层
把清理逻辑跑两遍。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, runtime_checkable

from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue
from braid_mcp.protocol import JsonRpcMessage

#: 单条消息的默认上限：16 MiB。超过说明对端失控（或 framing 错位），继续缓冲
#: 只会把内存吃光；丢弃缓冲并上报错误。
DEFAULT_MAX_MESSAGE_BYTES = 16 * 1024 * 1024

#: 传输层投递的消息：stdio 解析成类型化对象，内存测试可直接投递原始 dict。
type TransportMessage = JsonValue | JsonRpcMessage
#: 消息监听器：收到一条已解析的 JSON-RPC 消息。
type MessageListener = Callable[[TransportMessage], None]
#: 错误监听器：传输层的异常（坏行、进程崩溃、写入失败）。只上报，不中断读取。
type ErrorListener = Callable[[Exception], None]
#: 关闭监听器：连接结束，至多触发一次。
type CloseListener = Callable[[], None]


class SendOptions:
    """send 的选项：``cancel`` 已取消时，传输不得再把消息发出去。"""

    __slots__ = ("cancel",)

    def __init__(self, cancel: CancelToken | None = None) -> None:
        self.cancel = cancel


class McpTransport(Protocol):
    """传输协议。实现方负责子进程/连接的生灭与消息的解析。"""

    async def start(self) -> None:
        """启动传输。幂等性由实现方保证；客户端只在 connect 时调用一次。"""
        ...

    async def send(self, message: JsonValue, options: SendOptions | None = None) -> None:
        """发出一条 JSON-RPC 消息（已序列化前的对象）。"""
        ...

    async def close(self) -> None:
        """关闭传输。必须幂等：客户端的 close 与传输自身崩溃都可能调用它。"""
        ...

    def on_message(self, listener: MessageListener) -> Callable[[], None]:
        """订阅消息，返回退订函数。"""
        ...

    def on_error(self, listener: ErrorListener) -> Callable[[], None]:
        """订阅错误，返回退订函数。"""
        ...

    def on_close(self, listener: CloseListener) -> Callable[[], None]:
        """订阅关闭，返回退订函数。"""
        ...


@runtime_checkable
class ProtocolVersionAware(Protocol):
    """能记住协商结果版本的传输。

    stdio 的版本只存在于 JSON-RPC 消息体里，不需要额外告知；Streamable HTTP 要在
    握手之后把 ``MCP-Protocol-Version`` 放进**每个请求头**，因此它实现这个方法。
    做成可选能力而不是协议必填项，是为了让自定义传输不必写一个空方法。
    """

    def set_protocol_version(self, version: str) -> None: ...


class TransportEvents:
    """监听器簿记的公共基类。子类在合适的时机调用 ``emit_*``。"""

    def __init__(self) -> None:
        self._message_listeners: list[MessageListener] = []
        self._error_listeners: list[ErrorListener] = []
        self._close_listeners: list[CloseListener] = []
        self._close_emitted = False

    def on_message(self, listener: MessageListener) -> Callable[[], None]:
        self._message_listeners.append(listener)
        return lambda: self._message_listeners.remove(listener)

    def on_error(self, listener: ErrorListener) -> Callable[[], None]:
        self._error_listeners.append(listener)
        return lambda: self._error_listeners.remove(listener)

    def on_close(self, listener: CloseListener) -> Callable[[], None]:
        self._close_listeners.append(listener)
        return lambda: self._close_listeners.remove(listener)

    def emit_message(self, message: TransportMessage) -> None:
        for listener in list(self._message_listeners):
            listener(message)

    def emit_error(self, error: Exception) -> None:
        """上报错误。Python 里抛出的本就是 Exception 子类，直接透传给监听器。"""
        for listener in list(self._error_listeners):
            listener(error)

    def emit_close(self) -> None:
        if self._close_emitted:
            return
        self._close_emitted = True
        for listener in list(self._close_listeners):
            listener()


__all__ = [
    "DEFAULT_MAX_MESSAGE_BYTES",
    "CloseListener",
    "ErrorListener",
    "McpTransport",
    "MessageListener",
    "ProtocolVersionAware",
    "SendOptions",
    "TransportEvents",
    "TransportMessage",
]
