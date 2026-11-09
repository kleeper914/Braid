"""真实端点实测：有状态 Agent 的 steering 与取消（DeepSeek）。

这是会花真钱的测试，默认被 ``-m "not network"`` 排除。运行方式：

```bash
uv run --env-file .env pytest packages/braid-agent/tests/test_agent_state_live.py -m network -q -s
```

**请求预算：3 次。** steering 用例 2 次（原始提问 + 插话后的追问），取消用例 1 次
（在被取消之前已经发出）。每次 ``max_tokens`` 都压得很低，回答限制在一句话内。

离线测试已经覆盖了队列时机与取消的形态，这里要证明的是剩下三件只有真端点才能证明的事：

1. **插话真的进了第二次请求的上下文**：离线用 Faux 只能证明循环把消息放进了
   ``TranscriptContext``；真实端点要用 ``usage.input`` 的增长来证明消息确实发给了模型。
2. **第一回合的回答留在转录里**：第二次请求的输入比第一次大，且模型能接着上一句回答
   （"42"），说明 Agent 的状态不是循环里的隐藏变量。
3. **协作式取消在真实 SSE 上生效**：``cancel`` 标志只在帧之间被检查，真端点必须
   连续产帧才有停下的机会；停产的结果是一条 ``stop_reason="aborted"`` 的消息。
"""

from __future__ import annotations

import asyncio
import os

import pytest

from braid_agent import Agent, AgentEvent, MessageEndEvent, MessageUpdateEvent
from braid_ai import (
    AssistantMessage,
    Model,
    ModelCost,
    Models,
    OpenAICompatConfig,
    OpenAICompatProvider,
    SimpleStreamOptions,
    SystemMessage,
    TextContent,
    UserMessage,
)
from braid_ai.utils.clock import SystemClock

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

#: 凭证由 ``uv --env-file .env`` 注入进程环境，代码里不留任何密钥。
API_KEY_ENV = "DEEPSEEK_API_KEY"

#: 输出上限：一句话够用。
MAX_TOKENS = 64

#: 取消用例要有足够多的 SSE 帧，取消检查才有机会命中。
ABORT_MAX_TOKENS = 256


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


def live_agent(*, max_tokens: int = MAX_TOKENS, system: str = "回答只用一句话。") -> Agent:
    return Agent(
        stream_fn=live_models().stream,
        model=DEEPSEEK,
        clock=SystemClock(),
        messages=[SystemMessage(timestamp=0, content=system)],
        stream_options=SimpleStreamOptions(max_tokens=max_tokens, temperature=0.0),
    )


def text_of(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(block.text for block in content if isinstance(block, TextContent))


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


async def test_live_steering_reaches_the_second_request() -> None:
    require_key()
    agent = live_agent(system="回答尽量短，只给结论。")
    steered = False
    answers: list[AssistantMessage] = []

    def steer_after_the_first_answer(event: AgentEvent, signal: object) -> None:
        nonlocal steered
        if (
            isinstance(event, MessageEndEvent)
            and isinstance(event.message, AssistantMessage)
            and not steered
        ):
            steered = True
            answers.append(event.message)
            agent.steer(
                UserMessage(
                    timestamp=SystemClock().now_ms(),
                    content="现在把这个数字乘以 6，只回复结果数字。",
                )
            )

    agent.subscribe(steer_after_the_first_answer)

    async with asyncio.timeout(180):
        await agent.prompt("记住数字 7。只回复“好”。")

    assert steered, "第一回合没有产生助手消息，插话没有机会发生"
    assert [message.role for message in agent.state.messages] == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
    ]

    first = agent.state.messages[2]
    second = agent.state.messages[4]
    assert isinstance(first, AssistantMessage) and isinstance(second, AssistantMessage)
    assert first.stop_reason == "stop"
    assert second.stop_reason == "stop"
    assert second.provider == DEEPSEEK.provider
    assert second.api == "openai-completions"
    assert "42" in text_of(second), f"第二回合没有用上第一回合的上下文：{text_of(second)!r}"
    # 第二次请求带着第一回合的回答与插话，输入 token 一定更多。
    assert second.usage.input > first.usage.input
    assert second.usage.output > 0
    assert agent.state.is_streaming is False
    assert agent.state.streaming_message is None

    print(
        f"\n[live] 回合=2 首答={text_of(first)!r} 追问后={text_of(second)!r} "
        f"usage=input:{first.usage.input}->{second.usage.input}"
    )


async def test_live_abort_mid_stream_leaves_an_aborted_message() -> None:
    require_key()
    agent = live_agent(max_tokens=ABORT_MAX_TOKENS, system="按用户要求逐条输出。")
    updates = 0
    aborted_at: list[int] = []

    def abort_on_first_delta(event: AgentEvent, signal: object) -> None:
        nonlocal updates
        if isinstance(event, MessageUpdateEvent):
            updates += 1
            if updates == 1:
                aborted_at.append(updates)
                agent.abort()

    agent.subscribe(abort_on_first_delta)

    async with asyncio.timeout(180):
        await agent.prompt("从 1 数到 100，每个数字单独一行，不要省略。")

    assert aborted_at == [1], "没有收到任何流式增量，取消没有机会命中"
    last = agent.state.messages[-1]
    assert isinstance(last, AssistantMessage)
    assert last.stop_reason == "aborted", f"取消没有生效：{last.stop_reason}"
    assert last.error_message
    assert agent.state.is_streaming is False
    assert agent.state.streaming_message is None

    print(f"\n[live] 增量数={updates} stop_reason={last.stop_reason} error={last.error_message!r}")
