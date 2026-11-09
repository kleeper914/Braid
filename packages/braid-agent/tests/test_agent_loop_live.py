"""真实端点实测：最小 loop 在真实 SSE 上的行为（DeepSeek）。

这是本项目唯一会花真钱的测试，默认被 ``-m "not network"`` 排除（见 ``pyproject.toml``
的 ``addopts``）。运行方式：

```bash
uv run --env-file .env pytest packages/braid-agent/tests/test_agent_loop_live.py -m network -q
```

**请求预算：3 次。** 单回合 1 次 + 两回合续传 2 次，没有别的；每次 ``max_tokens=64``，
回答限制在一句话内。

离线测试能证明事件序列与失败处理，证明不了三件事，所以必须真跑一次：

1. 真实 SSE 的分块经过 ``OpenAICompatProvider`` 再经过循环，``message_update`` 的
   delta 拼起来与最终消息一致——两个归一化层叠在一起仍然自洽；
2. 第二回合的请求里确实带着第一回合的助手消息——上下文是**转录投影**，不是循环里的
   某个隐藏状态；
3. 用量、耗时、模型信息来自真实响应，而不是 faux 的估算。
"""

from __future__ import annotations

import asyncio
import os

import pytest

from braid_agent import (
    AgentContext,
    AgentLoopConfig,
    AgentMessage,
    MessageUpdateEvent,
    agent_loop,
)
from braid_ai import (
    AssistantMessage,
    AssistantMessageEvent,
    Message,
    Model,
    ModelCost,
    Models,
    OpenAICompatConfig,
    OpenAICompatProvider,
    SimpleStreamOptions,
    SystemMessage,
    TextContent,
    TextDeltaEvent,
    ToolResultMessage,
    UserMessage,
)
from braid_ai.utils.clock import SystemClock

pytestmark = pytest.mark.network

#: 实测用的模型条目。目录里的其余模型本切片用不到（只有文本与流式）。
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

#: 凭证环境变量名。由 ``uv --env-file .env`` 注入进程环境，不落到任何代码里。
API_KEY_ENV = "DEEPSEEK_API_KEY"

#: 输出上限：一句话够用，同时把单次成本压到最低。
MAX_TOKENS = 64


def live_models() -> Models:
    """注册一个真实的 DeepSeek Provider；凭证由 ``Models`` 从环境变量解析。"""
    provider = OpenAICompatProvider(
        OpenAICompatConfig(base_url=DEEPSEEK.base_url),
        provider_id=DEEPSEEK.provider,
        env_keys=(API_KEY_ENV,),
        models=(DEEPSEEK,),
    )
    models = Models()
    models.set_provider(provider)
    return models


def live_config() -> AgentLoopConfig:
    return AgentLoopConfig(
        model=DEEPSEEK,
        convert_to_llm=to_llm,
        stream_options=SimpleStreamOptions(max_tokens=MAX_TOKENS, temperature=0.0),
        clock=SystemClock(),
    )


def to_llm(messages: list[AgentMessage]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


def user(text: str) -> UserMessage:
    return UserMessage(timestamp=SystemClock().now_ms(), content=text)


def text_of(message: AssistantMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


async def run_once(
    models: Models,
    prompts: list[AgentMessage],
    context: AgentContext,
) -> tuple[list[str], list[AssistantMessageEvent], list[AgentMessage]]:
    """跑一次 run，返回事件类型序列、助手事件序列与产出消息。"""
    kinds: list[str] = []
    updates: list[AssistantMessageEvent] = []
    stream = agent_loop(prompts, context, live_config(), stream_fn=models.stream)
    async with asyncio.timeout(180):
        async for event in stream:
            kinds.append(event.type)
            if isinstance(event, MessageUpdateEvent):
                updates.append(event.assistant_message_event)
    return kinds, updates, await stream.result()


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


async def test_live_single_turn_streams_text() -> None:
    require_key()
    models = live_models()

    kinds, updates, messages = await run_once(
        models,
        [user("用一句话说明你是谁，不要超过二十个字。")],
        AgentContext(messages=[SystemMessage(timestamp=0, content="回答只用一句话。")]),
    )

    assert kinds[0] == "agent_start"
    assert kinds[-1] == "agent_end"
    assert "turn_start" in kinds and "turn_end" in kinds
    assert "message_update" in kinds, "真实端点没有产生任何流式增量"

    answer = messages[-1]
    assert isinstance(answer, AssistantMessage)
    assert answer.stop_reason == "stop"
    assert answer.api == "openai-completions"
    assert answer.provider == DEEPSEEK.provider
    assert answer.model == DEEPSEEK.id

    text = text_of(answer)
    assert text.strip()
    # 两个归一化层叠加后仍然自洽：增量拼起来就是最终文本。
    assert "".join(event.delta for event in updates if isinstance(event, TextDeltaEvent)) == text

    assert answer.usage.input > 0
    assert answer.usage.output > 0
    assert isinstance(answer.timestamp, int) and not isinstance(answer.timestamp, bool)
    assert answer.duration_ms is not None and answer.duration_ms >= 0

    # -s 时把真实用量打出来：文档里的"实测结果"应当来自运行，而不是估算。
    print(
        f"\n[live] events={len(kinds)} updates={len(updates)} chars={len(text)} "
        f"usage=input:{answer.usage.input} output:{answer.usage.output} "
        f"duration_ms={answer.duration_ms}"
    )


async def test_live_second_turn_carries_the_transcript() -> None:
    require_key()
    models = live_models()
    context = AgentContext(messages=[SystemMessage(timestamp=0, content="回答尽量短，只给结论。")])

    _kinds, _updates, first = await run_once(models, [user("记住数字 41。只回复“好”。")], context)
    context = AgentContext(messages=[*context.messages, *first])
    _kinds, _updates, second = await run_once(models, [user("把它加 1，只回复数字。")], context)

    transcript = [*context.messages, *second]
    assert [message.role for message in transcript] == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    reply = second[-1]
    assert isinstance(reply, AssistantMessage)
    assert reply.stop_reason == "stop"
    assert "42" in text_of(reply), f"第二回合没有用上第一回合的上下文：{text_of(reply)!r}"

    # 第二回合的输入一定比第一回合多：请求里多了一条助手消息与一条用户消息。
    first_answer = first[-1]
    assert isinstance(first_answer, AssistantMessage)
    assert reply.usage.input > first_answer.usage.input
