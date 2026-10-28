"""上下文溢出的识别。

对应上游 ``pi/packages/ai/src/utils/overflow.ts``。它回答 S14 的第二个问题：
**上下文超了这件事，Provider 会怎么告诉你。** 答案至少有三种，缺一种漏一种
都会让"压缩后重试"的恢复路径永远不触发：

1. **显式报错**：大多数 Provider 返回 ``stop_reason="error"`` 加一段可识别的
   错误文本（Anthropic "prompt is too long"、OpenAI "exceeds the context window"、
   HTTP 413……）。识别靠模式表。
2. **静默接受**：个别 Provider（如 z.ai）对超长输入照常返回成功响应。唯一的
   信号是 usage：``input + cache_read`` 超过了上下文窗口。识别必须传
   ``context_window``。
3. **截断式溢出**：个别 Provider（如 Xiaomi MiMo）把超长输入裁到窗口正好塞满，
   返回 ``stop_reason="length"`` 且输出为 0——没有给输出留任何空间。识别同样
   需要 ``context_window``。

模式表必须带**排除表**（:data:`NON_OVERFLOW_PATTERNS`）：Bedrock 把限流格式化成
"Throttling error: Too many tokens..."，字面命中 "too many tokens"，但那是限流，
重试是对的，压缩是错的。
"""

from __future__ import annotations

import re
from typing import Final

from pi_ai.types import AssistantMessage

__all__ = [
    "get_overflow_patterns",
    "is_context_overflow",
    "is_recoverable_length",
]

# 各 Provider 的溢出错误文本样例（逐条对应上游注释）：
#
# - Anthropic: "prompt is too long: 213462 tokens > 200000 maximum"
# - Anthropic: "413 {\"error\":{\"type\":\"request_too_large\",...}}"
# - OpenAI: "Your input exceeds the context window of this model"
# - OpenAI/LiteLLM: "Requested token count exceeds the model's
#   maximum context length of 131072 tokens"
# - OpenAI-compatible: "Input length (265330) exceeds model's maximum context length (262144)."
# - Google: "The input token count (1196265) exceeds the maximum number of tokens allowed (1048575)"
# - xAI: "This model's maximum prompt length is 131072 but the request contains 537812 tokens"
# - Groq: "Please reduce the length of the messages or completion"
# - OpenRouter: "This endpoint's maximum context length is X tokens.
#   However, you requested about Y tokens"
# - OpenRouter/Poolside: "Input length X exceeds the maximum allowed input length of Y tokens."
# - Together AI: "The input (X tokens) is longer than the model's context length (Y tokens)."
# - llama.cpp: "the request exceeds the available context size, try increasing it"
# - LM Studio: "tokens to keep from the initial prompt is greater than the context length"
# - GitHub Copilot: "prompt token count of X exceeds the limit of Y"
# - GitHub Copilot: 'github-copilot API error (413): {"message":"failed to parse request"}'
# - MiniMax: "invalid params, context window exceeds limit"
# - Kimi For Coding: "Your request exceeded model token limit: X (requested: Y)"
# - DS4: "Prompt has X tokens, but the configured context size is Y tokens"
# - Cerebras: "400/413 status code (no body)"
# - Mistral: "Prompt contains X tokens ... too large for model with Y maximum context length"
# - z.ai: {"code":"1261","message":"Prompt too long"}，或静默溢出（usage.input 超窗）
# - Xiaomi MiMo: 截断到窗口正好塞满，返回 length + 输出 0
# - DashScope/Qwen: "Range of input length should be [1, X]"（HTTP 400 invalid_parameter_error）
# - Ollama: 部分部署静默截断，部分返回 "prompt too long; exceeded max context length by X tokens"
_OVERFLOW_PATTERNS: Final[list[re.Pattern[str]]] = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"prompt (?:is )?too long",  # Anthropic 与 z.ai 的 token 溢出
        r"prompt exceeds max length",  # z.ai 国内端点的 token 溢出
        r"request_too_large",  # Anthropic 请求字节超限（HTTP 413）
        r"input is too long for requested model",  # Amazon Bedrock
        r"exceeds the context window",  # OpenAI（Completions 与 Responses）
        # OpenAI 兼容代理（LiteLLM）
        r"exceeds (?:the )?(?:model'?s )?maximum context length"
        r"(?: of [\d,]+ tokens?|\s*\([\d,]+\))",
        r"input token count.*exceeds the maximum",  # Google（Gemini）
        r"maximum prompt length is \d+",  # xAI（Grok）
        r"reduce the length of the messages",  # Groq
        r"maximum context length is \d+ tokens",  # OpenRouter（多数后端）
        r"exceeds (?:the )?maximum allowed input length of [\d,]+ tokens?",  # OpenRouter/Poolside
        # Together AI
        r"input \(\d+ tokens\) is longer than the model'?s context length \(\d+ tokens\)",
        r"exceeds the limit of \d+",  # GitHub Copilot
        r"exceeds the available context size",  # llama.cpp server
        r"greater than the context length",  # LM Studio
        r"context window exceeds limit",  # MiniMax
        r"exceeded model token limit",  # Kimi For Coding
        r"too large for model with \d+ maximum context length",  # Mistral
        # DS4 server
        r"prompt has [\d,]+ tokens?, but the configured context size is [\d,]+ tokens?",
        r"model_context_window_exceeded",  # z.ai 以 finish_reason 形式上报后透传成错误文本
        r"prompt too long; exceeded (?:max )?context length",  # Ollama 显式溢出
        r"range of input length should be",  # DashScope / Qwen Token Plan
        r"context[_ ]length[_ ]exceeded",  # 通用兜底
        r"too many tokens",  # 通用兜底
        r"token limit exceeded",  # 通用兜底
        # HTTP 413 与 Provider、响应体无关，一律是请求体积超限。
        # 只匹配裸 SDK 错误与 formatProviderError 的前缀，不匹配响应体里提到的状态码。
        r"^(?:[\w -]+ API error \(413\):|413(?:\s|:|$))",
    )
]

