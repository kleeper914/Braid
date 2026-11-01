"""有状态 Agent：把低层循环包成"可以一直对话"的对象。

对应上游 `pi/packages/agent/src/agent.ts`（623 行）。低层循环是**一次性的**：给 prompt、
跑到底、返回消息列表。真实产品需要的是长期存在的对象——它持有转录、能被订阅、能在模型
干活时插入新指令、能被打断、能等到真正空闲。这个模块就是那层壳。

## 它管的四件事

1. **转录**：``state.messages`` 是唯一历史。循环拿到的是一份快照，循环里的追加通过
   ``message_end`` 事件回到状态里。所以"转录"和"这一轮跑的内容"是同一份数据的两种视图，
   不存在第二份历史。
2. **生命周期**：一次 run 从 ``prompt``/``continue_`` 开始，到 ``agent_end`` 的**订阅者
   全部完成**为止。``state.is_streaming`` 覆盖整个区间，``wait_for_idle`` 也等到那一刻。
   少等一步的后果是：调用方以为可以安全写盘了，最后一个监听器还在读转录。
3. **队列**：``steer()`` 在回合边界注入，``follow_up()`` 等它本来要停的时候再注入。
   两者都只是入队，真正的注入点在循环里（``AgentLoopConfig.get_steering_messages`` /
   ``get_follow_up_messages``）。
4. **取消**：``abort()`` 只立一个取消标志。循环与 Provider 在各自的安全点退出，产出一条
   ``stop_reason="aborted"`` 的助手消息——取消是数据，不是异常穿透（见
   :mod:`pi_ai.cancel`）。

## 三处容易写错的地方

**① ``agent_end`` 不等于空闲。**
``agent_end`` 是循环发出的最后一个事件，但它自己的订阅者可能还要写会话文件、刷 UI。
``is_streaming`` 与 ``wait_for_idle`` 都要等到订阅者结束——这就是"订阅者是 run 的一部分"
这条规则的唯一可见后果。

**② 订阅者抛异常会让整次 run 失败。**
它发生在事件分发的中途，循环已经无法假装一切正常。Python 侧的处理与上游一致：捕获、
补一条失败助手消息（``message_start`` → ``message_end`` → ``turn_end`` → ``agent_end``），
再把异常交给 ``prompt()`` 的调用方。事件隔离是扩展机制的职责（S18），不是内核的。

**③ ``abort()`` 之后必须仍然有终态消息。**
只取消任务不发消息，UI 会永远停在"执行中"，转录里也会留下一条没有终态的助手消息。

## 与上游的差异

构造参数平铺成关键字参数，没有 ``AgentOptions`` / ``AgentInitialState`` 两层壳；初始
系统消息由调用方作为 ``messages`` 的第一条传入，而不是从 ``systemPrompt`` 现场合成
（合成要用 S11 的工具声明重放）。其余差异与理由见 ``PARITY.md`` 的 P-27 至 P-31。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace

from pi_agent.loop import run_agent_loop, run_agent_loop_continue
from pi_agent.queues import PendingMessageQueue, QueueMode
from pi_agent.tools import AgentTool, ToolExecutionMode
from pi_agent.types import (
    DEFAULT_MAX_REPEATED_TOOL_CALLS,
    DEFAULT_MAX_REQUESTS_PER_RUN,
    DEFAULT_MAX_TURNS,
    AfterToolCall,
    AgentContext,
    AgentEndEvent,
    AgentEvent,
    AgentLoopConfig,
    AgentMessage,
    AgentStartEvent,
    AgentState,
    BeforeToolCall,
    ConvertToLlm,
    FinishTurn,
    GetApiKey,
    LoopGuardTriggeredEvent,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    StreamFn,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TransformContext,
    TurnEndEvent,
    TurnStartEvent,
    validate_loop_limits,
)
from pi_ai.cancel import CancelToken
from pi_ai.types import (
    AssistantMessage,
    ImageContent,
    Message,
    Model,
    ModelThinkingLevel,
    SimpleStreamOptions,
    SystemMessage,
    TextContent,
    ToolResultMessage,
    UserMessage,
)
from pi_ai.utils.clock import Clock, SystemClock

#: 事件监听器。按注册顺序逐个 ``await``；抛异常会让当前 run 进入失败处理。
type Listener = Callable[[AgentEvent, CancelToken], Awaitable[None] | None]


def default_convert_to_llm(messages: list[AgentMessage]) -> list[Message]:
    """默认投影：只放行四种 LLM 角色，丢掉自定义消息。

    它够用是因为**自定义消息本来就不该进模型**：通知、UI 状态、工具执行记录都只给界面看。
    要让某类自定义消息进模型，就在构造 ``Agent`` 时传自己的 ``convert_to_llm``。
    """
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


@dataclass(slots=True)
class _ActiveRun:
    """一次进行中的 run。``done`` 在 ``agent_end`` 的订阅者全部完成之后才被设置。"""

    token: CancelToken
    done: asyncio.Future[None]


class Agent:
    """有状态封装：转录、订阅、队列、取消、空闲判定。

    :param stream_fn: 模型边界。``Models.stream_simple`` 直接满足这个形状。
    :param model: 当前模型。之后可以改 ``agent.state.model``。
    :param messages: 初始转录。第一条通常是 ``SystemMessage``（提示词与工具声明）。
    :param tools: 初始可执行工具集。
    :param convert_to_llm: 转录 → LLM 消息。默认只放行四种 LLM 角色。
    :param transform_context: 每次请求前的转录变换（裁剪、注入）。
    :param get_api_key: 每次请求前解析凭证。
    :param stream_options: 请求参数（温度、最大输出）。``thinking_level`` 会覆盖
        ``reasoning`` 字段；``signal`` 由循环填入。
    :param clock: 时间来源。消息时间戳与工具耗时都查它。
    :param steering_mode: steering 队列一次注入几条，默认 ``one-at-a-time``。
    :param follow_up_mode: follow-up 队列一次注入几条，默认 ``one-at-a-time``。
    :param max_turns: 单次 run 的回合上限。``None`` 表示不设上界。
    :param max_requests_per_run: 单次 run 的模型请求预算。``None`` 表示不设上界。
    :param max_repeated_tool_calls: 连续相同工具调用的允许次数，达到即拦截。
    """

    def __init__(
        self,
        *,
        stream_fn: StreamFn,
        model: Model,
        messages: Sequence[AgentMessage] = (),
        tools: Sequence[AgentTool] = (),
        thinking_level: ModelThinkingLevel = "off",
        convert_to_llm: ConvertToLlm = default_convert_to_llm,
        transform_context: TransformContext | None = None,
        get_api_key: GetApiKey | None = None,
        stream_options: SimpleStreamOptions | None = None,
        clock: Clock | None = None,
        tool_execution: ToolExecutionMode = "parallel",
        before_tool_call: BeforeToolCall | None = None,
        after_tool_call: AfterToolCall | None = None,
        finish_turn: FinishTurn | None = None,
        steering_mode: QueueMode = "one-at-a-time",
        follow_up_mode: QueueMode = "one-at-a-time",
        max_turns: int | None = DEFAULT_MAX_TURNS,
        max_requests_per_run: int | None = DEFAULT_MAX_REQUESTS_PER_RUN,
        max_repeated_tool_calls: int = DEFAULT_MAX_REPEATED_TOOL_CALLS,
    ) -> None:
        self._stream_fn = stream_fn
        self._state = AgentState(
            model=model,
            thinking_level=thinking_level,
            tools=tools,
            messages=messages,
        )
        # reset() 要恢复的基线。深拷贝是因为消息里的 content 是可变列表：调用方之后
        # 改自己那份初始消息，不应该改到 Agent 的未来历史。
        self._baseline: list[AgentMessage] = copy.deepcopy(list(messages))

        self._convert_to_llm = convert_to_llm
        self._transform_context = transform_context
        self._get_api_key = get_api_key
        self._stream_options = stream_options or SimpleStreamOptions()
        self._clock: Clock = clock or SystemClock()
        self._tool_execution: ToolExecutionMode = tool_execution
        self._before_tool_call = before_tool_call
        self._after_tool_call = after_tool_call
        self._finish_turn = finish_turn
        # 护栏参数只影响"跑多久"，不影响"怎么跑"，所以它们不像钩子那样需要 setter：
        # 一次 run 的上界在构造时就定下来，运行中改它等于让同一次 run 前后适用两个规则。
        validate_loop_limits(
            max_turns=max_turns,
            max_requests_per_run=max_requests_per_run,
            max_repeated_tool_calls=max_repeated_tool_calls,
        )
        self._max_turns = max_turns
        self._max_requests_per_run = max_requests_per_run
        self._max_repeated_tool_calls = max_repeated_tool_calls

        self._listeners: list[Listener] = []
        self._steering = PendingMessageQueue(mode=steering_mode)
        self._follow_up = PendingMessageQueue(mode=follow_up_mode)
        self._run: _ActiveRun | None = None

    # ---------------------------------------------------------------- 状态面

    @property
    def state(self) -> AgentState:
        """当前状态。给 ``messages`` / ``tools`` 赋值会复制顶层列表。"""
        return self._state

    @property
    def stream_options(self) -> SimpleStreamOptions:
        """本次会话的请求参数（只读）。

        上层据此了解"调用方要求了多少输出"：``max_tokens`` 为 ``None`` 表示不设上限，
        由 Provider 用模型目录的值填请求体。
        """
        return self._stream_options

    @property
    def signal(self) -> CancelToken | None:
        """当前 run 的取消令牌；空闲时为 ``None``。"""
        return self._run.token if self._run is not None else None

    @property
    def steering_mode(self) -> QueueMode:
        """steering 队列的注入方式。"""
        return self._steering.mode

    @steering_mode.setter
    def steering_mode(self, mode: QueueMode) -> None:
        self._steering.mode = mode

    @property
    def follow_up_mode(self) -> QueueMode:
        """follow-up 队列的注入方式。"""
        return self._follow_up.mode

    @follow_up_mode.setter
    def follow_up_mode(self, mode: QueueMode) -> None:
        self._follow_up.mode = mode

    @property
    def stream_fn(self) -> StreamFn:
        """模型边界。压缩摘要、分支摘要这类"会话自己发的请求"走同一个入口，
        而不是另开一条绕过模型目录与凭证解析的路径（上游 ``agent.streamFunction``）。"""
        return self._stream_fn

    @property
    def transform_context(self) -> TransformContext | None:
        """当前的请求前转录变换。会话层读取它以**包装**而不是替换：
        调用方自己传的变换必须继续生效。"""
        return self._transform_context

    @transform_context.setter
    def transform_context(self, value: TransformContext | None) -> None:
        self._transform_context = value

    @property
    def before_tool_call(self) -> BeforeToolCall | None:
        """当前的执行前钩子。

        会话层（S18 的扩展机制）在构造之后才装钩子：它需要先拿到扩展运行时，
        而 Agent 的构造参数里没有那个对象。给一对属性比要求调用方把钩子拼好再传
        更直接——钩子读的是运行时的当前状态，晚装一步不会漏掉任何一次调用。
        """
        return self._before_tool_call

    @before_tool_call.setter
    def before_tool_call(self, value: BeforeToolCall | None) -> None:
        self._before_tool_call = value

    @property
    def after_tool_call(self) -> AfterToolCall | None:
        """当前的执行后钩子。理由同 :attr:`before_tool_call`。"""
        return self._after_tool_call

    @after_tool_call.setter
    def after_tool_call(self, value: AfterToolCall | None) -> None:
        self._after_tool_call = value

    # ------------------------------------------------------------------ 订阅

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        """注册事件监听器，返回取消订阅的函数。

        监听器按注册顺序被 ``await``，并且算作本次 run 的一部分：``agent_end`` 的监听器
        没跑完，Agent 就还没空闲。
        """
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    # ------------------------------------------------------------------ 队列

    def steer(self, message: AgentMessage) -> None:
        """排队一条消息，在当前助手回合与工具执行完之后、下一次请求之前注入。

        运行中调用才有意义；空闲时入队不会自己触发一次 run。
        """
        self._steering.enqueue(message)

    def follow_up(self, message: AgentMessage) -> None:
        """排队一条消息，只有在 Agent 本来要停下来时才注入。"""
        self._follow_up.enqueue(message)

    def clear_steering_queue(self) -> None:
        """丢掉全部待注入的 steering 消息。"""
        self._steering.clear()

    def clear_follow_up_queue(self) -> None:
        """丢掉全部待注入的 follow-up 消息。"""
        self._follow_up.clear()

    def clear_all_queues(self) -> None:
        """丢掉两条队列。"""
        self.clear_steering_queue()
        self.clear_follow_up_queue()

    def has_queued_messages(self) -> bool:
        """任一队列还有消息。"""
        return self._steering.has_items() or self._follow_up.has_items()

    def peek_queued_messages(self) -> list[AgentMessage]:
        """预览下一次会注入的消息，不取走。steering 优先于 follow-up。"""
        steering = self._steering.peek()
        return steering if steering else self._follow_up.peek()

    # ------------------------------------------------------------------ 运行

    async def prompt(
        self,
        input: str | AgentMessage | list[AgentMessage],
        images: Sequence[ImageContent] | None = None,
    ) -> None:
        """发起一次 run。

        接受三种输入：一段文本（``images`` 会拼在文本后面）、一条消息、一组消息。返回时
        本次 run 已完全收尾，包含 ``agent_end`` 的监听器。

        :raises RuntimeError: 已有 run 在进行。要插入内容请用 :meth:`steer` /
            :meth:`follow_up`。
        """
        if self._run is not None:
            raise RuntimeError(
                "Agent is already processing a prompt. "
                "Use steer() or follow_up() to queue messages, or wait for completion."
            )
        await self._run_prompt_messages(self._normalize(input, images))

    async def continue_(self) -> None:
        """从现有转录继续一次 run，不追加新消息。

        转录尾部是用户消息或工具结果时直接从它继续。尾部是助手消息时无法直接发送，
        于是退回到队列：先取一批 steering，再取一批 follow-up；两者都空就报错。

        :raises RuntimeError: 转录为空、只有系统消息，或尾部是助手消息且队列为空。
        """
        if self._run is not None:
            raise RuntimeError(
                "Agent is already processing. Wait for completion before continuing."
            )

        messages = self._state.messages
        if not messages or all(message.role == "system" for message in messages):
            raise RuntimeError("No messages to continue from")

        if messages[-1].role == "assistant":
            queued_steering = self._steering.drain()
            if queued_steering:
                # 已经取走这一批，循环启动时不要再轮询一次：否则 one-at-a-time 会在
                # 同一个回合里注入两条。
                await self._run_prompt_messages(queued_steering, skip_initial_steering_poll=True)
                return
            queued_follow_ups = self._follow_up.drain()
            if queued_follow_ups:
                await self._run_prompt_messages(queued_follow_ups)
                return
            raise RuntimeError("Cannot continue from message role: assistant")

        await self._run_continuation()

    def abort(self) -> None:
        """取消当前 run。空闲时什么都不做。"""
        if self._run is not None:
            self._run.token.cancel("Aborted by user")

    async def wait_for_idle(self) -> None:
        """等到当前 run 与它的 ``agent_end`` 监听器全部完成。空闲时立即返回。"""
        if self._run is not None:
            await asyncio.shield(self._run.done)

    def reset(self) -> None:
        """清空转录、队列与运行时状态，恢复到构造时的基线。

        "基线"是构造时传入的 ``messages``：系统消息（提示词与工具声明）留着，对话内容
        丢掉。工具与模型不动——它们是配置，不是历史。

        :raises RuntimeError: run 正在进行。
        """
        if self._run is not None:
            raise RuntimeError("Agent is already processing. Wait for completion before resetting.")

        self._state.messages = copy.deepcopy(self._baseline)
        self._state.is_streaming = False
        self._state.streaming_message = None
        self._state.pending_tool_calls = frozenset()
        self._state.error_message = None
        self.clear_all_queues()

    # -------------------------------------------------------------- run 内部

    def _normalize(
        self,
        input: str | AgentMessage | list[AgentMessage],
        images: Sequence[ImageContent] | None,
    ) -> list[AgentMessage]:
        if isinstance(input, str):
            content: list[TextContent | ImageContent] = [TextContent(text=input)]
            if images:
                content.extend(images)
            return [UserMessage(timestamp=self._clock.now_ms(), content=content)]
        if isinstance(input, list):
            return list(input)
        return [input]

    async def _run_prompt_messages(
        self,
        messages: list[AgentMessage],
        *,
        skip_initial_steering_poll: bool = False,
    ) -> None:
        async def executor(signal: CancelToken) -> None:
            await run_agent_loop(
                messages,
                self._context_snapshot(),
                self._loop_config(skip_initial_steering_poll),
                self._process_events,
                stream_fn=self._stream_fn,
                signal=signal,
            )

        await self._run_with_lifecycle(executor)

    async def _run_continuation(self) -> None:
        async def executor(signal: CancelToken) -> None:
            await run_agent_loop_continue(
                self._context_snapshot(),
                self._loop_config(skip_initial_steering_poll=False),
                self._process_events,
                stream_fn=self._stream_fn,
                signal=signal,
            )

        await self._run_with_lifecycle(executor)

    def _context_snapshot(self) -> AgentContext:
        """交给循环的快照。两个列表都复制：循环往自己的副本里追加。"""
        return AgentContext(
            messages=list(self._state.messages),
            tools=list(self._state.tools),
        )

    def _loop_config(self, skip_initial_steering_poll: bool) -> AgentLoopConfig:
        skip = skip_initial_steering_poll

        async def get_steering_messages() -> list[AgentMessage]:
            nonlocal skip
            if skip:
                skip = False
                return []
            return self._steering.drain()

        return AgentLoopConfig(
            model=self._state.model,
            convert_to_llm=self._convert_to_llm,
            transform_context=self._transform_context,
            get_api_key=self._get_api_key,
            stream_options=replace(
                self._stream_options,
                reasoning=(
                    None if self._state.thinking_level == "off" else self._state.thinking_level
                ),
            ),
            clock=self._clock,
            tool_execution=self._tool_execution,
            before_tool_call=self._before_tool_call,
            after_tool_call=self._after_tool_call,
            finish_turn=self._finish_turn,
            get_steering_messages=get_steering_messages,
            get_follow_up_messages=self._follow_up.drain,
            max_turns=self._max_turns,
            max_requests_per_run=self._max_requests_per_run,
            max_repeated_tool_calls=self._max_repeated_tool_calls,
        )

    async def _run_with_lifecycle(self, executor: Callable[[CancelToken], Awaitable[None]]) -> None:
        """一次 run 的边界：立取消令牌、维护运行时状态、把异常变成失败消息。"""
        if self._run is not None:
            raise RuntimeError("Agent is already processing.")

        token = CancelToken()
        done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._run = _ActiveRun(token=token, done=done)

        self._state.is_streaming = True
        self._state.streaming_message = None
        self._state.error_message = None

        try:
            await executor(token)
        except asyncio.CancelledError:
            # 任务被外部取消：补一条 aborted 消息再让取消继续向上传播。
            await self._handle_run_failure("Run was cancelled", aborted=True)
            raise
        except Exception as error:
            await self._handle_run_failure(_describe(error), aborted=token.cancelled)
        finally:
            self._finish_run()

    async def _handle_run_failure(self, text: str, *, aborted: bool) -> None:
        """补一条失败助手消息与完整收尾事件。

        形状与低层循环的失败路径一致（``message_start`` → ``message_end`` →
        ``turn_end`` → ``agent_end``），差别只在它是"循环自己抛了异常"时唯一的出口。
        """
        model = self._state.model
        failure = AssistantMessage(
            timestamp=self._clock.now_ms(),
            content=[TextContent(text="")],
            api=model.api,
            provider=model.provider,
            model=model.id,
            stop_reason="aborted" if aborted else "error",
            error_message=text,
        )
        await self._process_events(MessageStartEvent(message=_snapshot(failure)))
        await self._process_events(MessageEndEvent(message=_snapshot(failure)))
        await self._process_events(TurnEndEvent(message=_snapshot(failure)))
        await self._process_events(AgentEndEvent(messages=[_snapshot(failure)]))

    def _finish_run(self) -> None:
        """复位运行时状态并放开等待者。``finally`` 里调用，异常路径也不会漏。"""
        self._state.is_streaming = False
        self._state.streaming_message = None
        self._state.pending_tool_calls = frozenset()

        run = self._run
        self._run = None
        if run is not None and not run.done.done():
            run.done.set_result(None)

    async def _process_events(self, event: AgentEvent) -> None:
        """按事件归约状态，然后按注册顺序 await 监听器。

        归约在前、通知在后：监听器看到事件时，``state`` 已经是"这条事件生效之后"的样子。
        顺序反过来的话，``message_end`` 的监听器读到的是还没有这条消息的转录。
        """
        match event:
            case MessageStartEvent():
                self._state.streaming_message = event.message
            case MessageUpdateEvent():
                self._state.streaming_message = event.message
            case MessageEndEvent():
                self._state.streaming_message = None
                self._state.messages.append(event.message)
            case ToolExecutionStartEvent():
                self._state.pending_tool_calls = self._state.pending_tool_calls | {
                    event.tool_call_id
                }
            case ToolExecutionEndEvent():
                self._state.pending_tool_calls = self._state.pending_tool_calls - {
                    event.tool_call_id
                }
            case TurnEndEvent():
                if event.message.error_message:
                    self._state.error_message = event.message.error_message
            case AgentEndEvent():
                self._state.streaming_message = None
            case AgentStartEvent() | TurnStartEvent() | ToolExecutionUpdateEvent():
                # 不改状态：这三类事件只是通知。
                pass
            case LoopGuardTriggeredEvent():
                # 护栏不改状态：它是"接下来这一步不做了"的诊断，转录里的失败消息
                # 才是这次 run 的结局。
                pass

        run = self._run
        if run is None:
            raise RuntimeError("Agent listener invoked outside active run")
        for listener in list(self._listeners):
            result = listener(event, run.token)
            if inspect.isawaitable(result):
                await result


def _snapshot[T](value: T) -> T:
    """事件里的消息快照。与循环同一条规则（PARITY P-20）。"""
    return copy.deepcopy(value)


def _describe(error: BaseException) -> str:
    """异常 → 消息文本。空消息的异常只留类名。"""
    return str(error) or type(error).__name__


__all__ = ["Agent", "Listener", "default_convert_to_llm"]
