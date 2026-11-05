"""扩展的注册面与事件类型：内核不认识扩展，扩展只认识这个对象。

对应上游 ``pi/packages/coding-agent/src/core/extensions/types.ts``（2308 行）的
**公开面**与 ``loader.ts`` 的 ``createExtensionAPI``（247–560 行）。分发与错误隔离
在 :mod:`.runner`。

## 三个扩展点，回答三个不同的问题

| 扩展点 | 形状 | 谁拥有结果 |
|---|---|---|
| 观察 | ``on("agent_end", ...)`` | 没人要结果，返回值被忽略 |
| 钩子 | ``on("before_tool_call", ...)`` | 返回值**参与决策**：阻断、改写、替换 |
| 注册 | ``register_tool`` / ``register_command`` | 名字进注册表，之后按名查找 |

三者不能合并成一个 ``hook`` 概念：观察型回调可以并发、可以丢；改写型回调必须串行、
必须能说出"我改了哪个字段"；注册型回调根本不发生在运行期，它发生在装载期。

## 为什么不做"继承 AgentSession 覆写方法"

继承把内核和扩展焊死：扩展要覆写 ``prompt`` 就得复制一份编排逻辑，内核改一次
它就得跟一次；两个扩展都要覆写时，Python 的方法解析顺序会替用户决定谁生效。
注册 + 钩子把这件事变成数据：谁先注册谁先跑，顺序可读、可断言、可卸载。

## 「扩展不能直接改 ``Agent.state``」

本模块**没有**任何暴露 ``Agent`` 或 ``AgentSession`` 的方法。扩展能做的事都在
:class:`ExtensionAPI` 上：注册工具/命令、订阅事件、往会话里追加一条不进模型上下文
的条目（:meth:`ExtensionAPI.append_entry`）。改转录、改工具集、改提示词都必须
经由钩子的返回值回到内核，由内核决定要不要接受——这样"扩展做的事"永远是
可审计的输入，而不是一个已经发生的副作用。

## 只建模 7 个事件

上游有 40 多个事件（provider 请求头、UI 提示、资源发现、树导航…）。这里保留
PLAN S18 列出的子集：``before_agent_start``、``context``、``before_tool_call``、
``after_tool_call``、``session_before_compact``、``agent_end``、``session_shutdown``。
其余事件各自依赖本仓库还没有的东西（provider 请求体、TUI、资源装载），
写出"永远不会有实例的事件类型"只会让 README 比代码长。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Protocol, runtime_checkable

from pi_agent.tools import AgentTool
from pi_agent.types import AgentMessage
from pi_ai.types import ImageContent, JsonValue, TextContent, Usage
from pi_coding_agent.session.entries import CustomMessage, SessionEntry

if TYPE_CHECKING:
    from pi_coding_agent.compaction.prepare import CompactionPreparation
    from pi_coding_agent.compaction.summarize import CompactionResult

#: 可注册的事件名。取值就是分发时用的键，也是报错文本里的 ``event`` 字段。
type ExtensionEventName = Literal[
    "before_agent_start",
    "context",
    "before_tool_call",
    "after_tool_call",
    "session_before_compact",
    "agent_end",
    "session_shutdown",
]

#: 事件处理器。同步/异步均可；返回值按事件各自的语义解释（观察型忽略）。
#:
#: 用 ``Any`` 是刻意的：注册表是**异构**的（同一个 dict 里装七种签名），
#: 用 ``object`` 会让每个调用点都要 cast，用协议族又得为七个事件各写一个 Protocol
#: 再写一层重载。代价是这里丢掉了类型检查，收益是分发循环只有一份。
type ExtensionHandler = Callable[[Any], Awaitable[Any] | Any]

#: 命令处理器：收到参数原文（第一个空格之后的部分），做的动作由扩展决定。
type CommandHandler = Callable[[str], Awaitable[None] | None]

#: 往会话里追加一条自定义条目（不进模型上下文）。返回条目 id。
type AppendEntryAction = Callable[[str, JsonValue | None], str]


# ---------------------------------------------------------------------- 事件


@dataclass(slots=True, kw_only=True)
class BeforeAgentStartEvent:
    """一次 run 开始之前。扩展可以改提示词分节、追加一条消息。

    ``sections`` 是**当前**分节（已带标签，与转录里那条系统消息同形），
    ``system_prompt`` 是把它重放成一段文本的结果——给只读的处理器看，
    改这份副本不会影响任何东西。
    """

    #: 触发这次 run 的原文。``message_type="custom"`` 时为空（由扩展消息触发）。
    prompt: str | None = None
    system_prompt: str = ""
    sections: dict[str, str] = field(default_factory=dict[str, str])
    message_type: Literal["user", "custom"] = "user"

    type: ClassVar[Literal["before_agent_start"]] = "before_agent_start"


@dataclass(slots=True)
class BeforeAgentStartPatch:
    """单个 ``before_agent_start`` 处理器想做的改动。

    ``sections`` 是**逐节补丁**：写字符串表示替换该节，写 ``None`` 表示删除。
    后加载的扩展看到前面改过的结果，所以"两个扩展改同一节"由加载顺序决定。
    ``message`` 会被追加到转录（在用户消息之前），进模型上下文。

    与 :class:`BeforeAgentStartResult` 分成两个类型，是因为它们回答两个不同的问题：
    处理器说的是"我要改哪几节"，分发器说的是"合并之后提示词是什么"。用同一个类
    装两件事，读代码的人永远分不清手上这份是补丁还是全量。
    """

    sections: dict[str, str | None] | None = None
    message: CustomMessage | None = None


@dataclass(slots=True)
class BeforeAgentStartResult:
    """全部分发结束后的提示词与待追加消息（由 :mod:`.runner` 产出）。"""

    #: 合并之后的全部分节（已带标签）。会话直接拿它去算转录增量。
    sections: dict[str, str] = field(default_factory=dict[str, str])
    #: 处理器追加的消息，按加载顺序。它们在用户消息之前进转录。
    messages: list[AgentMessage] = field(default_factory=list[AgentMessage])


@dataclass(slots=True, kw_only=True)
class ContextEvent:
    """一次模型请求之前，扩展看到的对话。

    ``messages`` 里**没有系统消息**：提示词与工具声明属于内核，处理器改不到它们，
    也不需要小心保留它们（返回后内核会把系统消息放回去）。
    """

    messages: list[AgentMessage] = field(default_factory=list[AgentMessage])

    type: ClassVar[Literal["context"]] = "context"


@dataclass(slots=True)
class ContextResult:
    """``context`` 的返回值。``None`` 或 ``messages=None`` 表示不改。"""

    messages: list[AgentMessage] | None = None


@dataclass(slots=True, kw_only=True)
class ToolCallEvent:
    """一次工具调用已通过参数校验、即将执行。

    ``args`` 是**已修补、已校验**的副本（模型原文在助手消息里）。钩子决定放不放行：
    返回 :class:`~pi_agent.types.BeforeToolCallResult` 表达"阻断/终止"，返回 ``None``
    表示放行。
    """

    tool_name: str
    tool_call_id: str
    args: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    type: ClassVar[Literal["before_tool_call"]] = "before_tool_call"


@dataclass(slots=True, kw_only=True)
class ToolResultEvent:
    """一次工具执行完成、结果还没进转录。

    ``content`` / ``details`` / ``structured_content`` / ``is_error`` 是**当前**的值：
    前一个处理器改过的话，后一个看到的是改过的。返回
    :class:`~pi_agent.types.AfterToolCallResult` 做字段级覆盖；``None`` 表示不改。
    """

    tool_name: str
    tool_call_id: str
    args: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])
    content: list[TextContent | ImageContent] = field(
        default_factory=list[TextContent | ImageContent]
    )
    details: JsonValue = None
    structured_content: JsonValue = None
    is_error: bool = False
    usage: Usage | None = None

    type: ClassVar[Literal["after_tool_call"]] = "after_tool_call"


@dataclass(slots=True, kw_only=True)
class SessionBeforeCompactEvent:
    """压缩即将开始。扩展可以取消它，或直接给出摘要。

    ``preparation`` 是压缩的**唯一决策产物**（摘要哪些消息、从哪条开始保留）：
    想改摘要范围就改这里的前提，想换摘要文本就返回 ``compaction``。
    """

    preparation: CompactionPreparation
    branch_entries: list[SessionEntry]
    custom_instructions: str | None = None
    reason: Literal["manual", "threshold", "overflow"] = "manual"
    will_retry: bool = False

    type: ClassVar[Literal["session_before_compact"]] = "session_before_compact"


@dataclass(slots=True)
class SessionBeforeCompactResult:
    """``session_before_compact`` 的返回值。``cancel`` 优先于 ``compaction``。"""

    cancel: bool = False
    compaction: CompactionResult | None = None


@dataclass(slots=True, kw_only=True)
class SessionShutdownEvent:
    """会话即将释放。扩展在这里关掉自己开的资源（必须幂等）。"""

    reason: Literal["quit"] = "quit"

    type: ClassVar[Literal["session_shutdown"]] = "session_shutdown"


# ---------------------------------------------------------------------- 错误


@dataclass(slots=True, kw_only=True)
class ExtensionError:
    """一次被隔离的扩展失败。

    它**不是**异常出口：扩展抛出的异常在这里被收成数据，主流程继续。三条信息缺一
    不可——``extension`` 说明是谁，``event`` 说明在哪个钩子上，``error`` 说明为什么。
    """

    extension: str
    event: str
    error: str

    type: ClassVar[Literal["extension_error"]] = "extension_error"


type ExtensionErrorListener = Callable[[ExtensionError], Awaitable[None] | None]


# ------------------------------------------------------------------ 注册项


@dataclass(slots=True, kw_only=True)
class RegisteredCommand:
    """扩展注册的 slash 命令。

    ``description`` 只用于 ``/help``。``name`` 不含前导 ``/``：斜杠是"这是命令"的
    标记，不是名字的一部分。
    """

    name: str
    handler: CommandHandler
    description: str = ""
    extension: str = ""

    @property
    def usage(self) -> str:
        """``/help`` 里显示的用法串。"""
        return f"/{self.name} [参数]"


# ------------------------------------------------------------------ 运行时


@dataclass(slots=True)
class ExtensionRuntime:
    """扩展与会话之间的**动作**通道（上游 ``ExtensionRuntime`` 的动作部分）。

    注册发生在装载期（会话可能还不存在），动作只在运行期可用。上游的做法是给每个
    动作准备一个"未绑定就抛错"的桩；这里用 ``None`` 表示未绑定，调用点直接报错，
    比桩函数少一层间接。

    为什么动作不放在 :class:`ExtensionAPI` 上直接持有会话对象：那样扩展就能顺着
    ``api.session`` 摸到全部状态，"只能通过 API"这条约束会立刻失效。这里只开一个
    明确的洞：追加条目。
    """

    append_entry: AppendEntryAction | None = None


# ------------------------------------------------------------------ 扩展


@runtime_checkable
class Extension(Protocol):
    """一个扩展：一个名字 + 一个激活函数。

    ``activate`` 同步或异步均可。它在装载期被调用一次，参数是这个扩展专属的
    :class:`ExtensionAPI`——注册项写进那个对象，因此"哪个扩展注册了什么"永远清楚，
    卸载时按对象整体摘掉，不需要反查。
    """

    name: str

    def activate(self, api: ExtensionAPI) -> Awaitable[None] | None: ...


@dataclass(slots=True)
class InlineExtension:
    """用函数定义的小扩展，省掉一个只有一个方法的类。

    它和模块扩展走完全相同的装载路径（:meth:`ExtensionRunner.load`），测试与示例
    因此不需要为"内联"和"文件"准备两套装配。
    """

    name: str
    activate_fn: Callable[[ExtensionAPI], Awaitable[None] | None]

    def activate(self, api: ExtensionAPI) -> Awaitable[None] | None:
        return self.activate_fn(api)


# -------------------------------------------------------------------- API


@dataclass(slots=True)
class _RegisteredHandler:
    """一条订阅记录。``active`` 是取消订阅的标记（见 :meth:`ExtensionAPI.on`）。"""

    handler: ExtensionHandler
    active: bool = True


class ExtensionAPI:
    """交给扩展的注册面，同时是这个扩展的注册表。

    写入面是 :meth:`on` / :meth:`register_tool` / :meth:`register_command` /
    :meth:`append_entry`；读取面（``handlers`` / ``tools`` / ``commands``）只给
    :class:`~pi_coding_agent.extensions.runner.ExtensionRunner` 用。两者放在同一个
    对象上不是省事：注册项天然属于"注册它的那个扩展"，拆成两个对象就要维护两张
    表之间的对应关系，卸载时还得两边一起清。
    """

    def __init__(self, name: str, runtime: ExtensionRuntime) -> None:
        self._name = name
        self._runtime = runtime
        self._handlers: dict[str, list[_RegisteredHandler]] = {}
        self._tools: dict[str, AgentTool] = {}
        self._commands: dict[str, RegisteredCommand] = {}

    @property
    def name(self) -> str:
        """扩展名。用于错误报告与命令归属。"""
        return self._name

    # ---------------------------------------------------------------- 订阅

    def on(self, event: ExtensionEventName, handler: ExtensionHandler) -> Callable[[], None]:
        """订阅一个事件，返回取消订阅的函数。

        同一个事件可以注册多个处理器，按注册顺序调用。取消订阅只影响**之后**的
        分发，正在进行的那一轮照旧跑完。
        """
        registration = _RegisteredHandler(handler=handler)
        self._handlers.setdefault(event, []).append(registration)

        def unsubscribe() -> None:
            registration.active = False

        return unsubscribe

    # ---------------------------------------------------------------- 注册

    def register_tool(self, tool: AgentTool) -> None:
        """注册一个模型可调用的工具。

        ``tool.parameters`` 必须是对象型 JSON Schema——校验靠它，声明也靠它。
        同名工具在本扩展内后注册者替换先注册者；跨扩展先加载者生效（由 runner 决定）。
        """
        if not tool.name:
            raise ValueError("工具必须有非空名字")
        require_parameters_schema(tool.name, tool.parameters)
        self._tools[tool.name] = tool

    def unregister_tool(self, name: str) -> bool:
        """撤下一个本扩展注册的工具。返回是否真的移除了。

        典型调用方是 MCP：服务端可以随时改工具表（``tools/list_changed``），撤下的
        工具必须从可执行集合里消失，循环下一次请求才会告诉模型"这个工具没了"。
        注册表按扩展隔离，所以它只能撤掉自己注册的那一份。
        """
        return self._tools.pop(name, None) is not None

    def register_command(
        self, name: str, handler: CommandHandler, *, description: str = ""
    ) -> None:
        """注册一个 slash 命令。``name`` 不含前导 ``/``，只含小写字母、数字、``_``、``-``。"""
        normalized = name.strip().lstrip("/")
        if not normalized:
            raise ValueError("命令必须有非空名字")
        if not _COMMAND_NAME.fullmatch(normalized):
            raise ValueError(f"非法命令名: {name}（只允许小写字母、数字、下划线、连字符）")
        if normalized in self._commands:
            raise ValueError(f"命令 /{normalized} 已被本扩展注册过")
        self._commands[normalized] = RegisteredCommand(
            name=normalized, handler=handler, description=description, extension=self._name
        )

    # ---------------------------------------------------------------- 动作

    def append_entry(self, custom_type: str, data: JsonValue | None = None) -> str:
        """往会话追加一条自定义条目，返回条目 id。

        这类条目**不进模型上下文**（与 ``CustomMessage`` 相反）：它适合放"这次会话
        用过哪些临时文件"这种只给扩展自己看的状态。恢复会话时按分支读回来。
        """
        action = self._runtime.append_entry
        if action is None:
            raise RuntimeError("扩展动作在装载期不可用：append_entry 需要先绑定会话")
        if not custom_type:
            raise ValueError("自定义条目必须有非空 customType")
        return action(custom_type, data)

    # -------------------------------------------------------------- 读取面

    def handlers(self, event: str) -> list[ExtensionHandler]:
        """某个事件上仍然有效的处理器，按注册顺序。"""
        return [
            registration.handler
            for registration in self._handlers.get(event, ())
            if registration.active
        ]

    def tools(self) -> list[AgentTool]:
        """已注册的工具，按注册顺序。"""
        return list(self._tools.values())

    def commands(self) -> list[RegisteredCommand]:
        """已注册的命令，按注册顺序。"""
        return list(self._commands.values())

    def event_names(self) -> Sequence[str]:
        """该扩展订阅了哪些事件（按名字排序），用于诊断输出。"""
        return sorted(self._handlers)

    def __repr__(self) -> str:
        return (
            f"ExtensionAPI({self._name!r}, tools={list(self._tools)}, "
            f"commands={list(self._commands)}, events={self.event_names()})"
        )


#: 合法的命令名：小写字母开头，只含小写字母、数字、下划线、连字符。
_COMMAND_NAME = re.compile(r"^[a-z][a-z0-9_-]*$")


def require_parameters_schema(tool_name: str, parameters: object) -> None:
    """检查工具参数是对象型 JSON Schema。

    参数声明成 ``object`` 而不是 ``dict``：扩展可能从 JSON 配置里读参数、也可能
    绕过类型标注动态构造工具。校验必须在运行期真的发生，不能因为"类型标注说是 dict"
    就省掉。
    """
    if not isinstance(parameters, dict):
        raise ValueError(f"工具 {tool_name} 的 parameters 必须是 JSON Schema 对象")


__all__ = [
    "AppendEntryAction",
    "BeforeAgentStartEvent",
    "BeforeAgentStartPatch",
    "BeforeAgentStartResult",
    "CommandHandler",
    "ContextEvent",
    "ContextResult",
    "Extension",
    "ExtensionAPI",
    "ExtensionError",
    "ExtensionErrorListener",
    "ExtensionEventName",
    "ExtensionHandler",
    "ExtensionRuntime",
    "InlineExtension",
    "RegisteredCommand",
    "SessionBeforeCompactEvent",
    "SessionBeforeCompactResult",
    "SessionShutdownEvent",
    "ToolCallEvent",
    "ToolResultEvent",
]