#: Cerebras 的无响应体错误：``4xx (no body)``，按状态码识别。
_CEREBRAS_BODYLESS_OVERFLOW_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^4(?:00|13)\s*(?:status code)?\s*\(no body\)", re.IGNORECASE
)

#: 已知"不是溢出"的错误：限流、服务过载。命中排除表的错误文本即使同时命中
#: 溢出模式，也不按溢出处理——限流要重试，压缩是错误处置。
_NON_OVERFLOW_PATTERNS: Final[list[re.Pattern[str]]] = [
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # AWS Bedrock（formatBedrockError 的人类可读前缀）
        r"^(Throttling error|Service unavailable):",
        r"rate limit",  # 通用限流
        r"too many requests",  # 通用 HTTP 429 风格
    )
]


def is_context_overflow(message: AssistantMessage, context_window: int | None = None) -> bool:
    """判断一条助手消息是否表示上下文溢出。

    三种情形（详见模块 docstring）：

    1. 显式报错：``stop_reason="error"`` 且错误文本命中溢出模式（先过排除表）；
    2. 静默溢出：``stop_reason="stop"`` 且 ``usage.input + usage.cache_read``
       超过 ``context_window``——需要调用方传窗口大小；
    3. 截断式溢出：``stop_reason="length"``、输出为 0，且输入几乎填满窗口
       （≥ 99%）——同样需要窗口大小。

    :param message: 待判断的助手消息。
    :param context_window: 模型的上下文窗口（token 数）。传 ``None`` 时只做
        显式报错识别，静默与截断两种情形无法判定。
    """
    # 情形 1：错误文本模式。
    if message.stop_reason == "error" and message.error_message:
        error_message = message.error_message
        is_non_overflow = any(pattern.search(error_message) for pattern in _NON_OVERFLOW_PATTERNS)
        if not is_non_overflow:
            if any(pattern.search(error_message) for pattern in _OVERFLOW_PATTERNS):
                return True
            if message.provider == "cerebras" and _CEREBRAS_BODYLESS_OVERFLOW_PATTERN.search(
                error_message
            ):
                return True

    if context_window:
        input_tokens = message.usage.input + message.usage.cache_read
        # 情形 2：静默溢出——响应成功，但用量自己招供了。
        if message.stop_reason == "stop" and input_tokens > context_window:
            return True
        # 情形 3：截断式溢出——输入塞满窗口，没有给输出留空间。
        if (
            message.stop_reason == "length"
            and message.usage.output == 0
            and input_tokens >= context_window * 0.99
        ):
            return True

    return False


def is_recoverable_length(message: AssistantMessage, desired_max_output: int) -> bool:
    """判断一次 ``length`` 停止是否低于调用方或模型期望的输出上限。

    这类响应可能来自上下文挤压或 Provider 端截断，调用方可以借此做**一次**
    有界的"压缩后重试"。``desired_max_output`` 必须是任何基于上下文的钳制
    之前的原始上限，否则钳制造成的短输出会被误判为截断。
    """
    return (
        message.stop_reason == "length"
        and desired_max_output > 0
        and message.usage.output < desired_max_output
    )


def get_overflow_patterns() -> list[re.Pattern[str]]:
    """返回溢出模式表的副本。测试与自定义 Provider 排查用。"""
    return list(_OVERFLOW_PATTERNS)
