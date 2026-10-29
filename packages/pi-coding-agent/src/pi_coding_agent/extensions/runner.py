"""扩展分发：按加载顺序调用处理器，把异常收成 ``extension_error``，绝不让它穿透。

对应上游 ``pi/packages/coding-agent/src/core/extensions/runner.ts``（1565 行）的
**分发骨架**（``emit`` / ``emitContext`` / ``emitToolCall`` / ``emitToolResult`` /
``emitBeforeAgentStart``）与 ``loader.ts`` 的装载部分。

## 三条规则，每条都对应一种会在真实使用中咬人的情况

**① 顺序 = 加载顺序。** 同一事件上多个处理器按扩展加载顺序、扩展内注册顺序调用。
"谁生效"因此是数据可查的：不依赖字典遍历顺序，也不依赖某个注册中心的权重字段。

**② 异常被收成数据。** 处理器抛异常不会中断分发：收成 :class:`ExtensionError`，
交给错误监听方，然后继续下一个。唯一的例外是 ``before_tool_call``——它**失败即阻断**
（fail closed）：权限钩子算不出结论时放行，等于把最需要拦的调用放过去。

**③ 返回值是"建议"，不是"副作用"。** 处理器拿到的消息列表、工具结果都是副本；
它们要改什么，得在返回值里说清楚，由内核合并。这样"这次请求为什么长这样"始终
能追到一条钩子返回值。

## 与上游的四处差异

1. **没有 UI、没有 provider、没有渲染器注册。** 这些各自依赖本仓库还没有的层。
2. **``context`` 只有一相。** 上游分红 ``context`` / ``context_with_system`` 两相
   （前者看不到系统消息，后者接管整条转录）。后者是给"必须在请求级重写提示词"的
   扩展用的，当前没有这样的扩展，写出来无人验证。
3. **命令重名不做 ``name:2`` 消歧。** 上游给重名命令生成 ``name:2`` 这样的调用名；
   这里先注册者生效，后来者被记一条 ``extension_error``。少一层"名字和调用名不同"
   的间接，代价是重名时用户看不到第二个。
4. **装载期失败直接抛异常。** 上游把它记进 ``errors`` 并继续装载其余扩展；这里
   认为"配置里写了一个跑不起来的扩展"属于配置错误，就地失败比带着半个扩展运行好。
   运行期失败才是被隔离的那种。
"""

from __future__ import annotations

import importlib.util
import inspect
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import cast

from pi_agent.tools import AgentTool
from pi_agent.types import (
    AfterToolCallContext,
    AfterToolCallResult,
    AgentEndEvent,
    AgentMessage,
    BeforeToolCallContext,
    BeforeToolCallResult,
)
from pi_ai.transcript import get_current_system_message
from pi_ai.types import ImageContent, Message, SystemMessage, TextContent
from pi_ai.wire import system_message_text
from pi_coding_agent.extensions.api import (
    AppendEntryAction,
    BeforeAgentStartEvent,
    BeforeAgentStartPatch,
    BeforeAgentStartResult,
    ContextEvent,
    ContextResult,
    Extension,
    ExtensionAPI,
    ExtensionError,
    ExtensionErrorListener,
    ExtensionHandler,
    ExtensionRuntime,
    RegisteredCommand,
    SessionBeforeCompactEvent,
    SessionBeforeCompactResult,
    SessionShutdownEvent,
    ToolCallEvent,
    ToolResultEvent,
)

logger = logging.getLogger(__name__)


class ExtensionLoadError(Exception):
    """扩展装载失败：模块导入不了、没有 ``activate``、或激活时抛了异常。

    它与运行期失败是两件事：这里**就地失败**，因为"配置里有一个跑不起来的扩展"
    没有合理的降级形态——带着半个扩展运行会让用户以为能力已经生效。
    """


@dataclass(slots=True)
class LoadedExtension:
    """一个已装载扩展的记录：名字、来源、以及它自己的注册表。"""

    name: str
    api: ExtensionAPI
    source: str = "<inline>"

    def tools(self) -> list[AgentTool]:
        """该扩展注册的工具。"""
        return self.api.tools()

    def commands(self) -> list[RegisteredCommand]:
        """该扩展注册的命令。"""
        return self.api.commands()


