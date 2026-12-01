"""Server-Sent Events（SSE）的极简解析：字节流 → ``data`` 载荷。

为什么手写而不是用现成库：

1. 协议本身只有五条规则，一次读懂比查文档便宜；
2. 出问题时**能定位到帧**。SDK 把"连接被截断""帧格式错""服务端返回了错误 JSON"
   统一成一种异常，而这三件事在 Harness 里的处置完全不同（前两者是 error 消息，
   后者是能回给模型看的失败原因）；
3. 它是 Provider 适配器唯一会碰的传输细节，藏进第三方库里，Provider 就不再是
   "可单独测试的一层"了。

实现覆盖的规则（与 WHATWG 的 ``text/event-stream`` 一致）：

| 规则 | 例子 |
|---|---|
| 空行结束一帧 | ``data: a\\n\\ndata: b`` → 两帧 |
| 一行一个字段，``field: value``，冒号后的**一个**空格被去掉 | ``data: {"a": 1}`` |
| 多行 ``data`` 用 ``\\n`` 拼成一帧 | ``data: {\ndata: "a":1}`` → ``{\\n"a":1}`` |
| ``:`` 开头是注释，整行忽略 | ``: keep-alive`` |
| 换行可以是 ``\\n``、``\\r\\n``、``\\r`` | 三种都要能切 |

两条**刻意的宽松**：

- **UTF-8 解码用 ``errors="replace"``**：一个坏字节不该让整次响应失败。我们宁可让
  某个字符变成 ``�``，也不要让已经流出的内容全部作废。
- **流结束时未以空行结尾的帧也交付**：有些服务在最后一个 chunk 后直接关连接。
  这不算"不完整流"——不完整的判定是"没有 ``finish_reason``"，由 Provider 负责。

``id:``/``retry:`` 字段被丢弃。``event:`` 只在 ``feed_events`` 里保留——旧版
MCP HTTP+SSE 传输用 ``event: endpoint`` 告诉客户端往哪里发消息。OpenAI 兼容端点
只用匿名 ``data`` 帧，``feed`` 的既有行为不变。
"""

from __future__ import annotations

import codecs
from collections.abc import AsyncIterator
from dataclasses import dataclass


@dataclass(slots=True, frozen=True)
class SseEvent:
    """一帧 SSE。``event`` 未写时为 ``"message"``（SSE 规范的默认事件类型）。"""

    event: str
    data: str


class SseDecoder:
    """增量 SSE 解码器：喂字节，取完整的 ``data`` 载荷。

    用法::

        decoder = SseDecoder()
        for payload in decoder.feed(chunk):
            handle(payload)
        for payload in decoder.flush():      # 连接结束后收尾
            handle(payload)
    """

    __slots__ = ("_buffer", "_data", "_decoder", "_event")

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buffer = ""
        self._data: list[str] = []
        self._event: str = ""

    def feed(self, chunk: bytes) -> list[str]:
        """喂一块原始字节，返回这次能完整交付的载荷（可能为空）。"""
        return [event.data for event in self._consume(self._decoder.decode(chunk))]

    def feed_events(self, chunk: bytes) -> list[SseEvent]:
        """喂一块原始字节，返回带事件名的完整帧（可能为空）。"""
        return self._consume(self._decoder.decode(chunk))

    def flush(self) -> list[str]:
        """连接结束：解出残余字节、收尾最后一帧。可重复调用（第二次返回空）。"""
        return [event.data for event in self._flush_events()]

    def flush_events(self) -> list[SseEvent]:
        """连接结束：收尾最后一帧，返回带事件名的帧。"""
        return self._flush_events()

    def _flush_events(self) -> list[SseEvent]:
        events = self._consume(self._decoder.decode(b"", final=True))
        if self._buffer:
            line, self._buffer = self._buffer, ""
            self._line(line, events)
        if self._data:
            events.append(self._dispatch())
        return events

    # --------------------------------------------------------------------- 内部

    def _consume(self, text: str) -> list[SseEvent]:
        if not text:
            return []
        buffer = self._buffer + text
        events: list[SseEvent] = []
        start = 0
        index = 0
        length = len(buffer)
        while index < length:
            char = buffer[index]
            if char == "\n":
                self._line(buffer[start:index], events)
                index += 1
                start = index
                continue
            if char == "\r":
                if index + 1 >= length:
                    # 可能是 CRLF 的前半：留下 "\r" 等下一块，否则会把一个换行当两个。
                    break
                self._line(buffer[start:index], events)
                index += 2 if buffer[index + 1] == "\n" else 1
                start = index
                continue
            index += 1
        self._buffer = buffer[start:]
        return events

    def _line(self, line: str, events: list[SseEvent]) -> None:
        if not line:
            self._dispatch_into(events)
            return
        if line.startswith(":"):
            return
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data.append(value)
        elif field == "event":
            self._event = value

    def _dispatch_into(self, events: list[SseEvent]) -> None:
        if self._data:
            events.append(self._dispatch())

    def _dispatch(self) -> SseEvent:
        event = SseEvent(event=self._event or "message", data="\n".join(self._data))
        self._data = []
        self._event = ""
        return event


async def iter_sse_payloads(chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
    """把字节块流包装成载荷流。Provider 只关心这个函数。"""
    decoder = SseDecoder()
    async for chunk in chunks:
        for payload in decoder.feed(chunk):
            yield payload
    for payload in decoder.flush():
        yield payload


__all__ = ["SseDecoder", "SseEvent", "iter_sse_payloads"]
