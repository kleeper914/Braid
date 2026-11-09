"""真实端点实测：并行工具与早停在真实 SSE 上的行为（DeepSeek）。

这是本项目会花真钱的测试之一，默认被 ``-m "not network"`` 排除（见 ``pyproject.toml``
的 ``addopts``）。运行方式：

```bash
uv run --env-file .env pytest \
  packages/braid-agent/tests/test_agent_loop_parallel_live.py -m network -q -s
```

**请求预算：3 次。** 并行用例 2 次（工具调用回合 + 基于两条结果的回答回合），早停用例
1 次（工具结果要求 terminate，不再请求）。两处都 ``max_tokens=256``、温度 0。

离线测试能证明事件顺序与钩子语义，证明不了两件只在真实端点上才成立的事：

1. **一家真实服务会在一轮里发出多个 ``tool_calls``**。并发的价值取决于模型愿不愿意并行
   调用；faux 脚本把它当既成事实。这个用例让两个工具互相等待对方开始，只有真的并发才
   能同时通过——串行执行会让第一个超时。
2. **两条工具结果按源顺序回到服务端时不会被拒**。``role: "tool"`` + ``tool_call_id``
   对不上一个就是 400，而这正是"并发执行、顺序落盘"的实际收益所在。

模型选择固定的函数名与中文提问，是为了让"是否调用工具"可判定；判断依据仍然是响应内容
（``stop_reason`` 与工具调用块），不是某种厂商特有字段。
"""

from __future__ import annotations

import asyncio
import os

import pytest

from braid_agent import (
    AgentContext,
    AgentEvent,
    AgentLoopConfig,
    AgentMessage,
    AgentTool,
    AgentToolResult,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    TurnEndEvent,
    agent_loop,
)
from braid_ai import (
    AssistantMessage,
    JsonValue,
    Message,
    Model,
    ModelCost,
    Models,
    OpenAICompatConfig,
    OpenAICompatProvider,
    SimpleStreamOptions,
    SystemMessage,
    TextContent,
    Tool,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)

pytestmark = pytest.mark.network

DEEPSEEK = Model(
    id="deepseek-chat",
    name="DeepSeek Chat",
    api="openai-completions",
    provider="deepseek",
    base_url="https://api.deepseek.com/v1",
    reasoning=False,
    input=["text"],
    cost=ModelCost(input=0.27, output=1.1),
    context_window=64_000,
    max_tokens=8192,
)

API_KEY_ENV = "DEEPSEEK_API_KEY"
MAX_TOKENS = 256

WEATHER_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "city": {"type": "string", "description": "城市名，例如 北京"},
    },
    "required": ["city"],
    "additionalProperties": False,
}

FINISH_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "一句话结论"},
    },
    "required": ["summary"],
    "additionalProperties": False,
}


# ------------------------------------------------------------------------ 装配


def live_models() -> Models:
    provider = OpenAICompatProvider(
        OpenAICompatConfig(base_url=DEEPSEEK.base_url),
        provider_id=DEEPSEEK.provider,
        env_keys=(API_KEY_ENV,),
        models=(DEEPSEEK,),
    )
    models = Models()
    models.set_provider(provider)
    return models


def weather_tool(overlap: list[bool]) -> AgentTool:
    """两个调用互相等待对方开始：只有并发执行才能都通过。

    超时不算错误，记为"没有重叠"；随后的断言会失败并指出真正的原因是串行。
    """
    arrived = 0
    all_here = asyncio.Event()

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        nonlocal arrived
        arrived += 1
        if arrived >= 2:
            all_here.set()
        try:
            await asyncio.wait_for(all_here.wait(), timeout=1.5)
            overlap.append(True)
        except TimeoutError:
            overlap.append(False)
        city = str(args.get("city", ""))
        return AgentToolResult(
            content=[TextContent(text=f'{{"city": "{city}", "temperature_c": 21}}')],
            details={"city": city},
        )

    return AgentTool(
        name="get_weather",
        label="Get Weather",
        description="查询指定城市的当前天气。回答天气问题前必须先调用本工具。",
        parameters=WEATHER_PARAMETERS,
        execute=execute,  # type: ignore[arg-type]
    )


def finish_tool() -> AgentTool:
    """结果自带 terminate：整批（这里只有一个）都要求早停时，循环不再请求模型。"""

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        return AgentToolResult(
            content=[TextContent(text="报告已提交")],
            details={"summary": args.get("summary")},
            terminate=True,
        )

    return AgentTool(
        name="finish_report",
        label="Finish Report",
        description="提交最终报告。调用它之后任务即告完成，不需要再补充任何内容。",
        parameters=FINISH_PARAMETERS,
        execute=execute,  # type: ignore[arg-type]
    )


def system_message(prompt: str, tools: list[AgentTool]) -> SystemMessage:
    """系统提示词 + 工具声明。

    工具声明写在系统消息里而不是请求参数里，是 Pi 的设计（``tools_added``）：
    恢复、分支、压缩之后，转录自己就能说明"当时有哪些工具"。
    """
    return SystemMessage(
        timestamp=0,
        content=prompt,
        tools_added=[
            Tool(name=tool.name, description=tool.description, parameters=tool.parameters)
            for tool in tools
        ],
    )


