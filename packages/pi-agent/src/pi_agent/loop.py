"""回合状态机：一次 prompt 如何变成一串事件、消息与工具结果。

对应上游 `pi/packages/agent/src/agent-loop.ts`（959 行）的顺序执行主干。这个模块只做
五件事，每件都能单独说清"删掉会怎样"：

1. **开局**：``agent_start`` → ``turn_start`` → 把 prompt 依次发 ``message_start`` /
   ``message_end`` 并追加进转录。prompt 必须先落进转录再请求模型，否则模型看不到它。
2. **请求**：``transform_context`` → ``convert_to_llm`` → 解析凭证 → 调 ``stream_fn``。
   三道投影各有分工：前者在 ``AgentMessage`` 层裁剪/注入，后者决定哪些消息能进模型，
   凭证钩子负责"每次请求前重新解析"（长任务里的短期 Token 会过期）。
3. **转发流**：Provider 的每个事件 → 一条 Agent 事件；助手消息在转录里的位置**按索引**
   精确替换，从 partial 到终态只占一个槽位。
4. **执行工具**：助手消息里的每个 ``toolCall`` 依次走"修补参数 → 校验 → 执行 → 发结果
   消息"。任何失败都变成 ``is_error=True`` 的工具结果，不打断循环。
5. **收尾**：``turn_end`` → 下一个 ``turn_start`` 或 ``agent_end``。终态是 ``error`` /
   ``aborted`` 时同样要走完，因为"失败"本身是转录里的一条消息（PLAN §1.3 不变量 2）。

## 三条容易写错的地方

**① 不能先 ``await response.result()`` 再发事件。**
那会把整个流攒完才通知订阅者，流式 UI 什么增量都看不到。必须先 ``async for`` 消费事件，
在消费过程中发 ``message_update``；终态事件携带的最终消息才是写进转录的那一条。

**② ``stop_reason=error`` / ``aborted`` 不是异常。**
它是一条已完成的助手消息。循环照常发 ``turn_end`` 和 ``agent_end``，让上层能在转录里
看到"这一次失败了、原因是什么"。反过来，真正抛异常的只有编程错误（如
``convert_to_llm`` 违约抛错、Provider 违约不终止流），它们在
:func:`agent_loop` 的流边界被转成一条失败消息——Python 没有"未处理的 Promise 拒绝"
告警，让流永久挂起只会变成 CI 里的静默死锁（PARITY P-19）。

**③ 工具结果必须是消息，不能只发事件。**
工具结果进转录，下一回合的请求才带得上它。只发 ``tool_execution_end`` 的实现看起来
"事件都齐了"，但模型看不到自己刚才调用的返回值，会反复调用同一个工具。

## S06 的范围

工具批次固定**顺序执行**（上游默认 ``parallel``，S07 改成默认并发，PARITY P-22）。还没有
``before_tool_call`` / ``after_tool_call`` 钩子、没有并发、没有 steering/follow-up 队列、
没有 ``finish_turn`` / ``prepare_request``。一圈可以是多个回合（工具结果会引出下一回合），
但没有"回合之间插入用户消息"的通道。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
from collections.abc import Awaitable, Coroutine, Sequence
from dataclasses import replace
from typing import Any, Literal, cast

from pi_agent.tools import (
    AgentTool,
    AgentToolCallOutcome,
    AgentToolResult,
    ToolUpdateSink,
)
from pi_agent.types import (
    AgentContext,
    AgentEndEvent,
    AgentEvent,
    AgentEventSink,
    AgentLoopConfig,
    AgentMessage,
    AgentStartEvent,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    StreamFn,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TurnEndEvent,
    TurnStartEvent,
)
from pi_ai.cancel import CancelToken
from pi_ai.event_stream import EventStream
from pi_ai.types import (
    AssistantMessage,
    DoneEvent,
    ErrorEvent,
    StartEvent,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    ToolCall,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    ToolResultMessage,
    TranscriptContext,
)
from pi_ai.utils.clock import Clock
from pi_ai.validation import validate_tool_arguments

#: 一次 run 的事件流；结果值是本次 run 产生的消息列表。
type AgentEventStream = EventStream[AgentEvent, list[AgentMessage]]

#: 后台转发任务必须有人持有引用，否则可能在消费者的 ``async for`` 里被 GC 掉；
#: 任务结束即移除。放在模块级是因为这里只有函数、没有可挂载的实例。
_background: set[asyncio.Task[None]] = set()


# ---------------------------------------------------------------------- 公开入口


def agent_loop(
    prompts: Sequence[AgentMessage],
    context: AgentContext,
    config: AgentLoopConfig,
    *,
    stream_fn: StreamFn,
    signal: CancelToken | None = None,
) -> AgentEventStream:
    """用一组新 prompt 启动一次 run，返回事件流。

    流在后台任务里推进，调用方立刻拿到流：``async for`` 收事件，``await stream.result()``
    拿本次 run 产生的消息。终态事件是 ``agent_end``。

    :param prompts: 追加到上下文末尾的消息，按顺序发 ``message_start`` / ``message_end``。
    :param context: 进入本次 run 的转录快照与可执行工具。内部复制转录的顶层列表，
        不改写调用方的列表；``tools`` 按原样使用（工具对象本身是共享的）。
    :raises RuntimeError: 不在事件循环内调用（后台任务需要运行中的 loop）。
    """
    _require_running_loop("agent_loop")
    stream = _create_agent_stream()
    coroutine = run_agent_loop(
        prompts, context, config, stream.push, stream_fn=stream_fn, signal=signal
    )
    _drive_in_background(stream, coroutine, config)
    return stream


def agent_loop_continue(
    context: AgentContext,
    config: AgentLoopConfig,
    *,
    stream_fn: StreamFn,
    signal: CancelToken | None = None,
) -> AgentEventStream:
    """从现有转录继续一次 run，不追加新消息（重试、恢复的场景会用到）。

    转录最后一条必须能变成 ``user`` 或 ``toolResult`` 消息，否则 Provider 会拒掉请求。
    这里只检查最明显的一种违约（尾部是助手消息）：真实校验依赖 ``convert_to_llm``，
    而它每回合只调用一次，没有便宜的地方提前验证。

    :raises ValueError: 转录为空，或最后一条消息的角色是 ``assistant``。
    :raises RuntimeError: 不在事件循环内调用。
    """
    _require_continuable(context)
    _require_running_loop("agent_loop_continue")
    stream = _create_agent_stream()
    coroutine = run_agent_loop_continue(
        context, config, stream.push, stream_fn=stream_fn, signal=signal
    )
    _drive_in_background(stream, coroutine, config)
    return stream


async def run_agent_loop(
    prompts: Sequence[AgentMessage],
    context: AgentContext,
    config: AgentLoopConfig,
    emit: AgentEventSink,
    *,
    stream_fn: StreamFn,
    signal: CancelToken | None = None,
) -> list[AgentMessage]:
    """推进一次 run 并把每个事件交给 ``emit``，返回本次 run 产生的消息。

    这是低层实现，不给调用方留"半途接管"的余地：失败一律以异常形式抛出，由上层决定
    怎么变成消息（:func:`agent_loop` 转成失败消息；S08 的 ``Agent`` 用同样的规则收尾）。
    """
    prompt_list = list(prompts)
    new_messages: list[AgentMessage] = list(prompt_list)
    current = AgentContext(messages=[*context.messages, *prompt_list], tools=list(context.tools))

    await _emit(emit, AgentStartEvent())
    await _emit(emit, TurnStartEvent())
    for message in prompt_list:
        await _emit(emit, MessageStartEvent(message=_snapshot(message)))
        await _emit(emit, MessageEndEvent(message=_snapshot(message)))

    await _run_loop(current, new_messages, config, signal, emit, stream_fn)
    return new_messages


async def run_agent_loop_continue(
    context: AgentContext,
    config: AgentLoopConfig,
    emit: AgentEventSink,
    *,
    stream_fn: StreamFn,
    signal: CancelToken | None = None,
) -> list[AgentMessage]:
    """从现有转录继续一次 run。返回的消息**只有**本次 run 新增的部分。"""
    _require_continuable(context)
    new_messages: list[AgentMessage] = []
    current = AgentContext(messages=list(context.messages), tools=list(context.tools))

    await _emit(emit, AgentStartEvent())
    await _emit(emit, TurnStartEvent())
    await _run_loop(current, new_messages, config, signal, emit, stream_fn)
    return new_messages


# ------------------------------------------------------------------------ 回合


async def _run_loop(
    context: AgentContext,
    new_messages: list[AgentMessage],
    config: AgentLoopConfig,
    signal: CancelToken | None,
    emit: AgentEventSink,
    stream_fn: StreamFn,
) -> None:
    """回合循环：请求模型、执行它要求的工具、决定要不要再来一回合。

    出口只有两个：助手消息终态是 ``error``/``aborted``（硬退出，不执行工具、不再请求），
    或者这一回合没有工具调用（正常停下）。

    第一个回合的 ``turn_start`` 由 :func:`run_agent_loop` 发出，这里只为后续回合补——
    与上游 ``runLoop`` 只在 ``lastCompletedTurn`` 存在时才发 ``turn_start`` 是同一条规则。
    """
    first_turn = True
    while True:
        if not first_turn:
            await _emit(emit, TurnStartEvent())
        first_turn = False

        message = await _stream_assistant_response(context, config, signal, emit, stream_fn)
        new_messages.append(message)

        if message.stop_reason == "error" or message.stop_reason == "aborted":
            await _emit(emit, TurnEndEvent(message=_snapshot(message)))
            await _emit(emit, AgentEndEvent(messages=list(new_messages)))
            return

        tool_calls = [block for block in message.content if isinstance(block, ToolCall)]
        tool_results: list[ToolResultMessage] = []
        if tool_calls:
            # ``length`` 意味着输出被 token 上限截断，这批调用可能带着被截断的参数：
            # 全部判失败，让模型重新发起，而不是拿半截参数去动文件系统。
            tool_results = (
                await _fail_truncated_tool_calls(tool_calls, config, emit)
                if message.stop_reason == "length"
                else await _execute_tool_calls(context, tool_calls, config, signal, emit)
            )
            context.messages.extend(tool_results)
            new_messages.extend(tool_results)

        await _emit(
            emit,
            TurnEndEvent(
                message=_snapshot(message),
                tool_results=[_snapshot(result) for result in tool_results],
            ),
        )

        if not tool_calls:
            await _emit(emit, AgentEndEvent(messages=list(new_messages)))
            return


async def _stream_assistant_response(
    context: AgentContext,
    config: AgentLoopConfig,
    signal: CancelToken | None,
    emit: AgentEventSink,
    stream_fn: StreamFn,
) -> AssistantMessage:
    """请求一次模型，把流式事件转成 Agent 事件，返回终态助手消息。"""
    messages = context.messages
    if config.transform_context is not None:
        messages = await _resolve(config.transform_context(list(messages), signal))
    llm_messages = await _resolve(config.convert_to_llm(list(messages)))
    llm_context = TranscriptContext(messages=list(llm_messages))

    api_key: str | None = None
    if config.get_api_key is not None:
        api_key = await _resolve(config.get_api_key(config.model.provider))
    options = replace(
        config.stream_options,
        # 钩子解析不到就保留调用方显式给的值，仍为空则交给 Models 的解析链。
        api_key=api_key or config.stream_options.api_key,
        signal=signal,
    )
    response = stream_fn(config.model, llm_context, options)

    final: AssistantMessage | None = None
    # partial 在转录里的位置。用索引而不是"最后一条"：一旦将来在流进行中有别的消息
    # 插进转录，按"最后一条"替换就会改错对象。
    partial_index: int | None = None

    async for event in response:
        match event:
            case StartEvent():
                context.messages.append(event.partial)
                partial_index = len(context.messages) - 1
                await _emit(emit, MessageStartEvent(message=_snapshot(event.partial)))
            case (
                TextStartEvent()
                | TextDeltaEvent()
                | TextEndEvent()
                | ThinkingStartEvent()
                | ThinkingDeltaEvent()
                | ThinkingEndEvent()
                | ToolCallStartEvent()
                | ToolCallDeltaEvent()
                | ToolCallEndEvent()
            ):
                # Provider 违约：没有 start 就发增量。忽略增量，让最终消息兜底，
                # 而不是把半个消息塞进转录。
                if partial_index is None:
                    continue
                context.messages[partial_index] = event.partial
                await _emit(
                    emit,
                    MessageUpdateEvent(
                        message=_snapshot(event.partial), assistant_message_event=event
                    ),
                )
            case DoneEvent():
                final = _with_thinking_level(event.message, config)
                break
            case ErrorEvent():
                final = _with_thinking_level(event.error, config)
                break

    if final is None:
        # 流关闭却没有终态事件：Provider 违约。能拿到结果就用结果（有些实现只调
        # `end(message)`），拿不到就让 `result()` 大声失败，由上层编码成失败消息。
        final = _with_thinking_level(await response.result(), config)

    if partial_index is not None:
        context.messages[partial_index] = final
    else:
        context.messages.append(final)
        await _emit(emit, MessageStartEvent(message=_snapshot(final)))
    await _emit(emit, MessageEndEvent(message=_snapshot(final)))
    return final


# ------------------------------------------------------------------------ 工具


async def run_tool_call(
    tool_call: ToolCall,
    *,
    tools: Sequence[AgentTool],
    clock: Clock,
    signal: CancelToken | None = None,
    on_update: ToolUpdateSink | None = None,
) -> AgentToolCallOutcome:
    """跑一次工具调用：修补参数 → 校验 → 执行，返回最终产出。

    不抛异常、不发事件、不写转录。三条失败路径各有各的处理，但出口相同（``is_error``）：

    - **未知工具**：模型调用了一个没注册的名字。不执行，直接给错误结果。
    - **参数非法**：``prepare_arguments`` 先修补（旧字段名 → 新字段名），再按 schema 校验。
      修补或校验抛出的异常被翻译成错误结果，工具本身**不会**被调用。
    - **工具抛异常**：捕获，翻译成错误结果。循环继续——工具崩溃不该让整次 run 崩掉。

    单独抽成公开函数，是因为"跑一次工具调用"是 S07 的并发、S18/S19 的扩展工具共用的
    同一段逻辑；把它们各自的实现散在循环里，钩子迟早会漏一条路径。
    """
    tool = next((candidate for candidate in tools if candidate.name == tool_call.name), None)
    if tool is None:
        return AgentToolCallOutcome(
            tool_call=tool_call,
            result=_error_result(f"Tool {tool_call.name} not found"),
            is_error=True,
        )

    try:
        prepared = tool_call
        if tool.prepare_arguments is not None:
            prepared = replace(tool_call, arguments=tool.prepare_arguments(tool_call.arguments))
        arguments = validate_tool_arguments(tool.parameters, prepared)
    except Exception as error:  # 参数修补与校验的失败都是"这条调用不成立"
        return AgentToolCallOutcome(
            tool_call=tool_call,
            result=_error_result(_describe(error)),
            is_error=True,
        )

    started = clock.monotonic_ms()
    try:
        result = await tool.execute(
            tool_call.id, arguments, signal, on_update if on_update is not None else _ignore_update
        )
    except Exception as error:
        return AgentToolCallOutcome(
            tool_call=tool_call,
            result=_error_result(_describe(error)),
            is_error=True,
            duration_ms=clock.monotonic_ms() - started,
        )
    return AgentToolCallOutcome(
        tool_call=tool_call,
        result=result,
        is_error=result.is_error,
        duration_ms=clock.monotonic_ms() - started,
    )


async def _execute_tool_calls(
    context: AgentContext,
    tool_calls: Sequence[ToolCall],
    config: AgentLoopConfig,
    signal: CancelToken | None,
    emit: AgentEventSink,
) -> list[ToolResultMessage]:
    """顺序执行一批工具调用，返回与调用顺序一致的工具结果消息。

    顺序执行的意思是"准备、执行、收尾、发结果"整套走完再开始下一个调用，不是"并发
    启动后按顺序收尾"。因此第 n 个调用开始时，前 n-1 个结果消息已经在转录里了。
    """
    messages: list[ToolResultMessage] = []
    for tool_call in tool_calls:
        await _emit_tool_call_start(tool_call, emit)
        outcome = await run_tool_call(
            tool_call,
            tools=context.tools,
            clock=config.clock,
            signal=signal,
            on_update=_update_sink(tool_call, emit),
        )
        messages.append(await _finish_tool_call(outcome, config, emit))
    return messages


async def _fail_truncated_tool_calls(
    tool_calls: Sequence[ToolCall],
    config: AgentLoopConfig,
    emit: AgentEventSink,
) -> list[ToolResultMessage]:
    """``stop_reason="length"``：整批调用判失败，一个都不执行。

    流式工具参数用"尽力修复"的解析器收尾，截断后的参数可能**恰好**是合法 JSON，
    甚至能过 schema 校验——然后拿着残缺的路径或命令去改文件。判断"这批参数是否完整"
    并不比判断"输出是否被截断"更可靠，所以上游的选择是整批拒绝，Python 侧照做。
    """
    messages: list[ToolResultMessage] = []
    for tool_call in tool_calls:
        await _emit_tool_call_start(tool_call, emit)
        outcome = AgentToolCallOutcome(
            tool_call=tool_call,
            result=_error_result(
                f'Tool call "{tool_call.name}" was not executed: the response hit the '
                "output token limit, so its arguments may be truncated. "
                "Re-issue the tool call with complete arguments."
            ),
            is_error=True,
        )
        messages.append(await _finish_tool_call(outcome, config, emit))
    return messages


async def _emit_tool_call_start(tool_call: ToolCall, emit: AgentEventSink) -> None:
    await _emit(
        emit,
        ToolExecutionStartEvent(
            tool_call_id=tool_call.id,
            tool_name=tool_call.name,
            args=_snapshot(tool_call.arguments),
        ),
    )


async def _finish_tool_call(
    outcome: AgentToolCallOutcome,
    config: AgentLoopConfig,
    emit: AgentEventSink,
) -> ToolResultMessage:
    """发 ``tool_execution_end``，再造并发工具结果消息。返回的消息已可写进转录。

    事件先于消息：订阅者看到"执行结束"时，手里已经有完整结果；随后到达的
    ``message_start`` 只是说"它进转录了"。
    """
    await _emit(
        emit,
        ToolExecutionEndEvent(
            tool_call_id=outcome.tool_call.id,
            tool_name=outcome.tool_call.name,
            result=_snapshot(outcome.result),
            is_error=outcome.is_error,
            duration_ms=outcome.duration_ms,
        ),
    )
    message = _tool_result_message(outcome, config)
    await _emit(emit, MessageStartEvent(message=_snapshot(message)))
    await _emit(emit, MessageEndEvent(message=_snapshot(message)))
    return message


def _tool_result_message(
    outcome: AgentToolCallOutcome,
    config: AgentLoopConfig,
) -> ToolResultMessage:
    """工具产出 → 转录里的 ``toolResult`` 消息。

    ``tool_call_id`` 是唯一关联依据：模型看到的是"我调了 call_1，回来一条带 call_1 的
    结果"。这条消息缺了 id，或者 id 对不上，Provider 会拒掉整个请求。
    """
    return ToolResultMessage(
        tool_call_id=outcome.tool_call.id,
        tool_name=outcome.tool_call.name,
        content=list(outcome.result.content),
        details=outcome.result.details,
        usage=outcome.result.usage,
        is_error=outcome.is_error,
        duration_ms=outcome.duration_ms,
        timestamp=config.clock.now_ms(),
    )


def _update_sink(tool_call: ToolCall, emit: AgentEventSink) -> ToolUpdateSink:
    """把工具上报的进度包成 ``tool_execution_update`` 事件。"""

    async def sink(partial: AgentToolResult) -> None:
        await _emit(
            emit,
            ToolExecutionUpdateEvent(
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                args=_snapshot(tool_call.arguments),
                partial_result=_snapshot(partial),
            ),
        )

    return sink


async def _ignore_update(_result: AgentToolResult) -> None:
    """没有订阅者时的进度回调：什么都不做，但仍然是 async（见 ``ToolUpdateSink``）。"""


def _error_result(message: str) -> AgentToolResult:
    """错误结果的统一形状：一段文本 + 空 ``details``（与上游一致）。"""
    return AgentToolResult(content=[TextContent(text=message)], details={})


# ------------------------------------------------------------------------ 失败


async def _emit_run_failure(
    stop_reason: Literal["error", "aborted"],
    text: str,
    config: AgentLoopConfig,
    emit: AgentEventSink,
) -> list[AgentMessage]:
    """把 run 级的异常收成一条失败助手消息，并补齐收尾事件。

    上游把这段逻辑放在 ``Agent.handleRunFailure``；Python 侧放在流边界，原因见模块
    docstring 与 PARITY P-19。补的是完整事件序列，不只是 ``agent_end``——只发
    ``agent_end`` 的订阅者会以为整条流正常结束了。
    """
    failure = AssistantMessage(
        timestamp=config.clock.now_ms(),
        content=[TextContent(text="")],
        api=config.model.api,
        provider=config.model.provider,
        model=config.model.id,
        stop_reason=stop_reason,
        error_message=text,
    )
    await _emit(emit, MessageStartEvent(message=_snapshot(failure)))
    await _emit(emit, MessageEndEvent(message=_snapshot(failure)))
    await _emit(emit, TurnEndEvent(message=_snapshot(failure)))
    await _emit(emit, AgentEndEvent(messages=[failure]))
    return [failure]


async def _drive(
    stream: AgentEventStream,
    run: Coroutine[Any, Any, list[AgentMessage]],
    config: AgentLoopConfig,
) -> None:
    """后台任务：跑完 run，把结果（或失败）交给流。

    ``asyncio.CancelledError`` 单独处理：任务被取消时流必须收尾，否则消费者永远等不到
    ``agent_end``；收尾之后让取消继续向上传播，不吞掉它。
    """
    try:
        messages = await run
    except asyncio.CancelledError:
        stream.end(await _emit_run_failure("aborted", "Run was cancelled", config, stream.push))
        raise
    except Exception as error:
        stream.end(await _emit_run_failure("error", _describe(error), config, stream.push))
    else:
        stream.end(messages)


# ------------------------------------------------------------------------ 内部


def _create_agent_stream() -> AgentEventStream:
    """``agent_end`` 既是完成信号，也是结果载体。"""
    return EventStream[AgentEvent, list[AgentMessage]](
        is_complete=_is_agent_end,
        extract_result=_extract_run_messages,
    )


def _is_agent_end(event: AgentEvent) -> bool:
    return isinstance(event, AgentEndEvent)


def _extract_run_messages(event: AgentEvent) -> list[AgentMessage]:
    """只有 ``agent_end`` 携带结果；其余事件不构成"这次 run 产出了什么"。"""
    return list(event.messages) if isinstance(event, AgentEndEvent) else []


def _drive_in_background(
    stream: AgentEventStream,
    coroutine: Coroutine[Any, Any, list[AgentMessage]],
    config: AgentLoopConfig,
) -> None:
    loop = asyncio.get_running_loop()
    task = loop.create_task(_drive(stream, coroutine, config))
    _background.add(task)
    task.add_done_callback(_background.discard)


def _require_running_loop(name: str) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError as error:
        raise RuntimeError(
            f"{name}() 必须在事件循环内调用（asyncio.run 或 pytest-asyncio）"
        ) from error


def _require_continuable(context: AgentContext) -> None:
    if not context.messages:
        raise ValueError("Cannot continue: no messages in context")
    if context.messages[-1].role == "assistant":
        raise ValueError("Cannot continue from message role: assistant")


async def _emit(sink: AgentEventSink, event: AgentEvent) -> None:
    """调用事件接收器。同步接收器（如 ``EventStream.push``）不额外调度。"""
    result = sink(event)
    if inspect.isawaitable(result):
        await result


async def _resolve[T](value: T | Awaitable[T]) -> T:
    """``同步值或 awaitable`` 二选一：钩子允许两种写法，省掉"必须包一层 async"。"""
    if inspect.isawaitable(value):
        return cast("T", await value)
    return value


def _snapshot[T](value: T) -> T:
    """事件的快照。订阅者改事件里的消息或结果，不能改到转录。"""
    return copy.deepcopy(value)


def _with_thinking_level(message: AssistantMessage, config: AgentLoopConfig) -> AssistantMessage:
    """记录**请求的**思考级别（Provider 实际用没用是另一回事，与上游一致）。"""
    message.thinking_level = config.stream_options.reasoning or "off"
    return message


def _describe(error: BaseException) -> str:
    """异常 → 消息文本。空消息的异常只留类名，否则失败消息读起来像"什么都没有"。"""
    return str(error) or type(error).__name__


__all__ = [
    "AgentEventStream",
    "agent_loop",
    "agent_loop_continue",
    "run_agent_loop",
    "run_agent_loop_continue",
    "run_tool_call",
]
