"""SDK 的事件模型与 SSE 解析。

服务端的一帧是标准的 ``text/event-stream``：

```text
id: 12
event: message_end
data: {"seq": 12, "type": "message_end", "message": {...}}
```

``id`` 与 ``data.seq`` 是同一个序号。解析器两处都认：``id`` 用来在重连时填
``Last-Event-ID``，``data.seq`` 是客户端排序与去重的依据。

## 为什么 ``Event.data`` 是 dict 而不是一堆 dataclass

会话事件有二十多种，每一种都建一个类，SDK 就变成服务端事件结构的第二份定义：
服务端加一个字段，SDK 要跟着发版。事件类型与字段是服务端的契约，SDK 负责搬运。
需要类型安全的地方（会话、错误）才有 dataclass。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, cast

__all__ = ["Event", "FrameParser", "last_assistant_text", "parse_frames", "text_of"]


@dataclass(slots=True, frozen=True)
class Event:
    """一条会话事件。

    :param type: ``agent_start`` / ``message_update`` / ``tool_execution_end`` 等。
    :param data: 事件体。``seq`` 一定在里面（服务端保证）。
    :param id: SSE 帧的 ``id``；与服务端分配的序号相同。
    """

    type: str
    data: dict[str, Any] = field(default_factory=dict[str, Any])
    id: str | None = None

    @property
    def seq(self) -> int | None:
        """事件序号。缺字段返回 ``None``（正常服务端不会缺）。"""
        value = self.data.get("seq")
        if isinstance(value, int):
            return value
        if self.id is not None and self.id.isdigit():
            return int(self.id)
        return None


class FrameParser:
    """增量帧解析器：一次喂一行，遇到空行产出一帧。

    同步与异步客户端共用它。按行逐个解析的写法（每行单独 ``parse_frames([line])``）
    会把多行 ``data`` 与空行分隔全部丢掉，只在小载荷下看起来能用。
    """

    __slots__ = ("_data", "_id", "_started", "_type")

    def __init__(self) -> None:
        self._type = "message"
        self._id: str | None = None
        self._data: list[str] = []
        self._started = False

    def feed(self, raw: str) -> Event | None:
        """喂一行（不含换行）。这一行结束了一帧就返回它。"""
        line = raw.rstrip("\r")
        if line == "":
            return self.flush()
        if line.startswith(":"):
            return None
        field_name, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field_name == "event":
            self._type = value
            self._started = True
        elif field_name == "id":
            self._id = value
            self._started = True
        elif field_name == "data":
            self._data.append(value)
            self._started = True
        return None

    def flush(self) -> Event | None:
        """把缓冲里的内容收成一帧。没有内容时返回 ``None``。"""
        if not self._started:
            return None
        event = Event(
            type=self._type,
            data=_decode("\n".join(self._data)),
            id=self._id,
        )
        self._type = "message"
        self._id = None
        self._data = []
        self._started = False
        return event


def parse_frames(lines: Iterable[str]) -> Iterator[Event]:
    """把 SSE 行流切成事件。

    只实现本服务会用到的三个字段（``id`` / ``event`` / ``data``）；``retry`` 与
    注释行忽略。多行 ``data`` 按规范用 ``\\n`` 拼起来。

    流结束时没有空行收尾的最后一帧照样交付：服务端关闭连接时可能来不及补空行。
    """
    parser = FrameParser()
    for raw in lines:
        event = parser.feed(raw)
        if event is not None:
            yield event
    tail = parser.flush()
    if tail is not None:
        yield tail


def _decode(payload: str) -> dict[str, Any]:
    """一帧的 ``data`` → dict。非对象载荷包成 ``{"value": ...}``。"""
    if not payload:
        return {}
    try:
        parsed: object = json.loads(payload)
    except json.JSONDecodeError:
        return {"value": payload}
    if isinstance(parsed, dict):
        return cast("dict[str, Any]", parsed)
    return {"value": parsed}


def text_of(message: dict[str, Any]) -> str:
    """一条消息 wire 里的全部文本块。``message_end.message`` 与转录同形。"""
    content = message.get("content")
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in cast("list[object]", content):
        if not isinstance(block, dict):
            continue
        typed = cast("dict[str, object]", block)
        if typed.get("type") != "text":
            continue
        text = typed.get("text")
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


def last_assistant_text(messages: Iterable[dict[str, Any]]) -> str:
    """最后一条助手消息的文本。没有助手消息时是空串。"""
    found = ""
    for message in messages:
        if message.get("role") == "assistant":
            found = text_of(message)
    return found
