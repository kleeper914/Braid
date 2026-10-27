"""转录重放：从一串消息里算出"此刻的系统提示词与工具集"。

这是 S01「系统消息既是提示词补丁，也是工具装载点」的**唯一消费入口**。Provider 不发
提示词参数，只发消息；工具声明也不在请求参数里，而在转录的系统消息里。于是每个
适配器开头上都要做同一件事：

```text
messages ──► 逐条重放系统消息 ──► 当前提示词（content + sections）
                            └──► 当前工具集（toolsAdded/toolsRemoved 折算）
```

为什么必须重放，而不是"取第一条系统消息"：

- 压缩、分支、恢复之后，转录中间的补丁消息决定了此刻的提示词（S09/S15）；
- 工具集可能被中途增删（S11 的 loadout），只看首条会拿到过期声明；
- 一旦换个"额外再存一份提示词状态"的实现，重放与存储就会不一致（PLAN §1.6-1）。

对 OpenAI 兼容端点还有一个额外步骤：**折叠**（:func:`collapse_system_messages`）。
这类端点只在开头接受一条 system 消息，所以中间的补丁必须折进首条。上游把这件事
做成显式函数 ``collapseSystemMessages``，并在 Provider 里按 ``compat`` 开关选择；
Python 侧 S03 固定折叠（见 PARITY P-13）。
"""

from __future__ import annotations

from collections.abc import Sequence

from pi_ai.types import Message, SystemMessage, Tool, TranscriptContext
from pi_ai.wire import content_text, system_message_text


def get_current_tools(messages: Sequence[Message]) -> list[Tool]:
    """按顺序应用所有系统消息的工具增删，返回当前工具集。

    顺序语义与上游一致：先移除、后添加；同名工具**保持首次出现的顺序**
    （``dict`` 的「已存在键不移动位置」与 JS ``Map`` 相同），这样请求里的工具顺序
    在多轮之间是稳定的——工具顺序变化会让部分服务的 prompt 缓存整体失效。
    """
    tools: dict[str, Tool] = {}
    for message in messages:
        if not isinstance(message, SystemMessage):
            continue
        for reference in message.tools_removed or []:
            tools.pop(reference.name, None)
        for tool in message.tools_added or []:
            tools[tool.name] = tool
    return list(tools.values())


def get_current_system_message(messages: Sequence[Message]) -> SystemMessage | None:
    """把整条转录的系统消息重放成一条：``content`` 追加，``sections`` 按名字覆盖/删除。

    ``sections`` 里值为 ``None`` 表示删除该节——这是``None``在本项目里唯一
    "不是省略"的用法（见 types.py 的约定 2）。
    """
    parts: list[str] = []
    sections: dict[str, str | None] = {}
    timestamp: int | None = None
    for message in messages:
        if not isinstance(message, SystemMessage):
            continue
        if timestamp is None:
            timestamp = message.timestamp
        text = content_text(message.content)
        if text:
            parts.append(text)
        for name, value in (message.sections or {}).items():
            if value is None:
                sections.pop(name, None)
            else:
                sections[name] = value
    tools = get_current_tools(messages)
    if timestamp is None and not tools:
        return None
    return SystemMessage(
        timestamp=0 if timestamp is None else timestamp,
        content="\n\n".join(parts),
        sections=sections or None,
        tools_added=tools or None,
    )


def get_current_system_text(messages: Sequence[Message]) -> str:
    """重放后的提示词全文（``content`` + ``sections``）。空转录返回空串。"""
    message = get_current_system_message(messages)
    if message is None:
        return ""
    return system_message_text(message)


def collapse_system_messages(context: TranscriptContext) -> TranscriptContext:
    """把所有系统消息折进开头一条，其余丢弃。

    对"只接受开头一条 system"的端点，这是唯一正确的做法：丢掉补丁消息会丢工具声明，
    逐条发送会被服务端拒掉。
    """
    head = get_current_system_message(context.messages)
    rest = [message for message in context.messages if not isinstance(message, SystemMessage)]
    if head is None:
        return TranscriptContext(messages=list(rest))
    return TranscriptContext(messages=[head, *rest])


__all__ = [
    "collapse_system_messages",
    "get_current_system_message",
    "get_current_system_text",
    "get_current_tools",
]
