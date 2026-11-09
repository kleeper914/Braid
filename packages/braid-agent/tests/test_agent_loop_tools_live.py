"""真实端点实测：工具调用闭环在真实 SSE 上的行为（DeepSeek）。

这是本项目会花真钱的测试之一，默认被 ``-m "not network"`` 排除（见 ``pyproject.toml``
的 ``addopts``）。运行方式：

```bash
uv run --env-file .env pytest \
    packages/braid-agent/tests/test_agent_loop_tools_live.py -m network -q -s
```

**请求预算：2 次。** 一次工具调用回合 + 一次基于工具结果的回答回合，没有别的；
``max_tokens=256``，工具结果是一行固定 JSON。

离线测试（``test_agent_loop_tools.py``）能证明事件顺序、失败翻译与结果消息形状，
证明不了三件只在真实端点上才成立的事：

1. **工具声明真的被发出去了**：声明在转录的系统消息里（``tools_added``），由
   ``OpenAICompatProvider`` 折成请求体的 ``tools`` 数组。写真机不认这条链路，"工具调用"
   就只是 faux 的脚本；
2. **真实 ``tool_calls`` 分片能被累积成完整参数并执行**：DeepSeek 的参数也是多帧到达的，
   中途的 partial 参数是 ``{}``，只有 ``toolcall_end`` 才可信；
3. **工具结果能被服务端接受**：``role: "tool"`` + ``tool_call_id`` 的形状错一个字就 400，
   而这正好是"结果消息作为下一回合输入"的唯一通道。

模型选择固定的函数名与中文提问，是为了让"是否调用工具"这件事可判定；判断依据仍然是
响应内容（``stop_reason`` 与工具调用块），不是某种厂商特有的字段。
"""

from __future__ import annotations

import asyncio
import os

import pytest

from braid_agent import (
    AgentContext,
    AgentLoopConfig,
    AgentMessage,
    AgentTool,
    AgentToolResult,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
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

#: 实测用的模型条目。DeepSeek Chat 支持 function calling。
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

#: 工具的 JSON Schema。声明与校验用**同一份**，避免"模型按 A 声明调用、按 B 校验"。
WEATHER_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "city": {"type": "string", "description": "城市名，例如 北京"},
    },
    "required": ["city"],
    "additionalProperties": False,
}

WEATHER_RESULT = '{"city": "北京", "temperature_c": 21, "condition": "晴"}'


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


def weather_tool(calls: list[dict[str, JsonValue]]) -> AgentTool:
    """固定答案的天气工具：只记录参数，不做任何网络请求。"""

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        calls.append(args)
        return AgentToolResult(
            content=[TextContent(text=WEATHER_RESULT)],
            details={"city": args.get("city")},
        )

    return AgentTool(
        name="get_weather",
        label="Get Weather",
        description="查询指定城市的当前天气。回答天气问题前必须先调用本工具。",
        parameters=WEATHER_PARAMETERS,
        execute=execute,  # type: ignore[arg-type]
    )


def system_message() -> SystemMessage:
    """系统提示词 + 工具声明。

    工具声明写在系统消息里而不是请求参数里，是 Pi 的设计（``tools_added``）：
    恢复、分支、压缩之后，转录自己就能说明"当时有哪些工具"。
    """
    return SystemMessage(
        timestamp=0,
        content=(
            "你是一个严谨的助手。回答天气问题之前必须调用 get_weather 工具查询，"
            "不要凭记忆作答。拿到结果后用一句中文回答。"
        ),
        tools_added=[
            Tool(
                name="get_weather",
                description="查询指定城市的当前天气。回答天气问题前必须先调用本工具。",
                parameters=WEATHER_PARAMETERS,
            )
        ],
    )


def config() -> AgentLoopConfig:
    return AgentLoopConfig(
        model=DEEPSEEK,
        convert_to_llm=to_llm,
        stream_options=SimpleStreamOptions(max_tokens=MAX_TOKENS, temperature=0.0),
    )


