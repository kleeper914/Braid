"""S14 契约测试：``retry`` 的错误分类、延迟公式与重试循环。

七组断言，对应 PLAN S14 里属于 pi-ai 层的七条规则：

1. **延迟公式**：``base_delay_ms * 2^(attempt-1)``，截断到 ``max_agent_delay_ms``。
2. **可重试错误重试后成功**：两次失败一次成功，调用三次、延迟序列 [2000, 4000]，
   回调按 scheduled → attempt_start → finished(success) 的顺序完整出现。
3. **配额/账单错误快速失败**：只调用一次，即使策略还有大量预算。
4. **取消永不重试**：``aborted`` 响应原样返回；退避中取消返回归一化的
   ``aborted`` 消息（错误文本被清除），``on_retry_finished(success=False)``。
5. **预算耗尽**：返回最后一次错误，``on_retry_finished(success=False, final_error)``。
6. **策略关闭**：``None`` / ``enabled=False`` / ``max_retries=0`` 都等价于直通。
7. **分类正则**：状态码两侧的字母数字断言、非重试限额的优先级、大小写不敏感。

全部离线：``sleep_fn`` 注入假实现，不真实等待。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

import pytest

from pi_ai import (
    DEFAULT_MAX_AGENT_RETRY_DELAY_MS,
    AssistantMessage,
    RetryBackoffCancelled,
    RetryCallbacks,
    RetryPolicy,
    TextContent,
    Usage,
    backoff_sleep,
    is_retryable_assistant_error,
    retry_assistant_call,
    retry_delay_ms,
)
from pi_ai.cancel import CancelToken


def error_message(text: str, timestamp: int = 1_760_000_000_000) -> AssistantMessage:
    return AssistantMessage(
        timestamp=timestamp,
        content=[TextContent(text="")],
        api="faux",
        provider="faux",
        model="faux-1",
        stop_reason="error",
        error_message=text,
    )


def ok_message(text: str = "好了", timestamp: int = 1_760_000_000_001) -> AssistantMessage:
    return AssistantMessage(
        timestamp=timestamp,
        content=[TextContent(text=text)],
        api="faux",
        provider="faux",
        model="faux-1",
        stop_reason="stop",
    )


def aborted_message(timestamp: int = 1_760_000_000_002) -> AssistantMessage:
    return AssistantMessage(
        timestamp=timestamp,
        content=[],
        api="faux",
        provider="faux",
        model="faux-1",
        stop_reason="aborted",
    )


def scripted_produce(
    responses: Sequence[AssistantMessage],
) -> tuple[object, list[int]]:
    """按脚本依次返回响应的 produce，记录每次调用序号。"""
    calls: list[int] = []
    iterator = iter(responses)

    async def produce() -> AssistantMessage:
        calls.append(len(calls) + 1)
        return next(iterator)

    return produce, calls


class FakeSleep:
    """记录延迟序列的假睡眠；可选地让它抛取消。"""

    def __init__(self) -> None:
        self.delays: list[int] = []
        self.tokens: list[CancelToken | None] = []
        self.cancel_on_call: int | None = None

    async def __call__(self, delay_ms: int, token: CancelToken | None) -> None:
        self.delays.append(delay_ms)
        self.tokens.append(token)
        if self.cancel_on_call is not None and len(self.delays) == self.cancel_on_call:
            assert token is not None
            token.cancel("user")
            raise RetryBackoffCancelled()


def record_finished(
    finished: list[tuple[bool, int, str | None]],
) -> Callable[[bool, int, str | None], None]:
    """``on_retry_finished`` 的收集器，供多处测试复用。"""
    return lambda success, attempt, final_error: finished.append((success, attempt, final_error))


# ---------------------------------------------------------------- 延迟公式


def test_delay_doubles_per_attempt_and_caps_at_limit() -> None:
    policy = RetryPolicy(base_delay_ms=2000)
    assert retry_delay_ms(policy, 1) == 2000
    assert retry_delay_ms(policy, 2) == 4000
    assert retry_delay_ms(policy, 3) == 8000
    # 上限缺省 60 秒：第 30 次的指数早已爆表，被截断到上限。
    assert retry_delay_ms(policy, 30) == DEFAULT_MAX_AGENT_RETRY_DELAY_MS


def test_delay_respects_explicit_cap_and_first_attempt_is_not_reduced() -> None:
    policy = RetryPolicy(base_delay_ms=5000, max_agent_delay_ms=7000)
    assert retry_delay_ms(policy, 1) == 5000
    assert retry_delay_ms(policy, 2) == 7000


def test_extreme_attempt_does_not_hang_the_exponentiation() -> None:
    # 指数先钳制再求幂：attempt=10000 也要立刻算完，并被上限截断。
    policy = RetryPolicy(base_delay_ms=2_000_000)
    assert retry_delay_ms(policy, 10_000) == DEFAULT_MAX_AGENT_RETRY_DELAY_MS
    cap = 10**12
    huge = RetryPolicy(base_delay_ms=2_000_000, max_agent_delay_ms=cap)
    assert retry_delay_ms(huge, 10_000) == cap


# ---------------------------------------------------------------- 重试循环


async def test_retryable_error_succeeds_on_third_call_with_backoff_sequence() -> None:
    produce, calls = scripted_produce(
        [
            error_message("503 Service Unavailable"),
            error_message("429 too many requests"),
            ok_message(),
        ]
    )
    sleep = FakeSleep()
    scheduled: list[tuple[int, int, int, str]] = []
    starts: list[int] = []
    finished: list[tuple[bool, int, str | None]] = []
    callbacks = RetryCallbacks(
        on_retry_scheduled=lambda attempt, max_attempts, delay_ms, error: (
            scheduled.append((attempt, max_attempts, delay_ms, error)) or None
        ),
        on_retry_attempt_start=lambda: starts.append(len(starts) + 1) or None,
        on_retry_finished=lambda success, attempt, final_error: (
            finished.append((success, attempt, final_error)) or None
        ),
    )

    result = await retry_assistant_call(
        produce,  # type: ignore[arg-type]
        RetryPolicy(max_retries=3, base_delay_ms=2000),
        None,
        callbacks,
        sleep_fn=sleep,
    )

    assert calls == [1, 2, 3]
    assert sleep.delays == [2000, 4000]
    assert [(a, m, d) for a, m, d, _ in scheduled] == [(1, 3, 2000), (2, 3, 4000)]
    assert scheduled[0][3] == "503 Service Unavailable"
    assert starts == [1, 2]
    assert result.stop_reason == "stop"
    assert finished == [(True, 2, None)]


async def test_quota_error_fails_fast_without_retry() -> None:
    produce, calls = scripted_produce(
        [error_message("Error: insufficient_quota, please check billing")]
    )
    sleep = FakeSleep()
    finished: list[tuple[bool, int, str | None]] = []

    result = await retry_assistant_call(
        produce,  # type: ignore[arg-type]
        RetryPolicy(max_retries=5),
        None,
        RetryCallbacks(on_retry_finished=record_finished(finished)),
        sleep_fn=sleep,
    )

    assert calls == [1]
    assert sleep.delays == []
    assert result.stop_reason == "error"
    # 从未排定过重试就没有"重试序列结束"可言：finished 不发（与上游一致）。
    assert finished == []


async def test_exhausted_budget_returns_the_last_error() -> None:
    produce, calls = scripted_produce([error_message("503 overloaded")] * 3)
    sleep = FakeSleep()
    finished: list[tuple[bool, int, str | None]] = []

    result = await retry_assistant_call(
        produce,  # type: ignore[arg-type]
        RetryPolicy(max_retries=2, base_delay_ms=100),
        None,
        RetryCallbacks(on_retry_finished=record_finished(finished)),
        sleep_fn=sleep,
    )

    assert calls == [1, 2, 3]
    assert sleep.delays == [100, 200]
    assert result.stop_reason == "error"
    assert result.error_message == "503 overloaded"
    assert finished == [(False, 2, "503 overloaded")]


async def test_aborted_response_is_never_retried() -> None:
    produce, calls = scripted_produce([aborted_message(), ok_message()])
    sleep = FakeSleep()

    result = await retry_assistant_call(
        produce,  # type: ignore[arg-type]
        RetryPolicy(max_retries=3),
        None,
        sleep_fn=sleep,
    )

    assert calls == [1]
    assert result.stop_reason == "aborted"
    assert sleep.delays == []


async def test_cancel_during_backoff_normalizes_to_aborted() -> None:
    produce, calls = scripted_produce([error_message("503 overloaded"), ok_message()])
    sleep = FakeSleep()
    sleep.cancel_on_call = 1
    finished: list[tuple[bool, int, str | None]] = []

    result = await retry_assistant_call(
        produce,  # type: ignore[arg-type]
        RetryPolicy(max_retries=3),
        CancelToken(),
        RetryCallbacks(on_retry_finished=record_finished(finished)),
        sleep_fn=sleep,
    )

    assert calls == [1]
    assert result.stop_reason == "aborted"
    assert result.error_message is None, "取消终态不携带错误文本"
    assert finished == [(False, 1, "503 overloaded")]


async def test_disabled_policy_and_zero_budget_are_pass_through() -> None:
    for policy in (None, RetryPolicy(enabled=False, max_retries=5), RetryPolicy(max_retries=0)):
        produce, calls = scripted_produce([error_message("503 overloaded")])
        result = await retry_assistant_call(
            produce,  # type: ignore[arg-type]
            policy,
            None,
            sleep_fn=FakeSleep(),
        )
        assert calls == [1]
        assert result.stop_reason == "error"


async def test_backoff_sleep_raises_immediately_when_token_already_cancelled() -> None:
    token = CancelToken()
    token.cancel("user")
    with pytest.raises(RetryBackoffCancelled):
        await backoff_sleep(10_000, token)


async def test_backoff_sleep_completes_when_not_cancelled() -> None:
    # 1ms 的真实等待：证明未取消时正常返回而不是永远挂起。
    await backoff_sleep(1, None)


# ---------------------------------------------------------------- 分类正则


@pytest.mark.parametrize(
    "text",
    [
        "529 overloaded",
        "HTTP 429 Too Many Requests",
        "Error 500: Internal Server Error",
        "502 Bad Gateway",
        "503 Service Unavailable",
        "The service is temporarily unavailable",
        "connection refused",
        "socket hang up",
        "Request timed out",
        "fetch failed",
        "getaddrinfo ENOTFOUND api.example.com",
        "stream ended before message_stop",
        "Provider returned error",
        "ResourceExhausted",
        "you can retry your request",
    ],
)
def test_transient_error_texts_are_retryable(text: str) -> None:
    assert is_retryable_assistant_error(error_message(text))


@pytest.mark.parametrize(
    "text",
    [
        "insufficient_quota: you have exceeded your billing cycle",
        "402 quota exceeded for this month",
        "GoUsageLimitError: monthly usage limit reached",
        "out of budget",
        "Authentication Fails (no such user)",
        "Invalid API key provided",
        "Unprocessable Entity",
        "",
    ],
)
def test_permanent_error_texts_are_not_retryable(text: str) -> None:
    assert not is_retryable_assistant_error(error_message(text))


def test_status_codes_do_not_match_inside_longer_numbers() -> None:
    # 请求 id 里的 "429" 不能触发重试（上游 #11057）。
    assert not is_retryable_assistant_error(error_message("request id 123429abcdef failed"))
    assert not is_retryable_assistant_error(error_message("bytes 4290 of 8000 received"))


def test_limit_patterns_win_over_transient_patterns() -> None:
    # 订阅限额常伪装成 429：限额模式必须优先。
    message = error_message("429 GoUsageLimitError: Monthly usage limit reached")
    assert not is_retryable_assistant_error(message)


def test_classification_requires_an_error_stop_reason() -> None:
    assert not is_retryable_assistant_error(ok_message())
    aborted = aborted_message()
    aborted.error_message = "503 overloaded"
    assert not is_retryable_assistant_error(aborted)


def test_usage_helper_is_not_required_for_classification() -> None:
    # 分类只看错误文本：用量全零的合成消息同样可以判断。
    message = AssistantMessage(
        timestamp=0,
        content=[],
        api="faux",
        provider="faux",
        model="faux-1",
        stop_reason="error",
        error_message="502 bad gateway",
        usage=Usage(),
    )
    assert is_retryable_assistant_error(message)
