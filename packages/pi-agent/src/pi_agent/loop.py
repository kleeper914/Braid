"""回合状态机：一次 prompt 如何变成一串事件、消息与工具结果。

对应上游 `pi/packages/agent/src/agent-loop.ts`（959 行）的执行主干。这个模块只做五件事，
每件都能单独说清"删掉会怎样"：

1. **开局**：``agent_start`` → ``turn_start`` → 把 prompt 依次发 ``message_start`` /
   ``message_end`` 并追加进转录。prompt 必须先落进转录再请求模型，否则模型看不到它。
   同一处还要处理工具装载（S11）：可执行集合与转录里已声明的集合不一致时，差异变成
   一条系统消息插在 prompt 前面（:func:`declare_tool_changes`）。
2. **请求**：``transform_context`` → ``convert_to_llm`` → 解析凭证 → 调 ``stream_fn``。
   三道投影各有分工：前者在 ``AgentMessage`` 层裁剪/注入，后者决定哪些消息能进模型，
   凭证钩子负责"每次请求前重新解析"（长任务里的短期 Token 会过期）。
3. **转发流**：Provider 的每个事件 → 一条 Agent 事件；助手消息在转录里的位置**按索引**
   精确替换，从 partial 到终态只占一个槽位。
4. **执行工具**：助手消息里的每个 ``toolCall`` 走"修补参数 → 校验 → ``before_tool_call``
   → 执行 → ``after_tool_call`` → 发结果消息"。任何失败都变成 ``is_error=True`` 的工具
   结果，不打断循环。批内预检串行、执行并发。
5. **收尾**：``turn_end`` → 下一个 ``turn_start`` 或 ``agent_end``。终态是 ``error`` /
   ``aborted`` 时同样要走完，因为"失败"本身是转录里的一条消息（PLAN §1.3 不变量 2）。
6. **注入队列**（S08）：每个回合结束、下一次请求之前取一次 steering；只在"本来要停"
   时取 follow-up。两条队列的时机不同，写法上也必须分成两层循环（见 :func:`_run_loop`）。

## 四条容易写错的地方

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

**④ 并发只发生在执行阶段，事件与消息各自有确定的顺序。**
预检串行（钩子可能弹框），执行并发（等待 I/O），``tool_execution_end`` 按完成顺序，
工具结果消息按源顺序。想当然地把两套顺序合成一套，要么 UI 实时性丢失（等最慢的那个），
要么模型看到结果与调用错位（下一回合可能直接 400）。

## 本切片的范围

S08 引入回合边界的调度：``finish_turn`` 决策（``end`` / ``continue``）、steering 与
follow-up 两条队列的注入点、以及有状态的 :class:`pi_agent.agent.Agent` 封装。S11 在同一
层补上工具装载声明，于是"模型能调用什么"也由转录承载。仍然没有持久化、重试、压缩
（S09/S14/S15），也没有"在一轮 run 中间换模型或换上下文"的两个钩子
（``prepare_request`` / ``prepare_next_turn``，S12/S15 需要时再加）。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
from collections.abc import Awaitable, Coroutine, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal, cast

from pi_agent.tools import (
    AgentTool,
    AgentToolCallOutcome,
    AgentToolResult,
    ToolUpdateSink,
    tool_declarations,
)
from pi_agent.types import (
    AfterToolCall,
    AfterToolCallContext,
    AfterToolCallResult,
    AgentContext,
    AgentEndEvent,
    AgentEvent,
    AgentEventSink,
    AgentLoopConfig,
    AgentMessage,
    AgentStartEvent,
    AgentTurnContext,
    BeforeToolCall,
    BeforeToolCallContext,
    LoopGuardTriggeredEvent,
    MessageEndEvent,
    MessagePoller,
    MessageStartEvent,
    MessageUpdateEvent,
    StreamFn,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TurnAction,
    TurnEndEvent,
    TurnStartEvent,
)
from pi_ai.cancel import CancelToken
from pi_ai.event_stream import EventStream
from pi_ai.transcript import (
    ToolStateChanges,
    get_current_tools,
    get_tool_state_changes,
    to_tool_declaration,
)
from pi_ai.types import (
    AssistantMessage,
    DoneEvent,
    ErrorEvent,
    JsonValue,
    StartEvent,
    SystemMessage,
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
    initial = declare_tool_changes(context, prompts, now_ms=config.clock.now_ms())
    new_messages: list[AgentMessage] = list(initial)
    current = AgentContext(messages=[*context.messages, *initial], tools=list(context.tools))

    await _emit(emit, AgentStartEvent())
    await _emit(emit, TurnStartEvent())
    for message in initial:
        await _emit(emit, MessageStartEvent(message=_snapshot(message)))
        await _emit(emit, MessageEndEvent(message=_snapshot(message)))

    guards = _LoopGuards.from_config(config)
    await _run_loop(current, new_messages, config, signal, emit, stream_fn, guards)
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
    guards = _LoopGuards.from_config(config)
    await _run_loop(current, new_messages, config, signal, emit, stream_fn, guards)
    return new_messages


# ---------------------------------------------------------------------- 工具装载


def declare_tool_changes(
    context: AgentContext,
    pending_messages: Sequence[AgentMessage],
    *,
    now_ms: int,
) -> list[AgentMessage]:
    """把工具装载的差异变成一条系统消息，插在待发消息里。

    ``context.tools`` 是**能执行**的集合，转录里的系统消息才是**已声明**给模型的集合
    （PLAN §1.6-6）。两者不一致时，模型要么调用一个不存在的工具，要么不知道某个工具
    已经可用。差异必须显式告知，而且必须作为消息写进转录——否则下一回合、恢复、分支
    之后都不再成立。

    三档行为：

    - **已有待发系统消息**：它的工具字段被视为"调用方的意图"，计算基线时先清空，
      再把算出来的差异写回去。合并而不是追加，避免同一回合出现两条工具补丁。
    - **没有待发系统消息，但有差异**：新建一条空内容系统消息，插在第一条非系统消息
      之前。系统消息的 ``content`` 可以为空——它的作用就是携带工具补丁。
    - **没有差异**：原样返回，不产生任何消息。

    :param context: 提供 ``messages``（转录事实）与 ``tools``（可执行集合）。
    :param pending_messages: 即将追加的消息，可能为空。
    :param now_ms: 新建系统消息的时间戳。显式传入以保证测试可复现。
    """
    pending = list(pending_messages)
    # 用倒序索引而不是 ``list.index``：消息是值相等的 dataclass，两条内容相同的系统消息
    # 会让 ``index`` 找到前面那条，补丁就写到了已经发过的地方。
    existing: SystemMessage | None = None
    system_index = -1
    for index in range(len(pending) - 1, -1, -1):
        candidate = pending[index]
        if isinstance(candidate, SystemMessage):
            existing = candidate
            system_index = index
            break

    # 基线 = 待发消息把"工具字段"清空后的样子。这些字段是调用方想说的话，
    # 不是转录里已经发生过的事实；拿它们当基线会让差异反复重算错。
    baseline: list[AgentMessage] = list(pending)
    if existing is not None:
        baseline[system_index] = _with_tool_changes(existing, ToolStateChanges())

    changes = get_tool_state_changes(
        get_current_tools(_system_messages([*context.messages, *baseline])),
        [to_tool_declaration(declaration) for declaration in tool_declarations(context.tools)],
    )

    if existing is not None:
        if changes.is_empty and not existing.tools_added and not existing.tools_removed:
            return pending
        baseline[system_index] = _with_tool_changes(existing, changes)
        return baseline
    if changes.is_empty:
        return pending
    update = _with_tool_changes(SystemMessage(timestamp=now_ms, content=""), changes)
    insert_at = next(
        (index for index, message in enumerate(pending) if not isinstance(message, SystemMessage)),
        len(pending),
    )
    return [*pending[:insert_at], update, *pending[insert_at:]]


def _system_messages(messages: Sequence[AgentMessage]) -> list[SystemMessage]:
    """只留系统消息。工具声明只存在于系统消息里，其余角色查了也没有。"""
    return [message for message in messages if isinstance(message, SystemMessage)]


def _with_tool_changes(message: SystemMessage, changes: ToolStateChanges) -> SystemMessage:
    """复制一条系统消息，把工具字段换成 ``changes``。空列表表示"删掉该字段"。"""
    return replace(
        message,
        tools_added=changes.tools_added or None,
        tools_removed=changes.tools_removed or None,
    )


# ------------------------------------------------------------------------ 回合


@dataclass(slots=True)
class _LoopGuards:
    """一次 run 的护栏状态：回合数、请求数、连续相同调用。

    三份状态放在一个对象里，因为它们都由配置的三个上限驱动，且都要在"这一次 run"
    的边界上从零开始。分散成三个局部变量会让 ``_run_loop`` 的签名再长三个参数，
    也说不清"它们是同一件事的三个侧面"。

    计数器在**放行时**递增，不是在完成时：预算是"允许发起多少次"，用完成后的数字
    去比会在最后一次越过上限之后才发现，那一次的花费已经产生。

    ``summaries`` 只保留当前签名对应的那几次调用的结果摘要。换一个签名就清空——
    拦截消息要说的是"你刚才这三次做的是同一件事"，混进别次调用的摘要会让人读错。
    """

    max_turns: int | None
    max_requests: int | None
    max_repeats: int
    turns: int = 0
    requests: int = 0
    signature: str | None = None
    attempts: int = 0
    summaries: list[str] = field(default_factory=list[str])

    @classmethod
    def from_config(cls, config: AgentLoopConfig) -> _LoopGuards:
        return cls(
            max_turns=config.max_turns,
            max_requests=config.max_requests_per_run,
            max_repeats=config.max_repeated_tool_calls,
        )

    def admit_turn(self) -> LoopGuardTriggeredEvent | None:
        """放行一个回合，返回 ``None``；预算用尽时返回触发事件且不递增。"""
        if self.max_turns is not None and self.turns >= self.max_turns:
            return LoopGuardTriggeredEvent(
                guard="max_turns",
                message=(
                    f"Turn limit reached: this run used {self.turns} of {self.max_turns} "
                    "allowed turns. Report what is done and what is left; the remaining "
                    "work needs a new run."
                ),
                limit=self.max_turns,
                used=self.turns,
            )
        self.turns += 1
        return None

    def admit_request(self) -> LoopGuardTriggeredEvent | None:
        """放行一次模型请求，语义同 :meth:`admit_turn`。"""
        if self.max_requests is not None and self.requests >= self.max_requests:
            return LoopGuardTriggeredEvent(
                guard="request_budget",
                message=(
                    f"Request budget exhausted: this run used {self.requests} of "
                    f"{self.max_requests} allowed model requests. Report what is done and "
                    "what is left; the remaining work needs a new run."
                ),
                limit=self.max_requests,
                used=self.requests,
            )
        self.requests += 1
        return None

    def reset_repeats(self) -> None:
        """忘掉重复计数。用户插话之后，同一个调用重新调用是有理由的。"""
        self.signature = None
        self.attempts = 0
        self.summaries.clear()

    def reject_repeat(self, tool_call: ToolCall) -> LoopGuardTriggeredEvent | None:
        """记账一次预检；第 ``max_repeats`` 次相同调用返回拦截事件。

        "相同"指工具名与参数都相同。参数按排序后的 JSON 比较，键顺序不同不算变化——
        模型换个键序重发同一个调用，仍然是同一个调用。
        """
        signature = _call_signature(tool_call)
        if signature != self.signature:
            self.signature = signature
            self.attempts = 0
            self.summaries.clear()
        self.attempts += 1
        if self.attempts < self.max_repeats:
            return None
        return LoopGuardTriggeredEvent(
            guard="repeated_tool_call",
            message=(
                f'Tool call "{tool_call.name}" was blocked: the same call with identical '
                f"arguments has been requested {self.attempts} times in a row without "
                "progress. Change the arguments, use a different tool, or explain why "
                "repeating it would help."
            ),
            limit=self.max_repeats,
            used=self.attempts,
            tool_name=tool_call.name,
            repeats=self.attempts,
        )

    def blocked_result(self, event: LoopGuardTriggeredEvent) -> AgentToolResult:
        """拦截结果：事件里那句话，加上此前几次调用的摘要。"""
        text = event.message
        if self.summaries:
            text = f"{text}\n\nPrevious attempts:\n" + "\n".join(self.summaries)
        return AgentToolResult(content=[TextContent(text=text)], details={})

    def observe(
        self, tool_calls: Sequence[ToolCall], messages: Sequence[ToolResultMessage]
    ) -> None:
        """把这一批的结果记进摘要表。只记当前签名的那几条（见类文档）。"""
        for tool_call, message in zip(tool_calls, messages, strict=True):
            if _call_signature(tool_call) != self.signature:
                continue
            self.summaries.append(f"{len(self.summaries) + 1}. {_summarize_result(message)}")


def _call_signature(tool_call: ToolCall) -> str:
    """``工具名 + 规范化参数`` 的指纹。参数键序不影响结果。"""
    encoded = json.dumps(tool_call.arguments, sort_keys=True, ensure_ascii=False)
    return f"{tool_call.name}\n{encoded}"


def _summarize_result(message: ToolResultMessage) -> str:
    """一条工具结果的摘要：成功/失败 + 前 200 字符正文。"""
    text = " ".join(
        block.text.strip() for block in message.content if isinstance(block, TextContent)
    )
    text = " ".join(text.split())
    if len(text) > 200:
        text = text[:200] + "…"
    status = "error" if message.is_error else "ok"
    return f"{status}: {text or '(no text)'}"


async def _run_loop(
    context: AgentContext,
    new_messages: list[AgentMessage],
    config: AgentLoopConfig,
    signal: CancelToken | None,
    emit: AgentEventSink,
    stream_fn: StreamFn,
    guards: _LoopGuards,
) -> None:
    """回合循环：请求模型、执行它要求的工具、决定要不要再来一回合。

    出口有五个：

    - 助手消息终态是 ``error``/``aborted``：硬退出，不执行工具、不再请求。
    - ``finish_turn`` 返回 ``"end"``：这一回合做完就停，**不去轮询队列**。
    - 这一回合没有工具调用，且两条队列都空：正常停下。
    - 工具批次整批要求 ``terminate``：做完就停。
    - 护栏拒绝放行下一个回合（回合上限、请求预算）：发一条写明原因的错误消息再退出。

    前四个是"任务做完了"，第五个是"代价到头了"。两者的收尾形状一样（``turn_end`` →
    ``agent_end``），区别在最后那条助手消息的 ``stop_reason`` 与 ``error_message``：
    调用方据此判断这次 run 是正常完成还是被止损。

    两层循环的分工是这一节最容易被写错的地方：

    - **内层**跑完一个回合就检查 steering。它可能因为"还有工具结果要发回去"或
      "有新指令要注入"而继续，也可能退出。
    - **外层**只在内层真的停下来之后才检查 follow-up。把 follow-up 放进内层，
      它就会和 steering 一样在每次工具批次后注入——那等于把"等它干完"变成
      "打断它"。

    第一个回合的 ``turn_start`` 由 :func:`run_agent_loop` 发出，这里只为后续回合补。
    "后续回合"的判据是 ``last_turn is not None``：用状态而不是计数器，增量注入
    （steering / follow-up）与工具结果引出下一回合走的是同一条路径。
    """
    pending = await _poll(config.get_steering_messages)
    last_turn: AgentTurnContext | None = None
    explicit_continuation = False

    while True:
        has_more_tool_calls = True

        while has_more_tool_calls or pending:
            if last_turn is not None:
                await _emit(emit, TurnStartEvent())

            injected = declare_tool_changes(context, pending, now_ms=config.clock.now_ms())
            for message in injected:
                await _emit(emit, MessageStartEvent(message=_snapshot(message)))
                await _emit(emit, MessageEndEvent(message=_snapshot(message)))
                context.messages.append(message)
                new_messages.append(message)
            pending = []
            if injected:
                # 有新消息进上下文（用户插话，或工具集变化带来的声明补丁）：同一个调用
                # 再发一次有了新的理由，重复计数归零。
                guards.reset_repeats()

            refusal = guards.admit_turn() or guards.admit_request()
            if refusal is not None:
                await _fail_run_guard(refusal, config, emit, new_messages)
                return

            message = await _stream_assistant_response(context, config, signal, emit, stream_fn)
            new_messages.append(message)

            if message.stop_reason == "error" or message.stop_reason == "aborted":
                last_turn = _turn_context(message, [], context, new_messages)
                # 决策被忽略：失败与取消是硬出口，钩子只在这里做记录。
                await _decide_finish_turn(config, last_turn, signal)
                await _emit(emit, TurnEndEvent(message=_snapshot(message)))
                await _emit(emit, AgentEndEvent(messages=list(new_messages)))
                return

            tool_calls = [block for block in message.content if isinstance(block, ToolCall)]
            tool_results: list[ToolResultMessage] = []
            has_more_tool_calls = False
            if tool_calls:
                # ``length`` 意味着输出被 token 上限截断，这批调用可能带着被截断的参数：
                # 全部判失败，让模型重新发起，而不是拿半截参数去动文件系统。
                batch = (
                    await _fail_truncated_tool_calls(tool_calls, config, emit)
                    if message.stop_reason == "length"
                    else await _execute_tool_calls(
                        context, message, tool_calls, config, signal, emit, guards
                    )
                )
                tool_results = batch.messages
                has_more_tool_calls = not batch.terminate
                context.messages.extend(tool_results)
                new_messages.extend(tool_results)

            last_turn = _turn_context(message, tool_results, context, new_messages)
            decision = await _decide_finish_turn(config, last_turn, signal)
            await _emit(
                emit,
                TurnEndEvent(
                    message=_snapshot(message),
                    tool_results=[_snapshot(result) for result in tool_results],
                ),
            )

            if decision == "end":
                await _emit(emit, AgentEndEvent(messages=list(new_messages)))
                return

            explicit_continuation = decision == "continue"
            pending = await _poll(config.get_steering_messages)
            if has_more_tool_calls or pending:
                # 工具结果或新指令已经能引出下一回合，``continue`` 不必再单独兑现。
                explicit_continuation = False

        follow_ups = await _poll(config.get_follow_up_messages)
        if follow_ups:
            explicit_continuation = False
            pending = follow_ups
            continue

        if explicit_continuation:
            # 钩子要求再请求一次，但没有任何消息能引出它：用当前上下文跑一个"空回合"。
            explicit_continuation = False
            continue

        break

    await _emit(emit, AgentEndEvent(messages=list(new_messages)))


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


@dataclass(slots=True)
class _PreparedToolCall:
    """预检通过的一次调用：工具对象 + 已校验的参数。

    ``tool_call`` 是**模型给出的原始调用块**。修补过的参数只放在 ``args`` 里，不写回调用块：
    事件与结果消息应当能复原"模型到底写了什么"，否则排查"为什么这个调用动了那个文件"时，
    看到的是我们改写后的版本。
    """

    tool_call: ToolCall
    tool: AgentTool
    args: dict[str, JsonValue]


@dataclass(slots=True)
class _ExecutedToolCall:
    """``execute`` 的直接产出。收尾钩子还没跑，所以这不是最终结果。"""

    result: AgentToolResult
    is_error: bool
    duration_ms: int


@dataclass(slots=True)
class _ToolCallBatch:
    """一批工具调用的产出。

    ``messages`` 严格按助手消息里的调用顺序排列；``terminate`` 表示整批都要求早停。
    """

    messages: list[ToolResultMessage]
    terminate: bool


#: 被护栏拦下的一次调用：已定论的结果 + 要发的诊断事件。
type _Rejection = tuple[AgentToolCallOutcome, LoopGuardTriggeredEvent]


async def run_tool_call(
    tool_call: ToolCall,
    *,
    tools: Sequence[AgentTool],
    assistant_message: AssistantMessage,
    context: AgentContext,
    clock: Clock,
    signal: CancelToken | None = None,
    on_update: ToolUpdateSink | None = None,
    before_tool_call: BeforeToolCall | None = None,
    after_tool_call: AfterToolCall | None = None,
) -> AgentToolCallOutcome:
    """跑一次工具调用：修补参数 → 校验 → ``before_tool_call`` → 执行 → ``after_tool_call``。

    不抛异常、不发事件、不写转录。所有失败路径的出口相同（``is_error=True``）：

    - **未知工具**：模型调用了一个没注册的名字。不执行，直接给错误结果。
    - **参数非法**：``prepare_arguments`` 先修补（旧字段名 → 新字段名），再按 schema 校验。
      修补或校验抛出的异常被翻译成错误结果，工具本身**不会**被调用。
    - **被钩子拦截**：``before_tool_call`` 返回 ``block=True``，不执行，``reason`` 作为内容。
    - **工具抛异常**：捕获，翻译成错误结果。循环继续——工具崩溃不该让整次 run 崩掉。
    - **收尾钩子抛异常**：整条结果换成错误，**不保留**半覆盖的字段。

    为什么单独抽成公开函数：模型发起的调用、并发批次、以及工具内部再调用别的工具
    （S19 的 MCP 工具）走的是同一段逻辑。三处各写一份，权限钩子迟早会在某条路径上漏掉，
    而漏掉的那条正好是绕过检查的口子。

    :param assistant_message: 发起这次调用的助手消息。钩子用它判断语境。
    :param context: 此刻的上下文快照。钩子只读。
    """
    preparation = await _prepare_tool_call(
        tool_call,
        tools=tools,
        assistant_message=assistant_message,
        context=context,
        signal=signal,
        before=before_tool_call,
    )
    if isinstance(preparation, AgentToolCallOutcome):
        return preparation
    executed = await _execute_prepared_tool_call(preparation, clock, signal, on_update)
    return await _finalize_tool_call(
        preparation,
        executed,
        context=context,
        assistant_message=assistant_message,
        after=after_tool_call,
        signal=signal,
    )


async def _prepare_tool_call(
    tool_call: ToolCall,
    *,
    tools: Sequence[AgentTool],
    assistant_message: AssistantMessage,
    context: AgentContext,
    signal: CancelToken | None,
    before: BeforeToolCall | None,
) -> _PreparedToolCall | AgentToolCallOutcome:
    """预检一次调用。返回"可以执行"或"已有结论"，两者必居其一。

    预检必须串行：它可能跑权限钩子（弹框、查 ACL），并发跑会让"允许 A、拒绝 B"的决定
    在时间上互相穿插，用户看到两个框同时弹出来。执行阶段才允许并发。

    取消检查放在三个位置：入口（还没轮到这个调用）、钩子之后（钩子可能等了很久）、
    返回之前。任何一处发现已取消，都产出 ``Operation aborted`` 而不是放行——被取消的
    批次不应该再启动新的副作用。
    """
    if _cancelled(signal):
        return _aborted_outcome(tool_call)

    tool = _find_tool(tools, tool_call.name)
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
        if before is not None:
            decision = await _resolve(
                before(
                    BeforeToolCallContext(
                        assistant_message=assistant_message,
                        tool_call=tool_call,
                        args=arguments,
                        context=context,
                    ),
                    signal,
                )
            )
            if _cancelled(signal):
                return _aborted_outcome(tool_call)
            if decision is not None and decision.block:
                result = _error_result(decision.reason or "Tool execution was blocked")
                result.terminate = decision.terminate
                return AgentToolCallOutcome(tool_call=tool_call, result=result, is_error=True)
        if _cancelled(signal):
            return _aborted_outcome(tool_call)
        return _PreparedToolCall(tool_call=tool_call, tool=tool, args=arguments)
    except Exception as error:  # 参数修补、校验、钩子三处的失败都让这条调用不成立
        return AgentToolCallOutcome(
            tool_call=tool_call,
            result=_error_result(_describe(error)),
            is_error=True,
        )


async def _execute_prepared_tool_call(
    prepared: _PreparedToolCall,
    clock: Clock,
    signal: CancelToken | None,
    on_update: ToolUpdateSink | None,
) -> _ExecutedToolCall:
    """执行一次已预检的调用。耗时用单调时钟测量，失败也照样计时。"""
    started = clock.monotonic_ms()
    try:
        result = await prepared.tool.execute(
            prepared.tool_call.id,
            prepared.args,
            signal,
            on_update if on_update is not None else _ignore_update,
        )
    except Exception as error:
        return _ExecutedToolCall(
            result=_error_result(_describe(error)),
            is_error=True,
            duration_ms=clock.monotonic_ms() - started,
        )
    return _ExecutedToolCall(
        result=result,
        is_error=result.is_error,
        duration_ms=clock.monotonic_ms() - started,
    )


async def _finalize_tool_call(
    prepared: _PreparedToolCall,
    executed: _ExecutedToolCall,
    *,
    context: AgentContext,
    assistant_message: AssistantMessage,
    after: AfterToolCall | None,
    signal: CancelToken | None,
) -> AgentToolCallOutcome:
    """跑收尾钩子，把它的部分覆盖合进执行结果。

    合并是**字段级替换**：给了哪个字段就换哪个，``None`` 表示不动。不做深合并——深合并
    会把"我改了一行 details"变成"我把工具的 details 结构改了一半"，调用方再也说不清
    最终结果是谁写的。

    钩子抛异常时整条结果换成错误，不留半覆盖的字段：一半由工具写、一半由钩子写的结果，
    比直接报错更难排查。
    """
    result = executed.result
    is_error = executed.is_error
    if after is not None:
        try:
            override = await _resolve(
                after(
                    AfterToolCallContext(
                        assistant_message=assistant_message,
                        tool_call=prepared.tool_call,
                        args=prepared.args,
                        result=result,
                        is_error=is_error,
                        context=context,
                    ),
                    signal,
                )
            )
        except Exception as error:
            return AgentToolCallOutcome(
                tool_call=prepared.tool_call,
                result=_error_result(_describe(error)),
                is_error=True,
                duration_ms=executed.duration_ms,
            )
        if override is not None:
            result = _apply_after_override(result, override)
            if override.is_error is not None:
                is_error = override.is_error
    return AgentToolCallOutcome(
        tool_call=prepared.tool_call,
        result=result,
        is_error=is_error,
        duration_ms=executed.duration_ms,
    )


def _apply_after_override(
    result: AgentToolResult,
    override: AfterToolCallResult,
) -> AgentToolResult:
    """把收尾钩子的覆盖合进结果。``structured_content`` 的规则与上游一致。

    覆盖了 ``content`` 却没给 ``structured_content`` 时，丢弃原来的结构化结果：两者是
    同一份结果的两种形态，换了模型可见的那份却留着机器可读的旧那份，等于交给调用方
    两份互相矛盾的数据。想两份都保留，就在同一次覆盖里都给出。
    """
    structured = override.structured_content
    if structured is None and override.content is None:
        structured = result.structured_content
    return AgentToolResult(
        content=override.content if override.content is not None else result.content,
        details=override.details if override.details is not None else result.details,
        structured_content=structured,
        is_error=result.is_error,
        usage=override.usage if override.usage is not None else result.usage,
        terminate=override.terminate if override.terminate is not None else result.terminate,
    )


async def _execute_tool_calls(
    context: AgentContext,
    assistant_message: AssistantMessage,
    tool_calls: Sequence[ToolCall],
    config: AgentLoopConfig,
    signal: CancelToken | None,
    emit: AgentEventSink,
    guards: _LoopGuards,
) -> _ToolCallBatch:
    """按执行方式把一批调用分派给顺序或并发路径。

    只有"拉向串行"的方向存在：配置写了 ``sequential``，或者这批里任何一个工具声明了
    ``execution_mode="sequential"``，整批串行。反过来（单工具要求并发）不成立，
    因为"另一个工具要独占"这件事，单个工具无从知道。

    重复调用的判定在**分派之前**一次算完：预检本来就要串行走一遍，护栏搭在这条路上
    才不会因为并发执行而让"第几次"取决于完成顺序。被拦下的调用仍然会得到
    ``tool_execution_start`` / ``end`` 与一条 ``is_error`` 结果——模型必须看到"我被拦了、
    为什么"，否则它会以为调用还在排队。
    """
    rejections = _reject_repeated_calls(guards, tool_calls)
    if config.tool_execution == "sequential" or _requires_sequential(tool_calls, context.tools):
        batch = await _execute_tool_calls_sequential(
            context, assistant_message, tool_calls, config, signal, emit, rejections
        )
    else:
        batch = await _execute_tool_calls_parallel(
            context, assistant_message, tool_calls, config, signal, emit, rejections
        )
    guards.observe(tool_calls, batch.messages)
    return batch


def _reject_repeated_calls(
    guards: _LoopGuards,
    tool_calls: Sequence[ToolCall],
) -> list[_Rejection | None]:
    """逐条问护栏"这次还能不能跑"，返回与调用等长的结论表。

    这里只算结论，不发事件：事件必须排在那条调用的 ``tool_execution_start`` 之后，
    而 ``tool_execution_start`` 由两个执行器各自发（顺序路径与并发路径的时机不同）。
    """
    rejections: list[_Rejection | None] = []
    for tool_call in tool_calls:
        event = guards.reject_repeat(tool_call)
        if event is None:
            rejections.append(None)
            continue
        outcome = AgentToolCallOutcome(
            tool_call=tool_call,
            result=guards.blocked_result(event),
            is_error=True,
        )
        rejections.append((outcome, event))
    return rejections


async def _execute_tool_calls_sequential(
    context: AgentContext,
    assistant_message: AssistantMessage,
    tool_calls: Sequence[ToolCall],
    config: AgentLoopConfig,
    signal: CancelToken | None,
    emit: AgentEventSink,
    rejections: Sequence[_Rejection | None],
) -> _ToolCallBatch:
    """顺序执行：准备、执行、收尾、发结果整套走完，再开始下一个调用。

    第 n 个调用开始时，前 n-1 个结果消息已经在转录里。取消之后**剩余调用仍各得一条结果**
    （``Operation aborted``），不留下没有结果的工具调用（PARITY P-25）。
    """
    messages: list[ToolResultMessage] = []
    outcomes: list[AgentToolCallOutcome] = []
    for index, tool_call in enumerate(tool_calls):
        await _emit_tool_call_start(tool_call, emit)
        rejection = rejections[index] if index < len(rejections) else None
        if rejection is not None:
            outcome, event = rejection
            await _emit(emit, event)
            outcomes.append(outcome)
            messages.append(await _finish_tool_call(outcome, config, emit))
            continue
        outcome = await run_tool_call(
            tool_call,
            tools=context.tools,
            assistant_message=assistant_message,
            context=context,
            clock=config.clock,
            signal=signal,
            on_update=_update_sink(tool_call, emit),
            before_tool_call=config.before_tool_call,
            after_tool_call=config.after_tool_call,
        )
        outcomes.append(outcome)
        messages.append(await _finish_tool_call(outcome, config, emit))
    return _ToolCallBatch(messages=messages, terminate=_should_terminate(outcomes))


async def _execute_tool_calls_parallel(
    context: AgentContext,
    assistant_message: AssistantMessage,
    tool_calls: Sequence[ToolCall],
    config: AgentLoopConfig,
    signal: CancelToken | None,
    emit: AgentEventSink,
    rejections: Sequence[_Rejection | None],
) -> _ToolCallBatch:
    """预检串行、执行并发、结果消息按源顺序。

    三个阶段的顺序各有理由：

    1. **预检串行**：权限钩子可能弹框、查远程 ACL，并发跑会让用户的决定互相穿插；
       而且预检失败就不执行，没有加速的余地。
    2. **执行并发**：真实工具多数时间在等 I/O（读文件、跑命令、请求接口），并发是这一
       切片唯一换来的性能。
    3. **消息按源顺序**：转录是下一回合的请求内容，顺序必须与助手消息里的调用顺序一致，
       否则模型看到的是"结果排在调用之前"。``tool_execution_end`` 则按完成顺序发，
       因为它是给 UI 的实时通知："这条跑完了"。
    """
    lock = asyncio.Lock()
    serialized = _serialized_sink(emit, lock)
    prepared_calls: list[_PreparedToolCall | None] = [None] * len(tool_calls)
    outcomes: list[AgentToolCallOutcome | None] = [None] * len(tool_calls)

    for index, tool_call in enumerate(tool_calls):
        await _emit_tool_call_start(tool_call, emit)
        rejection = rejections[index] if index < len(rejections) else None
        if rejection is not None:
            # 护栏的结论同样是"已有结论"：不进入并发阶段，立刻发结束事件。
            outcome, event = rejection
            outcomes[index] = outcome
            await _emit(serialized, event)
            await _emit(serialized, _tool_end_event(outcome))
            continue
        preparation = await _prepare_tool_call(
            tool_call,
            tools=context.tools,
            assistant_message=assistant_message,
            context=context,
            signal=signal,
            before=config.before_tool_call,
        )
        if isinstance(preparation, AgentToolCallOutcome):
            # 已有结论（未知工具、参数非法、被拦截）：立刻发结束事件，不进入并发阶段。
            outcomes[index] = preparation
            await _emit(serialized, _tool_end_event(preparation))
        else:
            prepared_calls[index] = preparation

    async def run(index: int, prepared: _PreparedToolCall) -> None:
        if _cancelled(signal):
            # 预检通过但轮到自己时已被取消：不启动副作用，仍给一条结果。
            outcome = _aborted_outcome(prepared.tool_call)
        else:
            executed = await _execute_prepared_tool_call(
                prepared, config.clock, signal, _update_sink(prepared.tool_call, serialized)
            )
            outcome = await _finalize_tool_call(
                prepared,
                executed,
                context=context,
                assistant_message=assistant_message,
                after=config.after_tool_call,
                signal=signal,
            )
        outcomes[index] = outcome
        await _emit(serialized, _tool_end_event(outcome))

    async with asyncio.TaskGroup() as group:
        for index, prepared in enumerate(prepared_calls):
            if prepared is not None:
                group.create_task(run(index, prepared))

    finalized = [cast("AgentToolCallOutcome", outcome) for outcome in outcomes]
    messages: list[ToolResultMessage] = []
    for outcome in finalized:
        messages.append(await _emit_tool_result_message(outcome, config, emit))
    return _ToolCallBatch(messages=messages, terminate=_should_terminate(finalized))


def _requires_sequential(tool_calls: Sequence[ToolCall], tools: Sequence[AgentTool]) -> bool:
    """这批调用里是不是有工具要求独占执行。"""
    for tool_call in tool_calls:
        tool = _find_tool(tools, tool_call.name)
        if tool is not None and tool.execution_mode == "sequential":
            return True
    return False


def _should_terminate(outcomes: Sequence[AgentToolCallOutcome]) -> bool:
    """整批早停：数量非空，且**每一个**最终结果都要求终止。

    "所有结果都为真"这条规则让多个工具可以各自表态：一个说"我做完了"，另一个说
    "还得再查一次"，整批就继续。只有一个结果时，它等价于"这个工具要求停"。
    """
    return bool(outcomes) and all(outcome.result.terminate for outcome in outcomes)


async def _fail_truncated_tool_calls(
    tool_calls: Sequence[ToolCall],
    config: AgentLoopConfig,
    emit: AgentEventSink,
) -> _ToolCallBatch:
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
    return _ToolCallBatch(messages=messages, terminate=False)


async def _emit_tool_call_start(tool_call: ToolCall, emit: AgentEventSink) -> None:
    await _emit(
        emit,
        ToolExecutionStartEvent(
            tool_call_id=tool_call.id,
            tool_name=tool_call.name,
            args=_snapshot(tool_call.arguments),
        ),
    )


def _tool_end_event(outcome: AgentToolCallOutcome) -> ToolExecutionEndEvent:
    return ToolExecutionEndEvent(
        tool_call_id=outcome.tool_call.id,
        tool_name=outcome.tool_call.name,
        result=_snapshot(outcome.result),
        is_error=outcome.is_error,
        duration_ms=outcome.duration_ms,
    )


async def _finish_tool_call(
    outcome: AgentToolCallOutcome,
    config: AgentLoopConfig,
    emit: AgentEventSink,
) -> ToolResultMessage:
    """发 ``tool_execution_end``，再发出工具结果消息。返回的消息已可写进转录。

    事件先于消息：订阅者看到"执行结束"时，手里已经有完整结果；随后到达的
    ``message_start`` 只是说"它进转录了"。
    """
    await _emit(emit, _tool_end_event(outcome))
    return await _emit_tool_result_message(outcome, config, emit)


async def _emit_tool_result_message(
    outcome: AgentToolCallOutcome,
    config: AgentLoopConfig,
    emit: AgentEventSink,
) -> ToolResultMessage:
    """造一条工具结果消息并发它的 start/end 事件。**唯一的**发结果消息的入口。

    工具结果消息只有这里能造，是因为它的顺序是契约：并发批次必须等全部调用收尾之后，
    才按源顺序逐条发。如果让每条并发任务自己发消息，顺序就变成完成顺序，模型下一回合
    看到的结果会与它发出的调用错位。
    """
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


async def _fail_run_guard(
    event: LoopGuardTriggeredEvent,
    config: AgentLoopConfig,
    emit: AgentEventSink,
    new_messages: list[AgentMessage],
) -> None:
    """因为护栏而结束本次 run：先发诊断事件，再补一条失败助手消息。

    顺序与形状同 :func:`_emit_run_failure`：``message_start`` → ``message_end`` →
    ``turn_end`` → ``agent_end``。差别在这条消息是**转录里的记录**——用户恢复会话时
    能看到"这次是在第 N 回合被上限叫停的"，而不是一个没有解释的结束。
    """
    await _emit(emit, event)
    failure = AssistantMessage(
        timestamp=config.clock.now_ms(),
        content=[TextContent(text="")],
        api=config.model.api,
        provider=config.model.provider,
        model=config.model.id,
        stop_reason="error",
        error_message=event.message,
    )
    new_messages.append(failure)
    await _emit(emit, MessageStartEvent(message=_snapshot(failure)))
    await _emit(emit, MessageEndEvent(message=_snapshot(failure)))
    await _emit(emit, TurnEndEvent(message=_snapshot(failure)))
    await _emit(emit, AgentEndEvent(messages=list(new_messages)))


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


def _serialized_sink(sink: AgentEventSink, lock: asyncio.Lock) -> AgentEventSink:
    """给事件接收器加一把锁，供并发任务共用。

    并发任务的 ``await emit(...)`` 会交错：一个任务把事件交出去、在订阅者的 ``await``
    上让出控制权，另一个任务就开始交付自己的事件，两个订阅者回调因此在时间上重叠。
    订阅者通常是 UI 或持久化写入，它们需要看到"一条事件完整处理完"的边界。

    只包住**交付**这一段，不包住工具执行：锁在工具运行期间必须放开，否则并发等于串行。
    """

    async def serialized(event: AgentEvent) -> None:
        async with lock:
            await _emit(sink, event)

    return serialized


def _cancelled(signal: CancelToken | None) -> bool:
    return signal is not None and signal.cancelled


def _aborted_outcome(tool_call: ToolCall) -> AgentToolCallOutcome:
    """被取消的调用：一条错误结果，没有耗时（它根本没跑）。"""
    return AgentToolCallOutcome(
        tool_call=tool_call,
        result=_error_result("Operation aborted"),
        is_error=True,
    )


def _find_tool(tools: Sequence[AgentTool], name: str) -> AgentTool | None:
    return next((tool for tool in tools if tool.name == name), None)


async def _resolve[T](value: T | Awaitable[T]) -> T:
    """``同步值或 awaitable`` 二选一：钩子允许两种写法，省掉"必须包一层 async"。"""
    if inspect.isawaitable(value):
        return cast("T", await value)
    return value


async def _poll(poller: MessagePoller | None) -> list[AgentMessage]:
    """轮询一条队列。没配钩子与钩子返回空列表是同一件事：这一次没有消息。

    ``list(...)`` 是刻意的：钩子（``PendingMessageQueue.drain``）已经返回新列表，
    但循环不该假设这一点——返回内部列表的实现会在这里被复制一次，代价是每次轮询一次
    指针复制，收益是"队列被清空不影响已排入本回合的消息"。
    """
    if poller is None:
        return []
    return list(await _resolve(poller()))


def _turn_context(
    message: AssistantMessage,
    tool_results: list[ToolResultMessage],
    context: AgentContext,
    new_messages: list[AgentMessage],
) -> AgentTurnContext:
    """构造回合快照。三个列表都是循环正在用的对象，不复制（见 ``AgentTurnContext``）。"""
    return AgentTurnContext(
        message=message,
        tool_results=tool_results,
        context=context,
        new_messages=new_messages,
    )


async def _decide_finish_turn(
    config: AgentLoopConfig,
    turn: AgentTurnContext,
    signal: CancelToken | None,
) -> TurnAction | None:
    """问一次"这个回合之后还跑不跑"。钩子抛异常照常向上传播（属于编程错误）。"""
    if config.finish_turn is None:
        return None
    return await _resolve(config.finish_turn(turn, signal))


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