def to_llm(messages: list[AgentMessage]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


def user(text: str) -> UserMessage:
    return UserMessage(timestamp=0, content=text)


def text_of(message: AssistantMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


def tool_text(message: ToolResultMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


async def test_live_tool_round_trip() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    calls: list[dict[str, JsonValue]] = []
    events: list[str] = []
    updates = 0
    durations: list[int | None] = []
    context = AgentContext(messages=[system_message()], tools=[weather_tool(calls)])

    stream = agent_loop(
        [user("北京现在天气怎么样？用工具查一下。")],
        context,
        config(),
        stream_fn=live_models().stream,
    )
    async with asyncio.timeout(180):
        async for event in stream:
            events.append(event.type)
            if isinstance(event, MessageUpdateEvent):
                updates += 1
            elif isinstance(event, ToolExecutionEndEvent):
                durations.append(event.duration_ms)
            elif isinstance(event, ToolExecutionStartEvent):
                assert event.tool_name == "get_weather"
    messages = await stream.result()

    # ① 闭环的消息形状：user → assistant(toolCall) → toolResult → assistant(text)
    assert [message.role for message in messages] == [
        "user",
        "assistant",
        "toolResult",
        "assistant",
    ]

    # ② 真实端点确实发出了工具调用，参数是完整且已校验的
    plan = messages[1]
    assert isinstance(plan, AssistantMessage)
    assert plan.stop_reason == "toolUse"
    calls_in_message = [block for block in plan.content if isinstance(block, ToolCall)]
    assert len(calls_in_message) == 1, f"期望一次工具调用，实际：{plan.content}"
    call = calls_in_message[0]
    assert call.name == "get_weather"
    assert "北京" in str(call.arguments.get("city", ""))
    assert calls == [call.arguments], "工具收到的参数与模型发出的不一致"

    # ③ 工具结果作为独立消息进了转录，并被服务端接受（否则第二个回合会 400）
    result = messages[2]
    assert isinstance(result, ToolResultMessage)
    assert result.tool_call_id == call.id
    assert result.is_error is False
    assert "21" in tool_text(result)

    # ④ 第二回合基于工具结果作答，而不是重复调用
    answer = messages[3]
    assert isinstance(answer, AssistantMessage)
    assert answer.stop_reason == "stop"
    assert text_of(answer).strip()
    assert not [block for block in answer.content if isinstance(block, ToolCall)]

    # ⑤ 事件序列里有完整的三段工具执行事件，且只执行了一次
    assert events[0] == "agent_start" and events[-1] == "agent_end"
    assert events.count("tool_execution_start") == 1
    assert events.count("tool_execution_end") == 1
    # 耗时来自真实调用（单调时钟），不是 0 也不是负数。
    assert durations and all(value is not None and value >= 0 for value in durations)

    # ⑥ 真实用量：第二回合的 prompt 里多了工具结果，输入 token 一定更多
    #
    # 注意不能直接比 ``usage.input``：DeepSeek 会自动启用前缀缓存，第二回合命中的部分被
    # 记进 ``cache_read``，而 Provider 把 ``prompt_tokens`` 减掉缓存后才是 ``input``
    # （见 openai_compat.py 的 _parse_usage）。按"实际发出去的 prompt"比才成立。
    assert prompt_tokens(answer.usage) > prompt_tokens(plan.usage)
    print(
        f"\n[live] events={len(events)} updates={updates} "
        f"tool_calls={len(calls)} city={calls[0].get('city')!r} duration_ms={durations[0]} "
        f"prompt_tokens={prompt_tokens(plan.usage)}+{prompt_tokens(answer.usage)} "
        f"(cache_read {plan.usage.cache_read}+{answer.usage.cache_read}) "
        f"output={plan.usage.output}+{answer.usage.output} "
        f"answer={text_of(answer)!r}"
    )


def prompt_tokens(usage: Usage) -> int:
    """一次请求实际送进去的 prompt token：非缓存部分 + 缓存命中部分。"""
    return usage.input + usage.cache_read
