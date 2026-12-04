"""按模型 ID 识别思考档位。

端点经常只返回模型清单，不带 ``effort.supported_levels``。这里维护一份本地档案，
按厂商与型号匹配模型 ID，让 ``/effort`` 在没有远端元数据时也能列出正确档位。
未知模型返回 ``None``，不按名称猜测。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from braid_ai.types import ModelThinkingLevel


@dataclass(frozen=True, slots=True)
class ThinkingProfile:
    """一个模型可选的思考档位与默认档位。"""

    levels: tuple[ModelThinkingLevel, ...]
    default_effort: ModelThinkingLevel


_GPT_FULL: tuple[ModelThinkingLevel, ...] = (
    "off",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
_GPT_NO_OFF: tuple[ModelThinkingLevel, ...] = (
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
_GPT_5_5: tuple[ModelThinkingLevel, ...] = ("off", "low", "medium", "high", "xhigh")
_CLAUDE: tuple[ModelThinkingLevel, ...] = ("low", "medium", "high", "xhigh", "max")
_GEMINI_4_BASE: tuple[ModelThinkingLevel, ...] = ("low", "medium", "high")
_GEMINI_4_EXTENDED: tuple[ModelThinkingLevel, ...] = ("low", "medium", "high", "xhigh")
_GEMINI_FLASH: tuple[ModelThinkingLevel, ...] = ("minimal", "low", "medium", "high")
_DEEPSEEK: tuple[ModelThinkingLevel, ...] = ("off", "low", "high", "max")
_GLM_FORCED: tuple[ModelThinkingLevel, ...] = ("low", "high", "max")
_GLM_5_2: tuple[ModelThinkingLevel, ...] = (
    "off",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
_MINIMAX: tuple[ModelThinkingLevel, ...] = ("low", "medium", "high", "xhigh", "max")
_HY4: tuple[ModelThinkingLevel, ...] = ("off", "high")
_HY3: tuple[ModelThinkingLevel, ...] = ("off", "low", "high")
_QWEN4_MAX: tuple[ModelThinkingLevel, ...] = ("low", "high", "xhigh")
_QWEN4: tuple[ModelThinkingLevel, ...] = ("low", "medium", "high", "xhigh")
_QWEN38: tuple[ModelThinkingLevel, ...] = ("off", "low", "medium", "xhigh")
_QWEN37: tuple[ModelThinkingLevel, ...] = ("low", "medium", "high", "xhigh", "max")
_KIMI: tuple[ModelThinkingLevel, ...] = ("low", "high", "max")


_PROFILE_ROWS: tuple[
    tuple[str, tuple[ModelThinkingLevel, ...], ModelThinkingLevel],
    ...,
] = (
    (r"gpt-6-2-(?:sol|astra)", _GPT_NO_OFF, "medium"),
    (r"gpt-6-1-sol", _GPT_NO_OFF, "medium"),
    (r"gpt-6-1-terra", _GPT_FULL, "medium"),
    (r"gpt-6-astra", _GPT_NO_OFF, "high"),
    (r"gpt-6-(?:sol|luna)", _GPT_FULL, "medium"),
    (r"gpt-5-5", _GPT_5_5, "medium"),
    (r"gpt-6(?:-.+)?", _GPT_FULL, "medium"),
    (r"gpt-5(?:-.+)?", _GPT_FULL, "medium"),
    (r"claude-opus-5-5", _CLAUDE, "medium"),
    (r"claude-haiku-5-5", _CLAUDE, "medium"),
    (r"(?:claude-)?(?:fable|mythos|opus|sonnet|haiku)(?:-.+)?", _CLAUDE, "high"),
    (r"gemini-4-(?:carbon|argon)", _GEMINI_4_BASE, "medium"),
    (r"gemini-4-(?:neon|hydrogen)", _GEMINI_4_EXTENDED, "high"),
    (r"gemini-3-8-flash", ("low", "medium", "high"), "medium"),
    (r"gemini-3-6-flash", _GEMINI_FLASH, "medium"),
    (
        r"gemini-3-(?:5|1)-flash-lite",
        _GEMINI_FLASH,
        "minimal",
    ),
    (r"gemini-3-1-flash-lite-image", ("minimal", "high"), "minimal"),
    (r"gemini-3-flash", _GEMINI_FLASH, "high"),
    (r"gemini-3-pro", ("low", "high"), "high"),
    (r"gemini-4(?:-.+)?", _GEMINI_4_EXTENDED, "medium"),
    (r"gemini-3(?:-.+)?", _GEMINI_FLASH, "medium"),
    (r"gemini-2-5(?:-.+)?", _GEMINI_FLASH, "medium"),
    (r"deepseek-flash", _DEEPSEEK, "high"),
    (r"deepseek-v4-pro", _DEEPSEEK, "high"),
    (r"deepseek-v4(?:-1)?-flash", _DEEPSEEK, "high"),
    (r"glm-5-(?:4|3)(?:-flash)?", _GLM_FORCED, "max"),
    (r"glm-5-2", _GLM_5_2, "max"),
    (r"(?:minimax-)?m4", _MINIMAX, "max"),
    (r"(?:minimax-)?m3-1(?:-flash)?", _MINIMAX, "max"),
    (r"(?:hunyuan-)?hy4(?:-flash)?", _HY4, "high"),
    (r"(?:hunyuan-)?hy3(?:-.+)?", _HY3, "high"),
    (r"qwen4-max", _QWEN4_MAX, "high"),
    (r"qwen4(?:-.+)?", _QWEN4, "high"),
    (r"qwen3-8-(?:max|flash)", _QWEN38, "xhigh"),
    (r"qwen3-6-flash", _QWEN38, "xhigh"),
    (r"qwen3-7(?:-.+)?", _QWEN37, "high"),
    (r"(?:kimi-)?k3-1-pro", _KIMI, "max"),
    (r"(?:kimi-)?k3", _KIMI, "max"),
)

_PROFILES: tuple[tuple[re.Pattern[str], ThinkingProfile], ...] = tuple(
    (re.compile(pattern), ThinkingProfile(levels, default))
    for pattern, levels, default in _PROFILE_ROWS
)


def normalize_model_id(model_id: str) -> str:
    """去掉 provider 前缀、日期快照与常见部署后缀，统一成小写连字符形式。"""
    normalized = model_id.strip().lower()
    if "/" in normalized:
        normalized = normalized.rsplit("/", 1)[1]
    normalized = normalized.replace(".", "-").replace("_", "-")
    normalized = re.sub(r":\d+$", "", normalized)
    normalized = re.sub(r"-(?:preview|latest|highspeed|exp)$", "", normalized)
    normalized = re.sub(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})$", "", normalized)
    return normalized


def find_thinking_profile(model_id: str) -> ThinkingProfile | None:
    """返回模型 ID 对应的本地档案；没有核对过的型号返回 ``None``。"""
    normalized = normalize_model_id(model_id)
    for pattern, profile in _PROFILES:
        if pattern.fullmatch(normalized):
            return profile
    return None


__all__ = ["ThinkingProfile", "find_thinking_profile", "normalize_model_id"]