class ExtensionRunner:
    """全部扩展的容器与分发器。

    它只做三件事：装载/卸载、按顺序分发、把异常变成事件。它不知道 Agent、会话树、
    模型目录的存在——那些是 :class:`~pi_coding_agent.session.agent_session.AgentSession`
    的责任：会话把钩子挂到内核上，再转交给这里。
    """

    def __init__(self) -> None:
        self._extensions: list[LoadedExtension] = []
        self._runtime = ExtensionRuntime()
        self._error_listeners: list[ExtensionErrorListener] = []
        self._module_seq = 0

    # ------------------------------------------------------------ 装载/卸载

    async def load(self, extension: Extension, *, source: str = "<inline>") -> LoadedExtension:
        """激活一个扩展并记录它。

        :raises ExtensionLoadError: 名字为空/重复，或 ``activate`` 抛了异常。
        """
        name = extension.name
        if not name:
            raise ValueError("扩展必须有非空名字")
        if self.get(name) is not None:
            raise ExtensionLoadError(f"扩展 {name} 已装载")
        api = ExtensionAPI(name, self._runtime)
        try:
            outcome = extension.activate(api)
            if inspect.isawaitable(outcome):
                await outcome
        except Exception as exc:
            raise ExtensionLoadError(f"扩展 {name} 激活失败: {exc}") from exc
        loaded = LoadedExtension(name=name, api=api, source=source)
        self._extensions.append(loaded)
        await self._report_registration_conflicts(loaded)
        return loaded

    async def load_module(self, path: str | Path, *, name: str | None = None) -> LoadedExtension:
        """从 Python 文件装载扩展：模块里必须有一个 ``activate(api)`` 函数。

        按文件路径导入而不是 ``import`` 包名：扩展是用户放在任意目录下的脚本，
        不要求它可导入。模块名带序号，同一个文件被装载两次也不会共用模块对象。

        :raises ExtensionLoadError: 文件不存在、导入失败、没有 ``activate``。
        """
        module_path = Path(path).expanduser()
        if not module_path.is_file():
            raise ExtensionLoadError(f"扩展文件不存在: {path}")
        self._module_seq += 1
        spec = importlib.util.spec_from_file_location(
            f"pi_extension_{module_path.stem}_{self._module_seq}", module_path
        )
        if spec is None or spec.loader is None:
            raise ExtensionLoadError(f"无法从文件装载扩展: {path}")
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            raise ExtensionLoadError(f"扩展 {path} 导入失败: {exc}") from exc
        activate = getattr(module, "activate", None)
        if not callable(activate):
            raise ExtensionLoadError(f"扩展 {path} 没有定义 activate(api) 函数")
        return await self.load(
            _ModuleExtension(
                name or module_path.stem,
                cast("Callable[[ExtensionAPI], Awaitable[None] | None]", activate),
            ),
            source=str(module_path),
        )

    def unload(self, name: str) -> bool:
        """卸载一个扩展：它的工具、命令、处理器一起失效。

        已经产生的消息留在转录里（历史不因为卸载而改写），但下一回合的请求不再
        声明它的工具——工具声明差异由循环在请求前算出来。
        """
        for index, loaded in enumerate(self._extensions):
            if loaded.name == name:
                del self._extensions[index]
                return True
        return False

    def get(self, name: str) -> LoadedExtension | None:
        """按名字取一个已装载扩展。"""
        for loaded in self._extensions:
            if loaded.name == name:
                return loaded
        return None

    @property
    def extensions(self) -> list[LoadedExtension]:
        """已装载扩展，按加载顺序。"""
        return list(self._extensions)

    @property
    def names(self) -> list[str]:
        """已装载扩展的名字，按加载顺序。"""
        return [loaded.name for loaded in self._extensions]

    def bind_append_entry(self, action: AppendEntryAction) -> None:
        """绑定"追加自定义条目"动作。由会话在构造时调用一次。"""
        self._runtime.append_entry = action

    # ------------------------------------------------------------ 注册表读取

    def tools(self) -> list[AgentTool]:
        """全部扩展注册的工具，按加载顺序；同名先到先得（与上游一致）。"""
        tools: dict[str, AgentTool] = {}
        for loaded in self._extensions:
            for tool in loaded.tools():
                tools.setdefault(tool.name, tool)
        return list(tools.values())

    def commands(self) -> dict[str, RegisteredCommand]:
        """全部扩展注册的命令，按键名；同名先到先得。"""
        commands: dict[str, RegisteredCommand] = {}
        for loaded in self._extensions:
            for command in loaded.commands():
                commands.setdefault(command.name, command)
        return commands

    def has_handlers(self, event: str) -> bool:
        """某个事件上是否还有处理器。没有处理器时调用方可以跳过整个分发。"""
        return any(loaded.api.handlers(event) for loaded in self._extensions)

    # ---------------------------------------------------------------- 错误

    def on_error(self, listener: ExtensionErrorListener) -> Callable[[], None]:
        """注册错误监听方，返回取消注册的函数。"""
        self._error_listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._error_listeners:
                self._error_listeners.remove(listener)

        return unsubscribe

    async def _report(self, extension: str, event: str, error: BaseException | str) -> None:
        """把一个扩展失败变成 :class:`ExtensionError` 并广播。

        日志与事件都要发：事件给用户看，日志给排查用。只发事件的话，非交互模式下
        一次失败会随着进程退出而彻底消失。
        """
        detail = error if isinstance(error, str) else _describe(error)
        record = ExtensionError(extension=extension, event=event, error=detail)
        logger.warning("扩展 %s 在 %s 上失败: %s", extension, event, detail)
        for listener in list(self._error_listeners):
            outcome = listener(record)
            if inspect.isawaitable(outcome):
                await outcome

    async def _report_registration_conflicts(self, loaded: LoadedExtension) -> None:
        """把重名工具/命令记一条错误。先注册者生效，后来者可见但不静默。"""
        others = [other for other in self._extensions if other is not loaded]
        known_tools = {tool.name for other in others for tool in other.tools()}
        for tool in loaded.tools():
            if tool.name in known_tools:
                await self._report(
                    loaded.name, "register_tool", f"工具 {tool.name} 已被更早装载的扩展注册"
                )
        known_commands = {command.name for other in others for command in other.commands()}
        for command in loaded.commands():
            if command.name in known_commands:
                await self._report(
                    loaded.name,
                    "register_command",
                    f"命令 /{command.name} 已被更早装载的扩展注册",
                )

    # ---------------------------------------------------------------- 分发

    async def emit(self, event: AgentEndEvent | SessionShutdownEvent) -> None:
        """观察型事件：分发完就结束，返回值忽略。

        处理器慢会拖慢 run（``agent_end`` 的订阅者是 run 的一部分）。所以观察型处理器
        只应做通知类的工作，长任务要先排队。
        """
        for loaded, handler in self._handlers(event.type):
            try:
                outcome = handler(event)
                if inspect.isawaitable(outcome):
                    await outcome
            except Exception as exc:
                await self._report(loaded.name, event.type, exc)

    async def emit_before_agent_start(self, event: BeforeAgentStartEvent) -> BeforeAgentStartResult:
        """``before_agent_start``：逐节合并提示词改动，收集要追加的消息。

        每个处理器看到的分节都是**前面处理器改过之后**的版本，所以同节冲突由
        加载顺序决定——最后改的那次生效。
        """
        sections: dict[str, str] = dict(event.sections)
        messages: list[AgentMessage] = []
        for loaded, handler in self._handlers("before_agent_start"):
            current = replace(
                event, sections=dict(sections), system_prompt=render_prompt_sections(sections)
            )
            try:
                outcome = handler(current)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
            except Exception as exc:
                await self._report(loaded.name, "before_agent_start", exc)
                continue
            if outcome is None:
                continue
            if not isinstance(outcome, BeforeAgentStartPatch):
                await self._report(
                    loaded.name,
                    "before_agent_start",
                    f"处理器必须返回 BeforeAgentStartPatch 或 None，收到 {type(outcome).__name__}",
                )
                continue
            if outcome.sections:
                for name, text in outcome.sections.items():
                    if text is None:
                        sections.pop(name, None)
                    else:
                        sections[name] = text
            if outcome.message is not None:
                # ``CustomMessage.role`` 是 ``ClassVar``，结构上不满足 ``CustomAgentMessage``
                # 对可变属性的要求（原因见 :mod:`pi_agent.types` 的注解）。循环只读
                # ``role``，``convert_to_llm`` 按类型分派，所以这里收窄是安全的。
                messages.append(cast("AgentMessage", outcome.message))
        return BeforeAgentStartResult(sections=sections, messages=messages)

    async def emit_context(self, messages: Sequence[AgentMessage]) -> list[AgentMessage]:
        """``context``：逐个处理器改写对话，返回最终要发给模型的那份。

        每个处理器只看得到**对话**（系统消息被摘掉）；返回之后内核把系统消息放回去。
        没改就原样返回同一个列表，这样"没动过"与"动成了空列表"不会混淆。
        """
        current: list[AgentMessage] = list(messages)
        for loaded, handler in self._handlers("context"):
            visible: list[AgentMessage] = [
                message for message in current if message.role != "system"
            ]
            snapshot = list(visible)
            try:
                outcome = handler(ContextEvent(messages=visible))
                if inspect.isawaitable(outcome):
                    outcome = await outcome
            except Exception as exc:
                await self._report(loaded.name, "context", exc)
                continue
            if outcome is None:
                # 处理器可能原地改过 event.messages；没改就跳过。
                if _same_messages(visible, snapshot):
                    continue
                current = _restore_system_messages(current, snapshot, visible)
                continue
            if not isinstance(outcome, ContextResult):
                await self._report(
                    loaded.name,
                    "context",
                    f"处理器必须返回 ContextResult 或 None，收到 {type(outcome).__name__}",
                )
                continue
            if outcome.messages is None:
                continue
            current = _restore_system_messages(current, snapshot, outcome.messages)
        return current

    async def emit_before_tool_call(
        self, context: BeforeToolCallContext
    ) -> BeforeToolCallResult | None:
        """``before_tool_call``：任一处理器阻断即阻断；处理器抛异常按阻断处理。

        失败即阻断（fail closed）不是保守，是唯一说得通的选择：权限钩子的异常通常
        意味着"我把策略读错了"，这时放行等于放过去一个本该被拦的调用。
        """
        event = ToolCallEvent(
            tool_name=context.tool_call.name,
            tool_call_id=context.tool_call.id,
            args=dict(context.args),
        )
        result: BeforeToolCallResult | None = None
        for loaded, handler in self._handlers("before_tool_call"):
            try:
                outcome = handler(event)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
            except Exception as exc:
                await self._report(loaded.name, "before_tool_call", exc)
                return BeforeToolCallResult(
                    block=True, reason=f"扩展 {loaded.name} 出错，调用被阻断: {_describe(exc)}"
                )
            if outcome is None:
                continue
            if not isinstance(outcome, BeforeToolCallResult):
                await self._report(
                    loaded.name,
                    "before_tool_call",
                    f"处理器必须返回 BeforeToolCallResult 或 None，收到 {type(outcome).__name__}",
                )
                continue
            if outcome.block:
                return outcome
            result = outcome
        return result

    async def emit_after_tool_call(
        self, context: AfterToolCallContext
    ) -> AfterToolCallResult | None:
        """``after_tool_call``：字段级合并多个处理器的覆盖。

        每个处理器看到的是**前面改过之后**的结果。覆盖了 ``content`` 却没给
        ``structured_content`` 时，结构化结果一并作废——两份内容不一致比没有更糟。
        """
        content: list[TextContent | ImageContent] = list(context.result.content)
        details = context.result.details
        structured = context.result.structured_content
        is_error = context.is_error
        usage = context.result.usage
        modified = False
        for loaded, handler in self._handlers("after_tool_call"):
            event = ToolResultEvent(
                tool_name=context.tool_call.name,
                tool_call_id=context.tool_call.id,
                args=dict(context.args),
                content=list(content),
                details=details,
                structured_content=structured,
                is_error=is_error,
                usage=usage,
            )
            try:
                outcome = handler(event)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
            except Exception as exc:
                await self._report(loaded.name, "after_tool_call", exc)
                continue
            if outcome is None:
                continue
            if not isinstance(outcome, AfterToolCallResult):
                await self._report(
                    loaded.name,
                    "after_tool_call",
                    f"处理器必须返回 AfterToolCallResult 或 None，收到 {type(outcome).__name__}",
                )
                continue
            if outcome.content is not None:
                content = list(outcome.content)
                if outcome.structured_content is None:
                    structured = None
                modified = True
            if outcome.details is not None:
                details = outcome.details
                modified = True
            if outcome.structured_content is not None:
                structured = outcome.structured_content
                modified = True
            if outcome.is_error is not None:
                is_error = outcome.is_error
                modified = True
            if outcome.usage is not None:
                usage = outcome.usage
                modified = True
        if not modified:
            return None
        return AfterToolCallResult(
            content=list(content),
            details=details,
            structured_content=structured,
            is_error=is_error,
            usage=usage,
        )

    async def emit_session_before_compact(
        self, event: SessionBeforeCompactEvent
    ) -> SessionBeforeCompactResult | None:
        """``session_before_compact``：取消优先，否则用最后一个给出的摘要。"""
        result: SessionBeforeCompactResult | None = None
        for loaded, handler in self._handlers("session_before_compact"):
            try:
                outcome = handler(event)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
            except Exception as exc:
                await self._report(loaded.name, "session_before_compact", exc)
                continue
            if outcome is None:
                continue
            if not isinstance(outcome, SessionBeforeCompactResult):
                await self._report(
                    loaded.name,
                    "session_before_compact",
                    f"处理器必须返回 SessionBeforeCompactResult 或 None，"
                    f"收到 {type(outcome).__name__}",
                )
                continue
            if outcome.cancel:
                return outcome
            result = outcome
        return result

    def _handlers(self, event: str) -> list[tuple[LoadedExtension, ExtensionHandler]]:
        """``(扩展, 处理器)`` 列表，按加载顺序与注册顺序。

        先取快照再迭代：处理器在分发过程中取消订阅或装载新扩展，都不影响这一轮
        （与上游 ``snapshotEventHandlers`` 一致）。
        """
        pairs: list[tuple[LoadedExtension, ExtensionHandler]] = []
        for loaded in self._extensions:
            for handler in loaded.api.handlers(event):
                pairs.append((loaded, handler))
        return pairs


