"""实测：终值唤醒在真实端点上的两条路径（DeepSeek ``deepseek-chat``）。

会花真钱，默认被 ``-m "not network"`` 排除。运行方式::

    uv run --env-file .env pytest packages/braid-ai/tests/test_event_stream_live.py \
        -m network -q -s

**模型请求预算：2 次，上限 3 次。** 两次请求各回答一个短问题，``max_tokens=64``。

离线用例（``test_event_stream.py``）已经用假事件证明了两件事：``push`` 终态事件会
唤醒挂起的 ``result()``，也会给其余挂起的消费者放哨兵。真实端点上要补的证据是
"这条路径在真实 SSE 流里也成立"：

1. **直接路径**：不消费事件、直接等 ``result()``。真实 Provider 的 ``done`` 事件
   到达时终值必须立刻可读，``duration_ms`` 已写入。
2. **转发路径**：外层流只收到内层终态事件，**从不调用 ``end()``**。这是
   事件流修掉的死锁形态——先挂起的 ``result()`` 在真实网络上同样必须醒来。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable

import pytest

from braid_ai import (
    AssistantMessage,
    AssistantMessageEventStream,
    DoneEvent,
    EnvAuthResolver,
    ErrorEvent,
    Model,
    ModelCost,
    Models,
    OpenAICompatConfig,
    OpenAICompatProvider,
    SimpleStreamOptions,
    StreamOptions,
    TextContent,
    TranscriptContext,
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

#: 硬性请求上限。第 4 次请求直接抛错——宁可测试失败，也不要继续花钱。
MAX_REQUESTS = 3

MAX_TOKENS = 64

#: 一次真实请求的正常耗时上限。挂起缺陷的表现是"永远不返回"，
#: 不设等待上限就会把 CI 卡在 pytest 的超时里，看不出是哪条路径坏掉。
RESULT_TIMEOUT_S = 90.0

type StreamFn = Callable[
    [Model, TranscriptContext, StreamOptions | None], AssistantMessageEventStream
]


def live_models() -> Models:
    provider = OpenAICompatProvider(
        OpenAICompatConfig(base_url=DEEPSEEK.base_url),
        provider_id=DEEPSEEK.provider,
        env_keys=(API_KEY_ENV,),
        models=(DEEPSEEK,),
    )
    models = Models(auth=EnvAuthResolver())
    models.set_provider(provider)
    return models


def counting(models: Models, budget: dict[str, int]) -> StreamFn:
    """包一层计数：超预算的请求在发出去之前就失败。"""

    def stream(
        model: Model, context: TranscriptContext, options: StreamOptions | None
    ) -> AssistantMessageEventStream:
        budget["n"] += 1
        if budget["n"] > MAX_REQUESTS:
            raise RuntimeError(f"实测请求数超过上限 {MAX_REQUESTS}，已中止")
        return models.stream(model, context, options)

    return stream


def question(text: str) -> TranscriptContext:
    return TranscriptContext(messages=[UserMessage(timestamp=0, content=[TextContent(text=text)])])


def visible_text(message: AssistantMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


async def test_live_result_returns_on_terminal_event() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    models = live_models()
    budget = {"n": 0}
    stream_fn = counting(models, budget)

    # 直接等终值：不消费事件，也不额外调 end()——Provider 自己会在 finally 里收尾，
    # 这里要验证的是"终值在 done 事件那一刻就可用"。
    stream = stream_fn(
        DEEPSEEK,
        question("用一句话回答：1 加 1 等于几？"),
        SimpleStreamOptions(max_tokens=MAX_TOKENS),
    )
    message = await asyncio.wait_for(stream.result(), timeout=RESULT_TIMEOUT_S)

    assert budget["n"] == 1
    assert message.stop_reason == "stop"
    assert message.duration_ms is not None
    assert visible_text(message)
    print(f"\n[直接路径] stop_reason={message.stop_reason} duration_ms={message.duration_ms}")
    print(f"[直接路径] 回答：{visible_text(message)}")


async def test_live_forwarded_terminal_event_wakes_result() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    models = live_models()
    budget = {"n": 0}
    stream_fn = counting(models, budget)

    inner = stream_fn(
        DEEPSEEK,
        question("用一句话回答：2 加 2 等于几？"),
        SimpleStreamOptions(max_tokens=MAX_TOKENS),
    )
    outer: AssistantMessageEventStream = AssistantMessageEventStream()

    async def forward_terminal_only() -> None:
        """只把终态事件交给外层，绝不调用 ``outer.end()``。"""
        async for event in inner:
            if isinstance(event, (DoneEvent, ErrorEvent)):
                outer.push(event)

    # 先把 result() 挂起来，再让响应到达——顺序反过来就走不到等待路径。
    pending = asyncio.create_task(outer.result())
    await asyncio.sleep(0)
    assert not pending.done()

    forwarding = asyncio.create_task(forward_terminal_only())
    message = await asyncio.wait_for(pending, timeout=RESULT_TIMEOUT_S)
    await forwarding

    assert budget["n"] == 1
    assert message.stop_reason == "stop"
    assert outer.closed is True
    assert message.duration_ms is not None
    print(f"\n[转发路径] stop_reason={message.stop_reason} duration_ms={message.duration_ms}")
    print(f"[转发路径] 回答：{visible_text(message)}")
