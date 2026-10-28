"""工具装载声明：把"能执行的工具"与"已声明的工具"的差异变成一条系统消息。

对应上游 ``pi/packages/agent/src/agent-loop.ts`` 的 ``declareToolChanges``（及其
``withToolChanges`` / ``NO_CHANGES`` 辅助）。

断言分两层：

1. **纯函数**：给定转录与可执行集合，返回哪些消息。这一层能穷举三档行为
   （合并进待发系统消息 / 新建一条 / 什么都不做），也能固定插入位置。
2. **经循环**：跑一次 faux 回合，确认补丁真的以 ``message_start``/``message_end``
   出现，且重放转录得到的工具集等于可执行集合。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from pi_agent import (
    AgentContext,
    AgentLoopConfig,
    AgentMessage,
    AgentTool,
    AgentToolResult,
    agent_loop,
    tool_declarations,
)
from pi_agent.loop import declare_tool_changes
from pi_ai import (
    AssistantMessage,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    JsonValue,
    Message,
    Models,
    SystemMessage,
    TextContent,
    ToolReference,
    ToolResultMessage,
    UserMessage,
    faux_message,
    get_current_tools,
)

T0 = 1_760_000_000_000
PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
}


def make_tool(name: str, *, description: str | None = None) -> AgentTool:
    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        return AgentToolResult(content=[TextContent(text="ok")])

    return AgentTool(
        name=name,
        label=name.title(),
        description=description or f"{name} tool",
        parameters=PARAMETERS,
        execute=execute,  # type: ignore[arg-type]
    )


def context_of(
    messages: Sequence[AgentMessage] = (), tools: Sequence[AgentTool] = ()
) -> AgentContext:
    return AgentContext(messages=list(messages), tools=list(tools))


# -------------------------------------------------------------- 三档行为


def test_no_change_returns_the_pending_messages_untouched() -> None:
    """已经声明过、可执行集合也没变：一条消息都不该多出来。"""
    read = make_tool("read")
    declared = SystemMessage(timestamp=T0, content="", tools_added=tool_declarations([read]))
    context = context_of([declared], [read])

    prompt = UserMessage(timestamp=T0, content="hi")
    result = declare_tool_changes(context, [prompt], now_ms=T0)

    assert result == [prompt]


def test_new_tools_are_declared_before_the_first_non_system_message() -> None:
    """补丁必须排在用户消息之前，否则那一回合的请求里模型还看不到工具。"""
    context = context_of([SystemMessage(timestamp=T0, content="be brief")], [make_tool("read")])
    prompt = UserMessage(timestamp=T0, content="hi")

    result = declare_tool_changes(context, [prompt], now_ms=T0)

    assert len(result) == 2
    patch = result[0]
    assert isinstance(patch, SystemMessage)
    assert patch.content == ""
    assert patch.timestamp == T0
    assert [tool.name for tool in patch.tools_added or []] == ["read"]
    assert patch.tools_removed is None
    assert result[1] is prompt


def test_removed_tools_are_declared_by_name() -> None:
    read = make_tool("read")
    declared = SystemMessage(
        timestamp=T0, content="", tools_added=tool_declarations([read, make_tool("bash")])
    )
    context = context_of([declared], [read])

    result = declare_tool_changes(context, [UserMessage(timestamp=T0, content="hi")], now_ms=T0)

    patch = result[0]
    assert isinstance(patch, SystemMessage)
    assert patch.tools_added is None
    assert [item.name for item in patch.tools_removed or []] == ["bash"]


def test_redefined_tool_appears_on_both_sides() -> None:
    old = make_tool("edit", description="v1")
    declared = SystemMessage(timestamp=T0, content="", tools_added=tool_declarations([old]))
    context = context_of([declared], [make_tool("edit", description="v2")])

    result = declare_tool_changes(context, [UserMessage(timestamp=T0, content="hi")], now_ms=T0)

    patch = result[0]
    assert isinstance(patch, SystemMessage)
    assert [tool.name for tool in patch.tools_added or []] == ["edit"]
    assert [item.name for item in patch.tools_removed or []] == ["edit"]


# -------------------------------------------------------------- 合并进待发系统消息


def test_patch_merges_into_an_existing_pending_system_message() -> None:
    """待发消息里已经有一条系统消息时，工具字段写回它，而不是再插一条。"""
    context = context_of([SystemMessage(timestamp=T0, content="be brief")], [make_tool("read")])
    steering = SystemMessage(timestamp=T0, content="补充一条指令")
    prompt = UserMessage(timestamp=T0, content="hi")

    result = declare_tool_changes(context, [steering, prompt], now_ms=T0)

    assert len(result) == 2
    merged = result[0]
    assert isinstance(merged, SystemMessage)
    # 内容与时间戳保留，只换工具字段。
    assert merged.content == "补充一条指令"
    assert merged.timestamp == T0
    assert [tool.name for tool in merged.tools_added or []] == ["read"]
    assert result[1] is prompt


def test_pending_system_message_without_changes_is_returned_as_is() -> None:
    """待发系统消息自己没写工具字段、可执行集合也一致时，保留调用方的对象。"""
    read = make_tool("read")
    declared = SystemMessage(timestamp=T0, content="", tools_added=tool_declarations([read]))
    context = context_of([declared], [read])
    steering = SystemMessage(timestamp=T0, content="补充一条指令")

    result = declare_tool_changes(context, [steering], now_ms=T0)

    assert result[0] is steering
    assert steering.tools_added is None


def test_pending_system_message_tool_fields_are_intent_not_fact() -> None:
    """待发系统消息上的工具字段被视为"意图"，先清空再按转录重算。

    否则调用方每回合重写一遍 ``tools_added``，差异就会一直判成"没变"，
    而转录里其实一条声明都没有。
    """
    context = context_of([], [make_tool("read"), make_tool("bash")])
    intent = SystemMessage(
        timestamp=T0, content="be brief", tools_added=tool_declarations([make_tool("read")])
    )

    result = declare_tool_changes(context, [intent], now_ms=T0)

    merged = result[0]
    assert isinstance(merged, SystemMessage)
    assert sorted(tool.name for tool in merged.tools_added or []) == ["bash", "read"]


def test_removing_every_tool_leaves_only_removals() -> None:
    declared = SystemMessage(
        timestamp=T0, content="", tools_added=tool_declarations([make_tool("read")])
    )
    context = context_of([declared], [])

    result = declare_tool_changes(context, [UserMessage(timestamp=T0, content="hi")], now_ms=T0)

    patch = result[0]
    assert isinstance(patch, SystemMessage)
    assert patch.tools_added is None
    assert patch.tools_removed == [ToolReference(name="read")]


# -------------------------------------------------------------- 重放不变式


def test_replaying_the_declared_transcript_yields_the_executable_set() -> None:
    """声明之后的转录，重放出来的工具集必须与可执行集合一致。

    这条是整机制的验收条件：模型看到的、我们能执行的，必须是同一个集合。
    """
    read, bash = make_tool("read"), make_tool("bash")
    history: list[AgentMessage] = [SystemMessage(timestamp=T0, content="be brief")]
    context = context_of(history, [read])

    first = declare_tool_changes(context, [UserMessage(timestamp=T0, content="hi")], now_ms=T0)
    history.extend(first)

    context = context_of(history, [read, bash])
    second = declare_tool_changes(
        context, [UserMessage(timestamp=T0 + 1, content="再来")], now_ms=T0 + 1
    )
    history.extend(second)

    assert [tool.name for tool in get_current_tools(history)] == ["read", "bash"]


# -------------------------------------------------------------- 经循环


def _to_llm(messages: list[AgentMessage]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


async def test_loop_declares_tools_once_and_reuses_the_transcript_afterwards() -> None:
    """第一次 run 声明工具，第二次 run 不重复声明（转录里已经有了）。"""
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock)
    faux.set_responses([faux_message("第一次"), faux_message("第二次")])
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)

    context = context_of([], [make_tool("read")])
    config = AgentLoopConfig(model=faux.get_model(), convert_to_llm=_to_llm, clock=clock)

    first: list[AgentMessage]
    stream = agent_loop(
        [UserMessage(timestamp=T0, content="hi")], context, config, stream_fn=models.stream
    )
    async with asyncio.timeout(5):
        async for _event in stream:
            pass
    first = await stream.result()

    assert isinstance(first[0], SystemMessage)
    assert first[0].content == ""
    assert [tool.name for tool in first[0].tools_added or []] == ["read"]

    # 第二次 run 的上下文来自上一次的转录，工具没变，于是没有新的声明消息。
    second_context = context_of([*context.messages, *first], [make_tool("read")])
    stream = agent_loop(
        [UserMessage(timestamp=T0 + 1, content="再来")],
        second_context,
        config,
        stream_fn=models.stream,
    )
    async with asyncio.timeout(5):
        async for _event in stream:
            pass
    second = await stream.result()

    assert [message.role for message in second] == ["user", "assistant"]
