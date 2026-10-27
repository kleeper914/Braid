"""待注入消息队列：steering 与 follow-up 共用的排队原语。

对应上游 `pi/packages/agent/src/agent.ts` 里的 ``PendingMessageQueue``（TS 侧是
``Agent`` 内部的一个私有类，Python 侧单独成文件，因为它有两个真实调用点：steering 与
follow-up，而这两条队列的模式可以各自配置）。

## 队列不负责时机

这个类只回答三个问题："现在有几条"、"下一条（或下一批）是哪几条"、"取走它们"。
**什么时候问**由 :mod:`pi_agent.loop` 决定，那里有两条不同的注入点：

- steering 在每个回合结束、下一次请求之前问；
- follow-up 只在"本来要停下来"时问。

把时机写进队列，会让同一个数据结构承担两件互相冲突的事：队列说"我有消息"，调用方
却要判断"现在该不该取"。分开之后，``peek`` 与 ``drain`` 是纯粹的读写，时机错了在
循环里一眼能看到。

## 两种模式

``one-at-a-time`` 每次只交最旧的一条，其余留在队列里等下一个注入点。这是默认值：
用户在 Agent 干活时连发三条指令，通常希望模型逐条回应，而不是把三条揉进一个回合。
``all`` 一次交全部，适合"这几条必须一起看"的场景（例如一组相关的上下文补丁）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pi_agent.types import AgentMessage

#: 队列的取出方式。
#:
#: - ``one-at-a-time``：每次只取最旧的一条。
#: - ``all``：一次取走全部。
type QueueMode = Literal["all", "one-at-a-time"]


@dataclass(slots=True)
class PendingMessageQueue:
    """先进先出的消息队列，按 :attr:`mode` 决定一次取几条。

    ``peek`` 与 ``drain`` 的区别只在"取不取走"：``peek`` 用于"预览下一步会注入什么"
    （UI 显示待处理指令），``drain`` 用于真正的注入。两者返回的都是**新列表**，
    调用方改它不会改到队列内部。
    """

    mode: QueueMode = "one-at-a-time"
    _messages: list[AgentMessage] = field(default_factory=list[AgentMessage])

    def enqueue(self, message: AgentMessage) -> None:
        """排到队尾。允许同一对象重复入队：两条内容相同的指令是两条指令。"""
        self._messages.append(message)

    def has_items(self) -> bool:
        """队列里还有没有消息。"""
        return bool(self._messages)

    def __len__(self) -> int:
        return len(self._messages)

    def peek(self) -> list[AgentMessage]:
        """按当前模式选出**下一次注入**的那批消息，但不取走。"""
        if self.mode == "all":
            return list(self._messages)
        return self._messages[:1]

    def drain(self) -> list[AgentMessage]:
        """取走 :meth:`peek` 选出的那批消息。

        ``one-at-a-time`` 模式下，剩余消息的顺序保持不变——用户连发三条时，第二、
        第三条的先后是用户给的顺序，不是调度器的顺序。
        """
        drained = self.peek()
        self._messages = self._messages[len(drained) :]
        return drained

    def clear(self) -> None:
        """丢掉全部待注入消息。用于 ``Agent.reset`` 与显式清空。"""
        self._messages = []


__all__ = ["PendingMessageQueue", "QueueMode"]
