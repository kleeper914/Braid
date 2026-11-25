"""契约测试：``Agent`` 的状态、订阅、队列与生命周期。

六组断言，对应这一层真正新增的六条规则：

1. **转录是唯一历史**：``state.messages`` 由 ``message_end`` 归约出来，给 ``messages``
   赋值会复制顶层列表。
2. **空闲晚于 ``agent_end``**：``is_streaming`` 与 ``wait_for_idle`` 都要等 ``agent_end``
   的订阅者跑完。少等一步，调用方就会在最后一个监听器还在读转录时开始写盘。
3. **队列的两种时机**：``steer`` 在回合边界、``follow_up`` 在将要停下时（时机本身在
   ``test_agent_loop_queues.py`` 里断言，这里验证接线没接错）。
4. **``continue_`` 的退路**：尾部是助手消息时，用队列里的一批消息顶上。
5. **取消是数据**：``abort()`` 之后转录里有 ``stop_reason="aborted"`` 的助手消息，且
   最终回到空闲。
6. **监听器异常让整次 run 失败**：异常交给 ``prompt()`` 的调用方，状态复位。

取消用的是一个自己写的最小 ``stream_fn``：Faux Provider 不检查取消标志（它没有网络，
也没有"读到一半"的概念），要验证协作式取消就必须有一个会在检查点停下的流。
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
from dataclasses import dataclass, field

import pytest

from braid_agent import (
    Agent,
    AgentEndEvent,
    AgentEvent,
    AgentMessage,
    AgentStartEvent,
    AgentTool,
    AgentToolResult,
    PendingMessageQueue,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    tool_declarations,
)
from braid_ai import (
    AssistantMessage,
    AssistantMessageEventStream,
    CancelToken,
    EnvAuthResolver,
    ErrorEvent,
    FakeClock,
    FauxProvider,
    JsonValue,
    Model,
    Models,
    SimpleStreamOptions,
    StartEvent,
    SystemMessage,
    TextContent,
    TextDeltaEvent,
    TextStartEvent,
    ToolCall,
    TranscriptContext,
    UserMessage,
    faux_message,
    faux_tool_call,
)

CHUNK = (4, 4)
T0 = 1_760_000_000_000

PATH_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}

#: 自定义流的生产任务要有引用，否则可能被 GC（与 Provider 里的规则相同）。
_background: set[asyncio.Task[None]] = set()


# ------------------------------------------------------------------------ 装配


def user(text: str) -> UserMessage:
    return UserMessage(timestamp=T0, content=text)


def text_of(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(block.text for block in content if isinstance(block, TextContent))


def roles(messages: list[object]) -> list[str]:
    return [message.role for message in messages]  # type: ignore[attr-defined]


def make_tool(
    on_execute: Callable[[], None],
    *,
    name: str = "read",
    wait_for: asyncio.Event | None = None,
) -> AgentTool:
    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: object,
        on_update: object,
    ) -> AgentToolResult:
        on_execute()
        if wait_for is not None:
            await asyncio.wait_for(wait_for.wait(), timeout=1)
        return AgentToolResult(content=[TextContent(text="ok")])

    return AgentTool(
        name=name,
        label=name.title(),
        description=name,
        parameters=PATH_SCHEMA,
        execute=execute,
    )


def tool_call_message(*names: str) -> AssistantMessage:
    calls = [
        faux_tool_call(name, {"path": f"{index}.txt"}, id=f"call_{index}")
        for index, name in enumerate(names, 1)
    ]
    return faux_message(calls, stop_reason="toolUse")


def abortable_stream(
    model: Model,
    context: TranscriptContext,
    options: SimpleStreamOptions | None,
) -> AssistantMessageEventStream:
    """一个会在取消检查点停下的流：先吐一段文本，然后等取消。

    它模拟的是真实 Provider 的行为：取消不是异常，而是一条 ``stop_reason="aborted"``
    的最终消息。
    """
    stream = AssistantMessageEventStream()
    pending = AssistantMessage(
        timestamp=T0,
        content=[],
        api=model.api,
        provider=model.provider,
        model=model.id,
        stop_reason="pending",
    )

    async def produce() -> None:
        stream.push(StartEvent(partial=copy.deepcopy(pending)))
        partial = copy.deepcopy(pending)
        partial.content = [TextContent(text="")]
        stream.push(TextStartEvent(content_index=0, partial=copy.deepcopy(partial)))
        partial.content = [TextContent(text="正在处理")]
        stream.push(
            TextDeltaEvent(content_index=0, delta="正在处理", partial=copy.deepcopy(partial))
        )

        signal = options.signal if options is not None else None
        while signal is None or not signal.cancelled:
            await asyncio.sleep(0.001)

        aborted = copy.deepcopy(partial)
        aborted.stop_reason = "aborted"
        aborted.error_message = "Aborted by user"
        stream.push(ErrorEvent(reason="aborted", error=aborted))
        stream.end(aborted)

    task = asyncio.get_running_loop().create_task(produce())
    _background.add(task)
    task.add_done_callback(_background.discard)
    return stream


@dataclass(slots=True)
class Harness:
    """一个接在 Faux Provider 上的 Agent，外加"每次请求模型看到什么"的记录。"""

    clock: FakeClock
    faux: FauxProvider
    models: Models
    agent: Agent
    requests: list[list[str]] = field(default_factory=list[list[str]])

    @classmethod
    def build(
        cls,
        *,
        tools: list[AgentTool] | None = None,
        system: str = "回答简短。",
        stream_options: SimpleStreamOptions | None = None,
    ) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        faux = FauxProvider(chunk_size=CHUNK, clock=clock)
        models = Models(auth=EnvAuthResolver({}))
        models.set_provider(faux)
        agent = Agent(
            stream_fn=models.stream,
            model=faux.get_model(),
            clock=clock,
            messages=[
                SystemMessage(
                    timestamp=T0,
                    content=system,
                    tools_added=tool_declarations(tools) if tools else None,
                )
            ],
            tools=tools or [],
            stream_options=stream_options,
        )
        return cls(clock=clock, faux=faux, models=models, agent=agent)

    def respond(self, *responses: AssistantMessage) -> None:
        def scripted(response: AssistantMessage) -> Callable[..., AssistantMessage]:
            def factory(
                context: TranscriptContext, options: object, state: object, model: object
            ) -> AssistantMessage:
                self.requests.append([text_of(message) for message in context.messages])
                return response

            return factory

        self.faux.set_responses([scripted(response) for response in responses])

    async def prompt(self, text: str) -> None:
        async with asyncio.timeout(5):
            await self.agent.prompt(text)


# ------------------------------------------------------- 1. 转录与赋值语义


async def test_prompt_records_the_transcript_in_state() -> None:
    harness = Harness.build()
    harness.respond(faux_message("你好"))

    await harness.prompt("在吗")

    assert roles(harness.agent.state.messages) == ["system", "user", "assistant"]
    assert text_of(harness.agent.state.messages[-1]) == "你好"
    assert harness.agent.state.streaming_message is None
    assert harness.agent.state.pending_tool_calls == frozenset()
    assert harness.agent.state.error_message is None


async def test_assigning_messages_copies_the_top_level_list() -> None:
    harness = Harness.build()
    replacement: list[AgentMessage] = [user("外来消息")]

    harness.agent.state.messages = replacement
    replacement.append(user("事后追加"))

    assert len(harness.agent.state.messages) == 1
    assert text_of(harness.agent.state.messages[0]) == "外来消息"
    assert harness.agent.state.messages is not replacement


# --------------------------------------------------- 2. 空闲点晚于 agent_end


async def test_is_streaming_covers_the_agent_end_listeners() -> None:
    harness = Harness.build()
    harness.respond(faux_message("好"))
    observed: list[str] = []
    started = asyncio.Event()

    def mark_start(event: AgentEvent, signal: CancelToken) -> None:
        if isinstance(event, AgentStartEvent):
            started.set()

    async def slow_end(event: AgentEvent, signal: CancelToken) -> None:
        if isinstance(event, AgentEndEvent):
            observed.append(f"agent_end:streaming={harness.agent.state.is_streaming}")
            await asyncio.sleep(0.01)
            observed.append("agent_end:done")

    harness.agent.subscribe(mark_start)
    harness.agent.subscribe(slow_end)

    task = asyncio.create_task(harness.prompt("在吗"))
    await asyncio.wait_for(started.wait(), 1)
    assert harness.agent.state.is_streaming is True

    await harness.agent.wait_for_idle()

    assert observed == ["agent_end:streaming=True", "agent_end:done"]
    assert harness.agent.state.is_streaming is False
    await task


async def test_wait_for_idle_returns_immediately_when_the_agent_is_idle() -> None:
    harness = Harness.build()
    async with asyncio.timeout(1):
        await harness.agent.wait_for_idle()
    assert harness.agent.state.is_streaming is False


async def test_concurrent_prompt_is_rejected() -> None:
    harness = Harness.build()
    harness.respond(faux_message("一"), faux_message("二"))
    started = asyncio.Event()

    def mark_start(event: AgentEvent, signal: CancelToken) -> None:
        if isinstance(event, AgentStartEvent):
            started.set()

    harness.agent.subscribe(mark_start)
    task = asyncio.create_task(harness.prompt("第一句"))
    await asyncio.wait_for(started.wait(), 1)

    with pytest.raises(RuntimeError, match="already processing"):
        await harness.agent.prompt("第二句")

    await task


# ------------------------------------------------------------ 3. 队列接线


async def test_steer_while_a_tool_runs_reaches_the_next_request() -> None:
    harness = Harness.build(tools=[make_tool(lambda: harness.agent.steer(user("改读 b.txt")))])
    harness.respond(tool_call_message("read"), faux_message("done"))

    await harness.prompt("读 a.txt")

    assert len(harness.requests) == 2
    assert harness.requests[1][-1] == "改读 b.txt"
    assert roles(harness.agent.state.messages) == [
        "system",
        "user",
        "assistant",
        "toolResult",
        "user",
        "assistant",
    ]


async def test_follow_up_runs_after_the_agent_would_stop() -> None:
    harness = Harness.build()
    harness.respond(faux_message("好"), faux_message("补上了"))
    harness.agent.follow_up(user("再说一句"))

    await harness.prompt("开始")

    assert len(harness.requests) == 2
    assert harness.requests[1][-1] == "再说一句"
    assert roles(harness.agent.state.messages) == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
    ]


async def test_peek_and_queue_modes() -> None:
    harness = Harness.build()
    harness.agent.steer(user("第一条"))
    harness.agent.steer(user("第二条"))

    assert harness.agent.has_queued_messages() is True
    assert [text_of(message) for message in harness.agent.peek_queued_messages()] == ["第一条"]

    harness.agent.steering_mode = "all"
    assert [text_of(message) for message in harness.agent.peek_queued_messages()] == [
        "第一条",
        "第二条",
    ]

    harness.agent.clear_all_queues()
    assert harness.agent.has_queued_messages() is False


async def test_steering_inside_the_stream_is_injected_at_the_turn_boundary() -> None:
    """在第一个回合的流式过程中插话：下一回合看到它。"""
    harness = Harness.build()
    harness.respond(faux_message("第一回合"), faux_message("第二回合"))
    sent = False

    def steer_on_delta(event: AgentEvent, signal: CancelToken) -> None:
        nonlocal sent
        if not sent and event.type == "message_update":
            sent = True
            harness.agent.steer(user("换个说法"))

    harness.agent.subscribe(steer_on_delta)
    await harness.prompt("开始")

    assert len(harness.requests) == 2
    assert harness.requests[1][-1] == "换个说法"
    assert roles(harness.agent.state.messages) == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
    ]


# ------------------------------------------------------- 4. continue_ 的退路


async def test_continue_with_an_assistant_tail_uses_queued_steering() -> None:
    harness = Harness.build()
    harness.respond(faux_message("第一句"))
    await harness.prompt("开始")

    harness.respond(faux_message("继续了"))
    harness.agent.steer(user("接着聊"))
    await harness.agent.continue_()

    assert len(harness.requests) == 2
    assert harness.requests[1][-1] == "接着聊"
    assert roles(harness.agent.state.messages) == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
    ]


async def test_continue_without_queued_messages_is_rejected() -> None:
    harness = Harness.build()
    harness.respond(faux_message("第一句"))
    await harness.prompt("开始")

    with pytest.raises(RuntimeError, match="Cannot continue"):
        await harness.agent.continue_()


async def test_continue_from_a_user_tail_does_not_add_a_message() -> None:
    harness = Harness.build()
    harness.respond(faux_message("回答了"))
    harness.agent.state.messages = [
        SystemMessage(timestamp=T0, content="回答简短。"),
        user("留下的话"),
    ]

    await harness.agent.continue_()

    assert harness.requests[0][-1] == "留下的话"
    assert roles(harness.agent.state.messages) == ["system", "user", "assistant"]


# ------------------------------------------------------------------ 5. 取消


async def test_abort_produces_an_aborted_message_and_the_agent_goes_idle() -> None:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=CHUNK, clock=clock)
    agent = Agent(stream_fn=abortable_stream, model=faux.get_model(), clock=clock)
    saw_delta = asyncio.Event()

    def watch(event: AgentEvent, signal: CancelToken) -> None:
        if event.type == "message_update":
            saw_delta.set()

    agent.subscribe(watch)
    task = asyncio.create_task(agent.prompt("写一篇长文"))
    await asyncio.wait_for(saw_delta.wait(), 1)
    agent.abort()
    async with asyncio.timeout(1):
        await task

    last = agent.state.messages[-1]
    assert isinstance(last, AssistantMessage)
    assert last.stop_reason == "aborted"
    assert last.error_message == "Aborted by user"
    assert agent.state.is_streaming is False
    assert agent.state.streaming_message is None
    assert agent.state.pending_tool_calls == frozenset()


async def test_external_task_cancellation_leaves_an_aborted_message() -> None:
    """任务被外部取消：异常继续向上传播，但 run 仍以一条 aborted 消息收尾。

    与 ``abort()`` 的区别在于取消来自 run 的调用方（例如用户关掉整个请求），
    ``CancelledError`` 不能被吞掉——调用方需要知道自己的 task 真的停了。
    """
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=CHUNK, clock=clock)
    agent = Agent(stream_fn=abortable_stream, model=faux.get_model(), clock=clock)
    saw_delta = asyncio.Event()

    def watch(event: AgentEvent, signal: CancelToken) -> None:
        if event.type == "message_update":
            saw_delta.set()

    agent.subscribe(watch)
    task = asyncio.create_task(agent.prompt("写一篇长文"))
    await asyncio.wait_for(saw_delta.wait(), 1)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    last = agent.state.messages[-1]
    assert isinstance(last, AssistantMessage)
    assert last.stop_reason == "aborted"
    assert last.error_message == "Run was cancelled"
    assert agent.state.is_streaming is False


# ------------------------------------------------------------------ 6. reset


async def test_reset_keeps_the_system_message_and_clears_the_queues() -> None:
    harness = Harness.build()
    harness.respond(faux_message("好"))
    await harness.prompt("在吗")
    harness.agent.steer(user("残留的指令"))
    harness.agent.follow_up(user("残留的追问"))

    harness.agent.reset()

    assert roles(harness.agent.state.messages) == ["system"]
    assert harness.agent.has_queued_messages() is False
    assert harness.agent.state.is_streaming is False


async def test_listener_error_is_turned_into_an_error_message() -> None:
    """监听器抛一次：这一圈变成失败消息，调用方拿到的是正常返回。"""
    harness = Harness.build()
    harness.respond(faux_message("不该看到这句"))
    failed = False

    def failing_once(event: AgentEvent, signal: CancelToken) -> None:
        nonlocal failed
        if not failed:
            failed = True
            raise ValueError("listener boom")

    harness.agent.subscribe(failing_once)

    await harness.prompt("在吗")

    last = harness.agent.state.messages[-1]
    assert isinstance(last, AssistantMessage)
    assert last.stop_reason == "error"
    assert last.error_message == "listener boom"
    # 正文不能为空：空正文的助手消息会被转换层整条丢弃，下一次请求就看不到这次失败。
    assert text_of(last) == "[error] listener boom"
    assert harness.agent.state.is_streaming is False


async def test_failed_run_still_reports_every_message_it_produced() -> None:
    """``agent_end.messages`` 在失败路径上也带本次 run 产出的全部消息。

    只发一条失败消息会让按契约做保存或统计的调用方丢掉这一圈里已经成功执行的东西
    （用户指令、模型发起的工具调用）。内置 ``SessionRecorder`` 挂在 ``message_end``
    上，不受影响；这是协议面的不一致。
    """
    harness = Harness.build(tools=[make_tool(lambda: None)])
    harness.respond(tool_call_message("read"))
    end_events: list[AgentEndEvent] = []

    def fail_at_tool_start(event: AgentEvent, signal: CancelToken) -> None:
        if isinstance(event, ToolExecutionStartEvent):
            raise ValueError("hook boom")

    def record(event: AgentEvent, signal: CancelToken) -> None:
        if isinstance(event, AgentEndEvent):
            end_events.append(event)

    # 先注册的监听器先跑：失败发生在工具开始执行的那一刻，此时用户消息与助手消息
    # 都已经进了转录。
    harness.agent.subscribe(record)
    harness.agent.subscribe(fail_at_tool_start)

    await harness.prompt("读一下")

    assert len(end_events) == 1
    messages = end_events[0].messages
    assert roles(messages) == ["user", "assistant", "assistant"]
    assert text_of(messages[0]) == "读一下"
    assert isinstance(messages[1], AssistantMessage)
    assert any(isinstance(block, ToolCall) for block in messages[1].content)
    failure = messages[-1]
    assert isinstance(failure, AssistantMessage)
    assert failure.stop_reason == "error"


async def test_aborted_run_keeps_its_produced_messages_and_labels_the_failure() -> None:
    """被外部取消时同一条规则：产出的消息照发，失败消息标 ``aborted``。"""
    harness = Harness.build()
    harness.respond(faux_message("不该看到这句"))
    end_events: list[AgentEndEvent] = []

    def record(event: AgentEvent, signal: CancelToken) -> None:
        if isinstance(event, AgentEndEvent):
            end_events.append(event)
        if isinstance(event, AgentStartEvent):
            raise asyncio.CancelledError()

    harness.agent.subscribe(record)

    with pytest.raises(asyncio.CancelledError):
        await harness.prompt("在吗")

    assert len(end_events) == 1
    messages = end_events[0].messages
    assert isinstance(messages[-1], AssistantMessage)
    assert messages[-1].stop_reason == "aborted"
    assert text_of(messages[-1]) == "[aborted] Run was cancelled"


async def test_failure_message_carries_readable_text() -> None:
    """失败消息必须有正文：空正文的助手消息会被转换层整条丢弃。

    转录里留着一条"下次请求看不到"的失败记录，与
    :mod:`braid_ai.types` 里"恢复后模型知道上次失败"的承诺相反。
    """
    harness = Harness.build()
    harness.respond(faux_message("不该看到这句"))
    failed = False

    def failing_once(event: AgentEvent, signal: CancelToken) -> None:
        nonlocal failed
        if not failed:
            failed = True
            raise ValueError("listener boom")

    harness.agent.subscribe(failing_once)

    await harness.prompt("在吗")

    last = harness.agent.state.messages[-1]
    assert isinstance(last, AssistantMessage)
    assert text_of(last) == "[error] listener boom"
    assert last.error_message == "listener boom"


async def test_listener_that_keeps_failing_resets_state_and_raises() -> None:
    """监听器每次都抛：连失败消息都送不出去，异常交给调用方，状态仍要复位。"""
    harness = Harness.build()
    harness.respond(faux_message("不该看到这句"))

    def failing(event: AgentEvent, signal: CancelToken) -> None:
        raise ValueError("listener boom")

    harness.agent.subscribe(failing)

    with pytest.raises(ValueError, match="listener boom"):
        await harness.prompt("在吗")

    assert harness.agent.state.is_streaming is False
    assert harness.agent.state.streaming_message is None
    # 失败消息也走事件通道，同一条监听器再次抛错，于是它没能进转录。
    assert roles(harness.agent.state.messages) == ["system"]


async def test_reset_during_a_run_is_rejected() -> None:
    harness = Harness.build()
    harness.respond(faux_message("好"))
    started = asyncio.Event()

    def mark_start(event: AgentEvent, signal: CancelToken) -> None:
        if isinstance(event, AgentStartEvent):
            started.set()

    harness.agent.subscribe(mark_start)
    task = asyncio.create_task(harness.prompt("在吗"))
    await asyncio.wait_for(started.wait(), 1)

    with pytest.raises(RuntimeError, match="already processing"):
        harness.agent.reset()

    await task


# ------------------------------------------------------ 7. 工具执行中的状态


async def test_pending_tool_calls_are_tracked_while_the_tool_runs() -> None:
    harness = Harness.build()
    seen: list[frozenset[str]] = []

    def watch(event: AgentEvent, signal: CancelToken) -> None:
        if isinstance(event, (ToolExecutionStartEvent, ToolExecutionEndEvent)):
            seen.append(harness.agent.state.pending_tool_calls)

    harness.agent.subscribe(watch)
    harness.agent.state.tools = [make_tool(lambda: None)]
    harness.respond(tool_call_message("read"), faux_message("done"))

    await harness.prompt("读 a.txt")

    assert seen == [frozenset({"call_1"}), frozenset()]


async def test_async_listener_delivery_is_atomic_during_parallel_tools() -> None:
    """009 §4.4 承诺的测试：异步订阅者处理一条事件时，另一条不会插进来。

    两个工具并发执行，``tool_execution_end`` 按完成顺序发（快的先）。订阅者处理每条
    结束事件都要 ``await``——如果交付没有锁，慢的那条处理到一半，快的那条就会把
    ``enter`` 插到它的 ``exit`` 前面。断言 enter/exit 严格成对，就是在断言"一条事件的
    分发完整走完，才轮到下一条"。
    """
    b_done = asyncio.Event()

    def release_b() -> None:
        b_done.set()

    slow = make_tool(lambda: None, name="slow")
    fast = make_tool(release_b, name="fast", wait_for=b_done)
    harness = Harness.build(tools=[slow, fast])
    harness.respond(tool_call_message("slow", "fast"), faux_message("done"))

    trace: list[str] = []

    async def listener(event: AgentEvent, signal: CancelToken) -> None:
        if isinstance(event, ToolExecutionEndEvent):
            trace.append(f"enter:{event.tool_name}")
            await asyncio.sleep(0.01)
            trace.append(f"exit:{event.tool_name}")

    harness.agent.subscribe(listener)
    await harness.prompt("读两个文件")

    assert len(trace) == 4
    for index in range(0, len(trace), 2):
        enter, exit_ = trace[index], trace[index + 1]
        assert enter.startswith("enter:") and exit_.startswith("exit:")
        assert enter.split(":")[1] == exit_.split(":")[1], f"事件分发交错了：{trace}"


# ----------------------------------------------------- 8. 队列原语的边界


def test_queue_peek_does_not_consume_and_drain_keeps_order() -> None:
    queue = PendingMessageQueue()
    queue.enqueue(user("一"))
    queue.enqueue(user("二"))

    assert [text_of(message) for message in queue.peek()] == ["一"]
    assert len(queue) == 2
    assert [text_of(message) for message in queue.drain()] == ["一"]
    assert [text_of(message) for message in queue.drain()] == ["二"]
    assert queue.has_items() is False
    assert queue.peek() == []
