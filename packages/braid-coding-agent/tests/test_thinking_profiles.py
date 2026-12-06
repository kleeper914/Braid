"""按模型 ID 识别思考档位：厂商、版本前缀与未知模型。"""

from __future__ import annotations

import pytest

from braid_coding_agent.thinking_profiles import find_thinking_profile, normalize_model_id


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("openai/gpt-6.2-sol", "gpt-6-2-sol"),
        ("anthropic/claude-opus-5.5-20251101", "claude-opus-5-5"),
        ("google/gemini-3.6-flash-preview", "gemini-3-6-flash"),
        ("zhipu/GLM-5.3-Flash:0", "glm-5-3-flash"),
    ],
)
def test_normalize_model_id(raw: str, normalized: str) -> None:
    assert normalize_model_id(raw) == normalized


@pytest.mark.parametrize(
    ("model_id", "levels", "default"),
    [
        ("openai/gpt-6.2-sol", ("low", "medium", "high", "xhigh", "max"), "medium"),
        ("openai/gpt-6.1-terra", ("off", "low", "medium", "high", "xhigh", "max"), "medium"),
        ("openai/gpt-6-astra", ("low", "medium", "high", "xhigh", "max"), "high"),
        ("openai/gpt-5.5", ("off", "low", "medium", "high", "xhigh"), "medium"),
        ("anthropic/claude-opus-5.5", ("low", "medium", "high", "xhigh", "max"), "medium"),
        ("anthropic/claude-sonnet-5.1", ("low", "medium", "high", "xhigh", "max"), "high"),
        ("anthropic/claude-haiku-5.5", ("low", "medium", "high", "xhigh", "max"), "medium"),
        ("google/gemini-4-carbon", ("low", "medium", "high"), "medium"),
        ("google/gemini-4-neon", ("low", "medium", "high", "xhigh"), "high"),
        ("google/gemini-3.6-flash", ("minimal", "low", "medium", "high"), "medium"),
        ("google/gemini-3-pro", ("low", "high"), "high"),
        ("deepseek/deepseek-v4.1-flash", ("off", "low", "high", "max"), "high"),
        ("deepseek/deepseek-v4-pro", ("off", "low", "high", "max"), "high"),
        ("zhipu/glm-5.4", ("low", "high", "max"), "max"),
        ("zhipu/glm-5.3-flash", ("low", "high", "max"), "max"),
        ("zhipu/glm-5.2", ("off", "minimal", "low", "medium", "high", "xhigh", "max"), "max"),
        ("minimax/M4", ("low", "medium", "high", "xhigh", "max"), "max"),
        ("minimax/M3.1-Flash", ("low", "medium", "high", "xhigh", "max"), "max"),
        ("tencent/hy4-flash", ("off", "high"), "high"),
        ("tencent/hy3", ("off", "low", "high"), "high"),
        ("alibaba/qwen4-max", ("low", "high", "xhigh"), "high"),
        ("alibaba/qwen3.8-flash", ("off", "low", "medium", "xhigh"), "xhigh"),
        ("alibaba/qwen3.7-max", ("low", "medium", "high", "xhigh", "max"), "high"),
        ("moonshot/kimi-k3.1-pro", ("low", "high", "max"), "max"),
        ("moonshot/kimi-k3", ("low", "high", "max"), "max"),
    ],
)
def test_known_vendor_profiles(
    model_id: str,
    levels: tuple[str, ...],
    default: str,
) -> None:
    profile = find_thinking_profile(model_id)

    assert profile is not None
    assert profile.levels == levels
    assert profile.default_effort == default


@pytest.mark.parametrize(
    "model_id",
    [
        "unknown/model",
        "zhipu/glm-5.1",
        "moonshot/kimi-k2.7-code",
        "moonshot/kimi-k2.6",
    ],
)
def test_unknown_or_unconfirmed_models_have_no_profile(model_id: str) -> None:
    assert find_thinking_profile(model_id) is None