@dataclass(slots=True)
class _ModuleExtension:
    """模块文件装载出来的扩展：模块里的 ``activate`` 就是激活函数。"""

    name: str
    activate_fn: Callable[[ExtensionAPI], Awaitable[None] | None]

    def activate(self, api: ExtensionAPI) -> Awaitable[None] | None:
        return self.activate_fn(api)


def render_prompt_sections(sections: dict[str, str]) -> str:
    """把分节渲染成一段提示词文本，与转录重放的结果一致。"""
    return system_message_text(
        SystemMessage(
            timestamp=0, content="", sections={name: text for name, text in sections.items()}
        )
    )


def _same_messages(left: Sequence[AgentMessage], right: Sequence[AgentMessage]) -> bool:
    """逐条按**身份**比较。消息是值相等的 dataclass，用 ``==`` 会把"换成一条内容
    相同的消息"误判成"没改"。"""
    return len(left) == len(right) and all(a is b for a, b in zip(left, right, strict=True))


def _restore_system_messages(
    current: Sequence[AgentMessage],
    visible_snapshot: Sequence[AgentMessage],
    returned: Sequence[AgentMessage],
) -> list[AgentMessage]:
    """把系统消息放回一份被改写过的对话。

    对话没变时返回**原来的列表**：多轮之间保持同一份系统消息，模型的缓存前缀才
    不会因为一次无关的 ``context`` 处理器而失效。对话变了则只保留重放出来的那一条
    提示词，放在最前面——剪枝、切片、从摘要重建都不能把提示词丢掉。
    """
    if _same_messages(returned, visible_snapshot):
        return list(current)
    head = get_current_system_message(cast("list[Message]", list(current)))
    if head is None:
        return list(returned)
    return [head, *returned]


def _describe(error: BaseException) -> str:
    """异常 → 一行文本。空消息的异常只留类名。"""
    return str(error) or type(error).__name__


__all__ = [
    "ExtensionLoadError",
    "ExtensionRunner",
    "LoadedExtension",
    "render_prompt_sections",
]
