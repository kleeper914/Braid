"""S14 离线演示：自动重试与溢出恢复。

    uv run python examples/s14_retry.py

不联网、不需要 API Key：Faux Provider（脚本化响应）+ FakeClock + 注入的假退避睡眠。

演示四件事：

1. **瞬时错误自动重试**：第一次请求 503，按指数退避重发后成功。打印
   ``auto_retry_start``/``auto_retry_end`` 事件、每次退避的毫秒数，以及
   "失败尝试留在原始历史、离开模型投影"的对照。
2. **配额错误快速失败**：``insufficient_quota`` 一次请求直接终态，零重试。
3. **退避中取消**：退避等待里取消，得到 ``auto_retry_end(success=False)``，
   序列以 "Retry cancelled" 收尾，没有第二次请求。
4. **溢出恢复钩子**：识别显式溢出错误 → 调一次恢复钩子（S15 的压缩将接住它）
   → 续跑被打断的回合。
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Callable
from pathlib import Path

from pi_agent import Agent
from pi_ai import (
    AssistantMessage,
    CancelToken,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    RetryBackoffCancelled,
    RetryPolicy,
    faux_message,
)
from pi_coding_agent.messages import convert_to_llm
from pi_coding_agent.session import (
    AgentEndWithRetryEvent,
    AgentSession,
    AutoRetryEndEvent,
    AutoRetryStartEvent,
    OverflowRecoveryRequest,
    PromptBuilder,
    SessionManager,
)

T0 = 1_760_000_000_000


def build_session(
    session_dir: Path,
    responses: list[AssistantMessage],
    *,
    retry_policy: RetryPolicy | None,
    recovery: Callable[[OverflowRecoveryRequest], bool] | None = None,
    context_window: int = 128_000,
    events: list[object],
    delays: list[int],
    cancel_during_backoff: asyncio.Event | None = None,
) -> AgentSession:
    """装配一个带策略的会话；观察记录通过可变列表带出来。"""
    clock = FakeClock(now=T0, monotonic=0)
    model = Model(
        id="faux-1",
        name="faux-1",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=context_window,
        max_tokens=4_096,
    )
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(model,))
    faux.set_responses(responses)
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.create("/proj", str(session_dir), clock=clock)
    builder = PromptBuilder(
        cwd="/proj", tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
    )
    agent = Agent(
        stream_fn=models.stream,
        model=model,
        clock=clock,
        convert_to_llm=convert_to_llm,
    )

    async def sleep_fn(delay_ms: int, token: CancelToken | None) -> None:
        delays.append(delay_ms)
        print(f"    [退避] 等待 {delay_ms}ms")
        if cancel_during_backoff is not None:
            cancel_during_backoff.set()
            if token is not None:
                while not token.cancelled:
                    await asyncio.sleep(0)
            raise RetryBackoffCancelled()

    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        retry_policy=retry_policy,
        overflow_recovery=recovery,
        retry_sleep=sleep_fn,
    )

    def record(event: object) -> None:
        if isinstance(event, (AutoRetryStartEvent, AutoRetryEndEvent, AgentEndWithRetryEvent)):
            events.append(event)

    session.subscribe(record)
    return session


def roles(messages: list[object]) -> list[str]:
    return [getattr(message, "role", "?") for message in messages]


async def demo_retry_and_success(tmp: str) -> None:
    print("\n=== 1. 瞬时错误自动重试（503 → 成功） ===")
    policy = RetryPolicy(max_retries=3, base_delay_ms=2_000)
    events: list[object] = []
    delays: list[int] = []
    with tempfile.TemporaryDirectory() as sessions:
        session = build_session(
            Path(sessions),
            [
                faux_message("", stop_reason="error", error_message="503 Service Unavailable"),
                faux_message("重试之后的一次性回答"),
            ],
            retry_policy=policy,
            events=events,
            delays=delays,
        )
        await session.prompt("在吗")

    for event in events:
        if isinstance(event, AutoRetryStartEvent):
            print(
                f"  auto_retry_start: attempt={event.attempt}"
                f" delay={event.delay_ms}ms error={event.error_message!r}"
            )
        elif isinstance(event, AutoRetryEndEvent):
            print(f"  auto_retry_end: success={event.success} attempt={event.attempt}")
        elif isinstance(event, AgentEndWithRetryEvent):
            print(f"  agent_end: willRetry={event.will_retry}")
    final = session.agent.state.messages[-1]
    print(f"  退避延迟序列：{delays}（公式 base*2^(n-1)）")
    print(f"  最终转录角色：{roles(session.agent.state.messages)}（失败尝试已离开投影）")
    print(f"  最终回答：{getattr(final, 'content', [None])[0].text!r}")


async def demo_quota_fails_fast(tmp: str) -> None:
    print("\n=== 2. 配额错误快速失败（零重试） ===")
    events: list[object] = []
    delays: list[int] = []
    with tempfile.TemporaryDirectory() as sessions:
        session = build_session(
            Path(sessions),
            [faux_message("", stop_reason="error", error_message="insufficient_quota: 请检查账单")],
            retry_policy=RetryPolicy(max_retries=5, base_delay_ms=2_000),
            events=events,
            delays=delays,
        )
        await session.prompt("在吗")
    retry_events = [e for e in events if isinstance(e, (AutoRetryStartEvent, AutoRetryEndEvent))]
    print(f"  重试事件数：{len(retry_events)}，退避次数：{len(delays)}")
    last = session.agent.state.messages[-1]
    print(f"  终态：stop_reason={last.stop_reason!r} error={last.error_message!r}")  # type: ignore[union-attr]


async def demo_cancel_during_backoff(tmp: str) -> None:
    print("\n=== 3. 退避中取消 ===")
    events: list[object] = []
    delays: list[int] = []
    cancel_gate = asyncio.Event()
    with tempfile.TemporaryDirectory() as sessions:
        session = build_session(
            Path(sessions),
            [
                faux_message("", stop_reason="error", error_message="503 overloaded"),
                faux_message("不该被用到"),
            ],
            retry_policy=RetryPolicy(max_retries=3, base_delay_ms=60_000),
            events=events,
            delays=delays,
            cancel_during_backoff=cancel_gate,
        )
        prompt_task = asyncio.create_task(session.prompt("在吗"))
        await cancel_gate.wait()
        await asyncio.sleep(0)
        await session.abort()
        await prompt_task
    for event in events:
        if isinstance(event, AutoRetryEndEvent):
            print(
                f"  auto_retry_end: success={event.success} attempt={event.attempt}"
                f" finalError={event.final_error!r}"
            )
    assistants = [m for m in session.agent.state.messages if getattr(m, "role", "") == "assistant"]
    print(f"  投影里的助手消息：{len(assistants)}（失败的尝试已因重试被省略，原始历史仍保留）")


async def demo_overflow_recovery(tmp: str) -> None:
    print("\n=== 4. 溢出恢复钩子 ===")
    events: list[object] = []
    delays: list[int] = []

    def recovery(request: OverflowRecoveryRequest) -> bool:
        print(
            f"  [恢复钩子] kind={request.kind} will_retry={request.will_retry}"
            f" error={request.message.error_message!r}"
        )
        print("  [恢复钩子] 这里在 S15 会执行真正的压缩；演示里直接返回成功")
        return True

    with tempfile.TemporaryDirectory() as sessions:
        session = build_session(
            Path(sessions),
            [
                faux_message(
                    "",
                    stop_reason="error",
                    error_message="prompt is too long: 90000 tokens > 8192 maximum",
                ),
                faux_message("压缩之后成功回答"),
            ],
            retry_policy=RetryPolicy(max_retries=3, base_delay_ms=2_000),
            recovery=recovery,
            events=events,
            delays=delays,
        )
        await session.prompt("在吗")
    final = session.agent.state.messages[-1]
    print(f"  最终转录角色：{roles(session.agent.state.messages)}")
    print(f"  最终回答：{getattr(final, 'content', [None])[0].text!r}")


async def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        await demo_retry_and_success(tmp)
        await demo_quota_fails_fast(tmp)
        await demo_cancel_during_backoff(tmp)
        await demo_overflow_recovery(tmp)
    print("\n完成：以上全部离线运行，没有发出任何网络请求。")


if __name__ == "__main__":
    asyncio.run(main())
