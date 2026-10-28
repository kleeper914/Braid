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

S11 往这张图里补了反向的那一问：**可执行工具集怎么变成转录增量**。
:func:`get_tool_state_changes` 比较"模型当前看到的声明"与"我们真的能执行什么"，
:func:`to_tool_declaration` 先把两边归一化到同一个形状。只做加法是不够的——
同名工具的 schema 改过时必须同时发移除与添加，否则模型手里会有两份冲突的定义。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from copy import deepcopy
from dataclasses import dataclass, field

from pi_ai.types import Message, SystemMessage, Tool, ToolReference, TranscriptContext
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


# ------------------------------------------------------------------ 工具状态差异
#
# 转录里的 ``tools_added`` / ``tools_removed`` 是**增量**：重放才有当前工具集。
# 于是"把可执行工具集变成增量"必须先回答两个问题：
#
# 1. 哪些字段算"声明"？``Tool`` 只有名字、描述、参数，参数里却可能塞着只对执行有意义的
#    东西。:func:`to_tool_declaration` 做归一化，让比较只看模型能看见的部分。
# 2. 两份声明算不算同一个接口？同名但描述或 schema 改过，就是"先移除、再添加"——
#    只发添加会让模型看到两份冲突的定义（PARITY P-44）。


def to_tool_declaration(tool: Tool) -> Tool:
    """归一化成纯粹的模型可见声明，参数做一次深拷贝。

    深拷贝是必要的：调用方常常把自己的 schema 字典交给声明，之后又原地改它。
    共享引用会让"上一次声明"跟着一起变，差异计算随之失真。
    """
    return Tool(
        name=tool.name,
        description=tool.description,
        parameters=deepcopy(tool.parameters),
        extra=deepcopy(tool.extra),
    )


def _declaration_key(tool: Tool) -> str:
    """声明之间的可比较文本：键排序后的紧凑 JSON。

    排序让"同样的 schema、不同的键顺序"判为相等——键顺序不影响模型怎么看这个接口，
    而 Pi 用 ``JSON.stringify`` 直接比字符串，会把这种情况误判成"接口变了"（PARITY P-44）。
    走 JSON 文本而不是 Python ``==``，是为了避开 ``True == 1`` 与 ``1.0 == 1``：
    在 JSON 里它们是三种不同的写法，在 Python 里却相等。
    """
    normalized = to_tool_declaration(tool)
    return json.dumps(
        {
            "name": normalized.name,
            "description": normalized.description,
            "parameters": normalized.parameters,
            "extra": normalized.extra,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def declarations_equal(left: Tool, right: Tool) -> bool:
    """两个声明是否向模型描述同一个接口。"""
    return _declaration_key(left) == _declaration_key(right)


@dataclass(slots=True)
class ToolStateChanges:
    """两份工具状态之间的差异。

    ``tools_added`` 是**完整声明**，因为模型没见过它们；``tools_removed`` 只需名字，
    模型本来就知道那个工具是什么。改过定义的函数同时出现在两边，顺序是"先移除、后添加"。
    """

    tools_added: list[Tool] = field(default_factory=list[Tool])
    tools_removed: list[ToolReference] = field(default_factory=list[ToolReference])

    @property
    def is_empty(self) -> bool:
        """没有任何变化。空差异不该产生系统消息。"""
        return not self.tools_added and not self.tools_removed


def get_tool_state_changes(previous: Sequence[Tool], current: Sequence[Tool]) -> ToolStateChanges:
    """比较两个完整的工具状态，得出要发给模型的增量。"""
    previous_by_name = {tool.name: tool for tool in previous}
    current_by_name = {tool.name: tool for tool in current}
    return ToolStateChanges(
        tools_added=[
            to_tool_declaration(tool)
            for tool in current
            if tool.name not in previous_by_name
            or not declarations_equal(previous_by_name[tool.name], tool)
        ],
        tools_removed=[
            ToolReference(name=tool.name)
            for tool in previous
            if tool.name not in current_by_name
            or not declarations_equal(tool, current_by_name[tool.name])
        ],
    )


def get_declared_tools(messages: Sequence[Message]) -> list[Tool]:
    """转录里出现过的全部工具定义，按首次声明顺序。

    与 :func:`get_current_tools` 的区别：那个是"此刻可用"，这个是"曾经声明过"。
    恢复、压缩、分支之后核对"模型到底见过哪些定义"要用后者。
    """
    definitions: dict[str, Tool] = {}
    for message in messages:
        if not isinstance(message, SystemMessage):
            continue
        for tool in message.tools_added or []:
            definitions.setdefault(tool.name, tool)
    return list(definitions.values())


__all__ = [
    "ToolStateChanges",
    "collapse_system_messages",
    "declarations_equal",
    "get_current_system_message",
    "get_current_system_text",
    "get_current_tools",
    "get_declared_tools",
    "get_tool_state_changes",
    "to_tool_declaration",
]