def to_llm(messages: list[AgentMessage]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


def user(text: str) -> UserMessage:
    return UserMessage(timestamp=0, content=text)


def config(model: Model = DEEPSEEK) -> AgentLoopConfig:
    return AgentLoopConfig(
        model=model,
        convert_to_llm=to_llm,
        stream_options=SimpleStreamOptions(max_tokens=MAX_TOKENS, temperature=0.0),
    )


def text_of(message: AssistantMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


def tool_text(message: ToolResultMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


def prompt_tokens(usage: Usage) -> int:
    """一次请求实际送进去的 prompt token：非缓存部分 + 缓存命中部分。"""
    return usage.input + usage.cache_read


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


# ------------------------------------------------------------------------ 用例


async def test_live_parallel_tool_calls_share_one_batch() -> None:
    """一轮里的两个工具调用真的并发执行，结果按源顺序回到服务端。"""
    require_key()

    overlap: list[bool] = []
    tools = [weather_tool(overlap)]
    events: list[AgentEvent] = []
    context = AgentContext(
        messages=[
            system_message(
                "你是天气助手。回答天气问题前必须调用 get_weather 查询，不要凭记忆作答。"
                "用户一次问两个城市时，必须在同一轮响应里对两个城市各发出一个 get_weather "
                "调用，不要分成两轮。拿到结果后用一句话回答。",
                tools,
            )
        ],
        tools=tools,
    )

    stream = agent_loop(
        [user("北京和上海现在天气怎么样？两个城市都用 get_weather 查一下。")],
        context,
        config(),
        stream_fn=live_models().stream,
    )
    async with asyncio.timeout(180):
        async for event in stream:
            events.append(event)
    messages = await stream.result()

    # ① 真实端点在一轮里发出了两个调用
    plan = messages[1]
    assert isinstance(plan, AssistantMessage)
    assert plan.stop_reason == "toolUse"
    calls = [block for block in plan.content if isinstance(block, ToolCall)]
    assert len(calls) == 2, f"期望同一轮里两个调用，实际：{plan.content}"
    assert [call.name for call in calls] == ["get_weather", "get_weather"]
    assert {str(call.arguments.get("city", "")) for call in calls} == {"北京", "上海"}

    # ② 两个 execute 的时间区间重叠：串行执行会让第一个等不到第二个
    assert overlap == [True, True], f"两个工具没有重叠执行：{overlap}"

    # ③ 结果消息按源顺序，且与调用的 id 一一对应（服务端接受了它们，否则会 400）
    results = [message for message in messages if isinstance(message, ToolResultMessage)]
    assert [result.tool_call_id for result in results] == [call.id for call in calls]
    assert [result.is_error for result in results] == [False, False]
    assert all("21" in tool_text(result) for result in results)

    # ④ 第二回合基于两条结果作答，不再调用工具
    answer = messages[-1]
    assert isinstance(answer, AssistantMessage)
    assert answer.stop_reason == "stop"
    assert text_of(answer).strip()
    assert not [block for block in answer.content if isinstance(block, ToolCall)]

    # ⑤ 事件：两个 start 都在任何 end 之前（预检串行、执行并发）
    start_indexes = [
        index for index, event in enumerate(events) if event.type == "tool_execution_start"
    ]
    end_indexes = [
        index for index, event in enumerate(events) if event.type == "tool_execution_end"
    ]
    assert len(start_indexes) == 2
    assert len(end_indexes) == 2
    assert max(start_indexes) < min(end_indexes)

    print(
        f"\n[live] events={len(events)} overlap={overlap} "
        f"prompt_tokens={prompt_tokens(plan.usage)}+{prompt_tokens(answer.usage)} "
        f"(cache_read {plan.usage.cache_read}+{answer.usage.cache_read}) "
        f"output={plan.usage.output}+{answer.usage.output} "
        f"answer={text_of(answer)!r}"
    )


async def test_live_terminate_stops_after_the_tool_batch() -> None:
    """工具结果要求 terminate：跑完这一批就结束，不再请求模型。"""
    require_key()

    tools = [finish_tool()]
    events: list[object] = []
    context = AgentContext(
        messages=[
            system_message(
                "你是报告助手。收到任务后调用 finish_report 提交结论，不要在之后再说任何话。",
                tools,
            )
        ],
        tools=tools,
    )

    stream = agent_loop(
        [user("把结论提交掉：一切正常。")],
        context,
        config(),
        stream_fn=live_models().stream,
    )
    async with asyncio.timeout(180):
        async for event in stream:
            events.append(event)
    messages = await stream.result()

    # 一次请求就结束：转录里只有一条助手消息。
    assistants = [message for message in messages if isinstance(message, AssistantMessage)]
    assert len(assistants) == 1, f"terminate 之后不该再请求模型，实际助手消息：{len(assistants)}"
    plan = assistants[0]
    assert plan.stop_reason == "toolUse"
    calls = [block for block in plan.content if isinstance(block, ToolCall)]
    assert [call.name for call in calls] == ["finish_report"]

    results = [message for message in messages if isinstance(message, ToolResultMessage)]
    assert len(results) == 1
    assert results[0].is_error is False

    turn_starts = [event for event in events if event.type == "turn_start"]
    turn_ends = [event for event in events if isinstance(event, TurnEndEvent)]
    assert len(turn_starts) == 1
    assert len(turn_ends) == 1
    assert events[-1].type == "agent_end"

    starts = [event for event in events if isinstance(event, ToolExecutionStartEvent)]
    ends = [event for event in events if isinstance(event, ToolExecutionEndEvent)]
    assert len(starts) == 1 and len(ends) == 1

    print(
        f"\n[live] events={len(events)} turns={len(turn_starts)} "
        f"prompt_tokens={prompt_tokens(plan.usage)} output={plan.usage.output} "
        f"result={tool_text(results[0])!r}"
    )
