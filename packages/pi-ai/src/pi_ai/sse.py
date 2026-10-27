"""Server-Sent Events（SSE）的极简解析：字节流 → ``data`` 载荷。

为什么手写而不是用现成库（PLAN §3.3「SSE：手写解析」）：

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

**不做**的事：``event:``/``id:``/``retry:`` 字段被丢弃。OpenAI 兼容端点只用匿名
``data`` 帧，没有任何一家靠 ``event`` 区分语义；为不存在的需求保留分支，只会在
"到底该读哪个"这件事上制造歧义。
"""

from __future__ import annotations

import codecs
from collections.abc import AsyncIterator


class SseDecoder:
    """增量 SSE 解码器：喂字节，取完整的 ``data`` 载荷。

    用法::

        decoder = SseDecoder()
        for payload in decoder.feed(chunk):
            handle(payload)
        for payload in decoder.flush():      # 连接结束后收尾
            handle(payload)
    """

    __slots__ = ("_buffer", "_data", "_decoder")

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._buffer = ""
        self._data: list[str] = []

    def feed(self, chunk: bytes) -> list[str]:
        """喂一块原始字节，返回这次能完整交付的载荷（可能为空）。"""
        return self._consume(self._decoder.decode(chunk))

    def flush(self) -> list[str]:
        """连接结束：解出残余字节、收尾最后一帧。可重复调用（第二次返回空）。"""
        payloads = self._consume(self._decoder.decode(b"", final=True))
        if self._buffer:
            line, self._buffer = self._buffer, ""
            self._line(line, payloads)
        if self._data:
            self._dispatch(payloads)
        return payloads

    # --------------------------------------------------------------------- 内部

    def _consume(self, text: str) -> list[str]:
        if not text:
            return []
        buffer = self._buffer + text
        payloads: list[str] = []
        start = 0
        index = 0
        length = len(buffer)
        while index < length:
            char = buffer[index]
            if char == "\n":
                self._line(buffer[start:index], payloads)
                index += 1
                start = index
                continue
            if char == "\r":
                if index + 1 >= length:
                    # 可能是 CRLF 的前半：留下 "\r" 等下一块，否则会把一个换行当两个。
                    break
                self._line(buffer[start:index], payloads)
                index += 2 if buffer[index + 1] == "\n" else 1
                start = index
                continue
            index += 1
        self._buffer = buffer[start:]
        return payloads

    def _line(self, line: str, payloads: list[str]) -> None:
        if not line:
            self._dispatch(payloads)
            return
        if line.startswith(":"):
            return
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            self._data.append(value)

    def _dispatch(self, payloads: list[str]) -> None:
        if not self._data:
            return
        payloads.append("\n".join(self._data))
        self._data = []


async def iter_sse_payloads(chunks: AsyncIterator[bytes]) -> AsyncIterator[str]:
    """把字节块流包装成载荷流。Provider 只关心这个函数。"""
    decoder = SseDecoder()
    async for chunk in chunks:
        for payload in decoder.feed(chunk):
            yield payload
    for payload in decoder.flush():
        yield payload


__all__ = ["SseDecoder", "iter_sse_payloads"]
