"""真实端点实测：``retry``/``overflow`` 的错误分类与溢出识别（DeepSeek）。

这是会花真钱的测试，默认被 ``-m "not network"`` 排除。运行方式：

```bash
uv run --no-sync --env-file .env pytest \
    packages/pi-coding-agent/tests/session/test_retry_live.py -m network -q -s
```

**请求预算：3 次**（由 :class:`RequestBudget` 在代码里强制执行，超了立刻失败）。

离线测试已经用 faux 覆盖了重试与溢出恢复的全部分支；这里要证明的是三件只有
真端点才能证明的事：

1. **成功请求不会误触发重试**：重试策略开启时，正常回答零重试事件、
   ``agent_end.willRetry=False``——分类器没有把成功路径当故障。
2. **真实认证错误被分类为不可重试**：用一把故意错误的 Key 打真端点，服务端
   返回 401 错误文本，:func:`is_retryable_assistant_error` 对**真实错误文本**
   判定不可重试，重试策略开启的会话快速失败（只发一次请求）。
3. **真实截断式溢出被识别**：发送远超模型上下文窗口的输入。实测发现 DeepSeek
   **静默截断**超长输入（对应上游 overflow.ts 文档的 "Unreliable detection" 一档），
   不返回任何溢出错误。输出预算压到 1 个 token 后，服务端必然以
   ``stop_reason="length"`` 截停（输出写满预算）：:func:`is_recoverable_length`
   对这条**真实消息**判定为可恢复截断，恢复钩子被调用
   （钩子返回 False → 不重试，原始消息保留为终态）。

注意：真实的瞬时错误（503/429）无法在测试里确定性制造，重试**成功路径**的
退避行为由离线测试覆盖；这里验证的是端点的"判定边界"。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from collections.abc import Callable

import pytest

from pi_agent import Agent
from pi_ai import (
    AssistantMessage,
    Model,
    ModelCost,
    Models,
    OpenAICompatConfig,
    OpenAICompatProvider,
    RetryPolicy,
    SimpleStreamOptions,
    StreamOptions,
    TranscriptContext,
    is_recoverable_length,
    is_retryable_assistant_error,
)
from pi_ai.event_stream import AssistantMessageEventStream
from pi_coding_agent.messages import convert_to_llm
from pi_coding_agent.session import (
    AgentEndWithRetryEvent,
    AgentSession,
    AutoRetryEndEvent,
    AutoRetryStartEvent,
    OverflowRecoveryRequest,
    PromptBuilder,
    SessionManager,
    SessionMessageEntry,
)

pytestmark = pytest.mark.network

BASE_URL = "https://api.deepseek.com/v1"
API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL_ID = "deepseek-chat"

#: 三次请求的上限。超过说明测试写错了（例如重试意外触发）。
REQUEST_BUDGET = 3

#: 截断测试的输入规模：重复 18750 次 ≈ 82.5 万字符。实测（DeepSeek 分词器对重复
#: 英文约 5.5 字符/token）折合约 15 万 tokens，超过 128k 窗口，服务端静默截断。
OVERFLOW_REPEATS = 18_750

MAX_TOKENS = 64

#: 截断测试的输出预算：压到 1 个 token，让服务端**必然**以 ``length`` 截停
#: （输出写满预算），使该项实测的结果确定。
TRUNCATION_MAX_TOKENS = 1


class RequestBudget:
    """模型请求计数器：到上限就抛错，避免"测试写错→烧掉几十次请求"。"""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self.used = 0

    def charge(self) -> None:
        self.used += 1
        if self.used > self._limit:
            raise RuntimeError(f"实测请求数超过预算 {self._limit} 次，测试中止")


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


def chat_model() -> Model:
    return Model(
        id=MODEL_ID,
        name="DeepSeek Chat",
        api="openai-completions",
        provider="deepseek",
        base_url=BASE_URL,
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=8_192,
    )


def live_models(api_key: str) -> tuple[Models, RequestBudget]:
    """真实 Provider + 请求预算计数。``api_key`` 传错值即可制造真实 401。"""
    provider = OpenAICompatProvider(
        OpenAICompatConfig(base_url=BASE_URL, api_key=api_key),
        provider_id="deepseek",
        models=(chat_model(),),
    )
    models = Models()
    models.set_provider(provider)
    return models, RequestBudget(REQUEST_BUDGET)


def stream_fn_with_budget(
    models: Models, budget: RequestBudget
) -> Callable[[Model, TranscriptContext, StreamOptions | None], AssistantMessageEventStream]:
    def stream_fn(
        model: Model, context: TranscriptContext, options: StreamOptions | None
    ) -> AssistantMessageEventStream:
        budget.charge()
        return models.stream(model, context, options)

    return stream_fn


def build_session(
    models: Models,
    budget: RequestBudget,
    workspace: str,
    *,
    events: list[object],
    hooks: list[OverflowRecoveryRequest],
    max_tokens: int = MAX_TOKENS,
) -> AgentSession:
    """带重试策略与溢出恢复钩子的会话；观察记录通过可变列表带出。"""

    async def recovery(request: OverflowRecoveryRequest) -> bool:
        hooks.append(request)
        return False  # 没有压缩实现：识别到溢出后不重试

    builder = PromptBuilder(
        cwd=workspace,
        tools=[],
        tool_snippets={},
        tool_guidelines={},
        append_system_prompt="用中文回答，一次只说一句话。",
    )
    agent = Agent(
        stream_fn=stream_fn_with_budget(models, budget),  # type: ignore[arg-type]
        model=models.get_model("deepseek", MODEL_ID),  # type: ignore[arg-type]
        convert_to_llm=convert_to_llm,
        stream_options=SimpleStreamOptions(max_tokens=max_tokens, temperature=0.0),
    )
    session = AgentSession(
        agent=agent,
        session=SessionManager.create(workspace),
        models=models,
        prompt_builder=builder,
        retry_policy=RetryPolicy(max_retries=3, base_delay_ms=1_000),
        overflow_recovery=recovery,
    )

    def record(event: object) -> None:
        events.append(event)

    session.subscribe(record)
    return session


def last_assistant(session: AgentSession) -> AssistantMessage:
    """从**原始历史**里找最后一条助手消息。

    恢复钩子被调用后，失败/截断的尝试已从模型投影里省略（S14 契约），
    投影里可能只剩系统与用户消息；原始历史永远保留它。
    """
    for entry in reversed(session.session.get_entries()):
        if isinstance(entry, SessionMessageEntry) and isinstance(entry.message, AssistantMessage):
            return entry.message
    raise AssertionError("原始历史里没有助手消息")


async def test_live_success_never_triggers_a_retry() -> None:
    require_key()
    models, budget = live_models(os.environ[API_KEY_ENV])
    events: list[object] = []
    hooks: list[OverflowRecoveryRequest] = []

    with tempfile.TemporaryDirectory() as tmp:
        async with asyncio.timeout(120):
            session = build_session(models, budget, tmp, events=events, hooks=hooks)
            await session.prompt("用一句话说明什么是重试。")

    answer = last_assistant(session)
    assert answer.stop_reason == "stop"
    retry_events = [
        event for event in events if isinstance(event, (AutoRetryStartEvent, AutoRetryEndEvent))
    ]
    assert retry_events == [], "成功请求不应触发任何重试"
    end_events = [event for event in events if isinstance(event, AgentEndWithRetryEvent)]
    assert [event.will_retry for event in end_events] == [False]
    assert hooks == []
    assert budget.used == 1
    print(f"\n[live] 回答：{answer.content[0].text!r}")  # type: ignore[union-attr]
    print(f"[live] usage: input={answer.usage.input} output={answer.usage.output}")


async def test_live_auth_error_is_non_retryable_and_fails_fast() -> None:
    require_key()
    # 故意错误的 Key：真实端点的 401 错误文本进入分类器。
    models, budget = live_models("sk-invalid-key-for-retry-classification-test")
    events: list[object] = []
    hooks: list[OverflowRecoveryRequest] = []

    with tempfile.TemporaryDirectory() as tmp:
        async with asyncio.timeout(120):
            session = build_session(models, budget, tmp, events=events, hooks=hooks)
            await session.prompt("在吗")

    answer = last_assistant(session)
    assert answer.stop_reason == "error"
    assert answer.error_message is not None
    assert "401" in answer.error_message, f"期望真实 401 文本，实际：{answer.error_message!r}"
    # 真实错误文本的分类结论：不可重试。
    assert not is_retryable_assistant_error(answer)
    # 重试策略开启，但一次请求就终态：分类器拦住了它。
    starts = [event for event in events if isinstance(event, AutoRetryStartEvent)]
    assert starts == []
    assert hooks == []
    assert budget.used == 1
    print(f"\n[live] 真实 401 错误文本：{answer.error_message!r}")


async def test_live_truncating_endpoint_triggers_length_recovery() -> None:
    require_key()
    models, budget = live_models(os.environ[API_KEY_ENV])
    events: list[object] = []
    hooks: list[OverflowRecoveryRequest] = []

    with tempfile.TemporaryDirectory() as tmp:
        async with asyncio.timeout(300):
            session = build_session(
                models, budget, tmp, events=events, hooks=hooks, max_tokens=TRUNCATION_MAX_TOKENS
            )
            filler = "Agent harness retry overflow test sentence. " * OVERFLOW_REPEATS
            await session.prompt(filler)

    answer = last_assistant(session)
    # DeepSeek 不报溢出错误：超长输入被静默截断，输出被 max_tokens 截停。
    assert answer.stop_reason == "length"
    assert answer.error_message is None
    # 真实消息的分类结论：输出低于期望上限，属于可恢复的截断。
    assert is_recoverable_length(answer, 8_192)
    assert not is_retryable_assistant_error(answer)
    # 恢复钩子被调用一次；钩子返回 False → 不重试，原始消息保留。
    assert [(h.kind, h.will_retry) for h in hooks] == [("truncated_length", True)]
    starts = [event for event in events if isinstance(event, AutoRetryStartEvent)]
    assert starts == []
    assert budget.used == 1
    usage = answer.usage
    print(f"\n[live] usage: input={usage.input} output={usage.output} total={usage.total_tokens}")
    print(f"[live] 截断后的输出头部：{answer.content[0].text[:80]!r}")  # type: ignore[union-attr]
