"""契约测试：``overflow`` 的三种溢出识别与排除表。

五组断言，对应 braid-ai 层的识别规则：

1. **显式报错**：各家 Provider 的溢出错误文本都能命中，包括 HTTP 413 与
   Cerebras 的无响应体错误。
2. **排除表优先**：限流文案（哪怕字面含 "too many tokens"）不判溢出。
3. **静默溢出**：``stop`` + ``usage.input + cache_read > context_window``。
4. **截断式溢出**：``length`` + 输出 0 + 输入填满窗口（≥99%）。
5. **可恢复的截断**：``is_recoverable_length`` 的三个条件。

全部离线、纯函数。
"""

from __future__ import annotations

import pytest

from braid_ai import (
    AssistantMessage,
    TextContent,
    Usage,
    is_context_overflow,
    is_recoverable_length,
)

WINDOW = 8_192


def message(
    stop_reason: str,
    error_message: str | None = None,
    *,
    input: int = 0,
    output: int = 0,
    cache_read: int = 0,
    provider: str = "faux",
) -> AssistantMessage:
    return AssistantMessage(
        timestamp=1_760_000_000_000,
        content=[TextContent(text="x" * output)] if output else [],
        api="faux",
        provider=provider,
        model="m",
        stop_reason=stop_reason,  # type: ignore[arg-type]
        error_message=error_message,
        usage=Usage(input=input, output=output, cache_read=cache_read, total_tokens=input + output),
    )


# ---------------------------------------------------------------- 显式报错


@pytest.mark.parametrize(
    "text",
    [
        "prompt is too long: 213462 tokens > 200000 maximum",  # Anthropic
        # Anthropic
        '413 {"error":{"type":"request_too_large","message":"Request exceeds the maximum size"}}',
        "Your input exceeds the context window of this model",  # OpenAI
        # LiteLLM
        "Requested token count exceeds the model's maximum context length of 131072 tokens",
        "Input length (265330) exceeds model's maximum context length (262144).",  # OpenAI 兼容
        # Google
        "The input token count (1196265) exceeds the maximum number of tokens allowed (1048575)",
        # xAI
        "This model's maximum prompt length is 131072 but the request contains 537812 tokens",
        "Please reduce the length of the messages or completion",  # Groq
        # OpenRouter
        "This endpoint's maximum context length is 65536 tokens."
        " However, you requested about 70000 tokens",
        # Poolside
        "Input length 300000 exceeds the maximum allowed input length of 262,144 tokens.",
        # Together AI
        "The input (120000 tokens) is longer than the model's context length (65536 tokens).",
        "the request exceeds the available context size, try increasing it",  # llama.cpp
        "tokens to keep from the initial prompt is greater than the context length",  # LM Studio
        "prompt token count of 90000 exceeds the limit of 8192",  # GitHub Copilot
        "invalid params, context window exceeds limit",  # MiniMax
        "Your request exceeded model token limit: 90000 (requested: 88000)",  # Kimi
        # Mistral
        "Prompt contains 90000 tokens, too large for model with 8192 maximum context length",
        "Prompt has 90,000 tokens, but the configured context size is 81,920 tokens",  # DS4
        "prompt too long; exceeded max context length by 2048 tokens",  # Ollama
        "Range of input length should be [1, 65536]",  # DashScope
        "model_context_window_exceeded",  # z.ai
        "github-copilot API error (413): failed to parse request",  # 前缀形态的 413
        "413: Request Entity Too Large",  # formatProviderError 前缀
    ],
)
def test_explicit_error_texts_are_detected_as_overflow(text: str) -> None:
    assert is_context_overflow(message("error", text))


def test_cerebras_bodyless_status_code_is_detected_only_for_that_provider() -> None:
    cerebras = message("error", "400 (no body)", provider="cerebras")
    assert is_context_overflow(cerebras)
    other = message("error", "400 (no body)", provider="openai")
    assert not is_context_overflow(other)


def test_rate_limit_texts_are_excluded_even_when_they_mention_tokens() -> None:
    # Bedrock 把限流格式化成这样，字面命中 "too many tokens"，但它是限流。
    throttling = message(
        "error", "Throttling error: Too many tokens, please wait before trying again."
    )
    assert not is_context_overflow(throttling)
    rate_limited = message("error", "rate limit exceeded: too many tokens per minute")
    assert not is_context_overflow(rate_limited)


def test_error_without_message_and_non_error_stops_are_not_overflow() -> None:
    assert not is_context_overflow(message("error", None))
    assert not is_context_overflow(message("stop"))
    assert not is_context_overflow(message("aborted"))


# ---------------------------------------------------------------- 静默溢出


def test_silent_overflow_via_usage_exceeding_the_window() -> None:
    assert is_context_overflow(message("stop", input=8_193), WINDOW)
    assert is_context_overflow(message("stop", input=4_000, cache_read=4_500), WINDOW)
    assert not is_context_overflow(message("stop", input=8_000, cache_read=100), WINDOW)


def test_silent_overflow_needs_a_window_and_ignores_aborted() -> None:
    # 没传窗口就无从判断"用量超窗"；aborted 永远不算溢出。
    assert not is_context_overflow(message("stop", input=999_999))
    assert not is_context_overflow(message("aborted", input=999_999), WINDOW)


# ---------------------------------------------------------------- 截断式溢出


def test_length_with_zero_output_and_full_window_is_overflow() -> None:
    filled = message("length", input=WINDOW, output=0)
    assert is_context_overflow(filled, WINDOW)
    almost = message("length", input=int(WINDOW * 0.995), output=0)
    assert is_context_overflow(almost, WINDOW)
    below = message("length", input=WINDOW // 2, output=0)
    assert not is_context_overflow(below, WINDOW)
    # 输出非 0 说明模型至少生成了内容：不算溢出。
    generated = message("length", input=WINDOW, output=10)
    assert not is_context_overflow(generated, WINDOW)


# ---------------------------------------------------------------- 可恢复截断


def test_recoverable_length_requires_length_stop_positive_budget_and_short_output() -> None:
    assert is_recoverable_length(message("length", output=100), 4_096)
    assert not is_recoverable_length(message("stop", output=100), 4_096)
    assert not is_recoverable_length(message("length", output=4_096), 4_096)
    assert not is_recoverable_length(message("length", output=100), 0)
