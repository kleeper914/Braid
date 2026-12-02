"""``settings.json``：供应商简写、完整目录与 MCP 设置。

断言点对着 :func:`~braid_coding_agent.config.load_config` 的产物：扁平写法与分组写法
生成什么 provider、项目文件如何覆盖字段、凭证落在哪一层，以及错误文案。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from braid_coding_agent.config import AgentConfig, ConfigError, load_config
from braid_coding_agent.credentials import Credentials
from braid_coding_agent.settings import SETTINGS_FILE_NAME

SETTINGS_NAME = SETTINGS_FILE_NAME


def settings(tmp_path: Path) -> Path:
    """全局配置根就是 tmp_path，settings.json 直接落在它下面。"""
    return tmp_path / SETTINGS_NAME


def write_settings(tmp_path: Path, document: dict[str, Any]) -> Path:
    path = settings(tmp_path)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def write_project_settings(tmp_path: Path, document: dict[str, Any]) -> Path:
    path = tmp_path / ".braid" / SETTINGS_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def load(tmp_path: Path) -> AgentConfig:
    return load_config(agent_dir=tmp_path, cwd=str(tmp_path), env={})


def test_flat_settings_creates_custom_provider_and_default(tmp_path: Path) -> None:
    path = write_settings(
        tmp_path,
        {
            "base_url": "https://gateway.example.com/v1",
            "apikey": "sk-flat",
            "model": "flash-1",
        },
    )
    config = load(tmp_path)

    assert config.provider_ids() == ["deepseek", "openai", "custom"]
    assert config.model_specs()[-1] == "custom/flash-1"
    assert config.sources == (str(path),)
    entry = config.provider("custom")
    assert entry is not None
    assert entry.base_url == "https://gateway.example.com/v1"
    assert entry.api_key == "sk-flat"
    assert entry.api == "openai-completions"
    model = config.find("custom", "flash-1")
    assert model is not None
    assert model.context_window == 128_000
    assert model.max_tokens == 16_384


def test_grouped_settings_supports_responses_and_custom_limits(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        {
            "providers": {
                "gateway": {
                    "base_url": "https://gateway.example.com/v1",
                    "apikey": "sk-grouped",
                    "api": "openai-responses",
                    "max_tokens_field": "max_completion_tokens",
                    "context_window": 200000,
                    "max_tokens": 8192,
                    "models": ["flash-1", "pro-1"],
                }
            },
            "default_model": "gateway/flash-1",
        },
    )
    config = load(tmp_path)

    entry = config.provider("gateway")
    assert entry is not None
    assert entry.api == "openai-responses"
    assert entry.max_tokens_field == "max_completion_tokens"
    assert [model.id for model in entry.models] == ["flash-1", "pro-1"]
    assert config.default_model == "gateway/flash-1"
    model = config.find("gateway", "pro-1")
    assert model is not None
    assert model.api == "openai-responses"
    assert model.context_window == 200_000
    assert model.max_tokens == 8192


def test_project_settings_override_fields_from_global(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        {
            "base_url": "https://gateway.example.com/v1",
            "apikey": "sk-flat",
            "model": "flash-1",
        },
    )
    write_project_settings(
        tmp_path,
        {
            "models": {
                "custom/flash-1": {
                    "max_tokens": 4096,
                }
            }
        },
    )
    config = load(tmp_path)

    model = config.find("custom", "flash-1")
    assert model is not None
    assert model.max_tokens == 4096
    assert model.context_window == 128_000
    entry = config.provider("custom")
    assert entry is not None
    assert entry.api_key == "sk-flat"


def test_settings_api_key_is_allowed_on_remote_endpoint(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        {
            "base_url": "https://gateway.example.com/v1",
            "apikey": "sk-remote",
            "model": "flash-1",
        },
    )
    config = load(tmp_path)

    entry = config.provider("custom")
    assert entry is not None
    assert entry.api_key_source is not None
    credentials = Credentials(config, env={}, keychain=_NoKeychain())
    assert credentials.secret("custom") == "sk-remote"
    assert credentials.status("custom").source == "config"
    assert SETTINGS_NAME in credentials.status("custom").detail


def test_project_settings_cannot_hold_a_remote_static_key(tmp_path: Path) -> None:
    write_project_settings(
        tmp_path,
        {
            "providers": {
                "gateway": {
                    "base_url": "https://gateway.example.com/v1",
                    "apikey": "sk-project",
                    "models": ["flash-1"],
                }
            }
        },
    )

    with pytest.raises(ConfigError, match="静态密钥只允许用于本机端点"):
        load(tmp_path)


class _NoKeychain:
    name = "no keychain"
    available = False

    def get(self, provider_id: str) -> str | None:
        return None

    def set(self, provider_id: str, secret: str) -> None:
        raise AssertionError("unexpected write")

    def delete(self, provider_id: str) -> bool:
        return False


def test_invalid_json_reports_path(tmp_path: Path) -> None:
    path = settings(tmp_path)
    path.write_text('{"base_url": "https://x",}', encoding="utf-8")

    with pytest.raises(ConfigError, match=str(path)):
        load(tmp_path)


def test_unknown_field_reports_path_and_field(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        {
            "base_url": "https://gateway.example.com/v1",
            "apikey": "sk-flat",
            "model": "flash-1",
            "api_keys": "typo",
        },
    )

    with pytest.raises(ConfigError) as caught:
        load(tmp_path)
    assert SETTINGS_NAME in str(caught.value)
    assert "api_keys" in str(caught.value)


def test_flat_and_grouped_together_are_rejected(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        {
            "base_url": "https://gateway.example.com/v1",
            "apikey": "sk-flat",
            "model": "flash-1",
            "providers": {
                "other": {
                    "base_url": "https://other.example/v1",
                    "apikey": "sk-other",
                    "models": ["m"],
                }
            },
        },
    )

    with pytest.raises(ConfigError, match="二选一"):
        load(tmp_path)


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        ({"apikey": "k", "model": "m"}, "base_url"),
        ({"base_url": "https://x/v1", "model": "m"}, "api_key"),
        ({"base_url": "https://x/v1", "apikey": "k"}, "model"),
        ({"providers": {"p": {"apikey": "k", "models": ["m"]}}}, "base_url"),
        ({"providers": {"p": {"base_url": "https://x/v1", "models": ["m"]}}}, "api_key"),
        ({"providers": {"p": {"base_url": "https://x/v1", "apikey": "k"}}}, "models"),
    ],
)
def test_required_fields(tmp_path: Path, document: dict[str, Any], expected: str) -> None:
    write_settings(tmp_path, document)

    with pytest.raises(ConfigError, match=expected):
        load(tmp_path)


def test_unknown_api_is_rejected(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        {
            "base_url": "https://gateway.example.com/v1",
            "apikey": "sk-flat",
            "model": "flash-1",
            "api": "gemini-generate",
        },
    )

    with pytest.raises(ConfigError, match="anthropic-messages"):
        load(tmp_path)


def test_anthropic_messages_api_is_accepted(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        {
            "base_url": "https://api.anthropic.com",
            "apikey": "sk-ant",
            "model": "claude-sonnet-4-6",
            "api": "anthropic-messages",
            "cache_breakpoints": ["system", "messages"],
        },
    )
    config = load(tmp_path)

    entry = config.provider("custom")
    assert entry is not None
    assert entry.api == "anthropic-messages"
    assert entry.cache_breakpoints == ("system", "messages")


def test_unknown_cache_anchor_in_settings_is_rejected(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        {
            "base_url": "https://api.anthropic.com",
            "apikey": "sk-ant",
            "model": "claude-sonnet-4-6",
            "api": "anthropic-messages",
            "cache_breakpoints": "system",
        },
    )

    with pytest.raises(ConfigError, match="cache_breakpoints"):
        load(tmp_path)


def test_missing_settings_file_is_fine(tmp_path: Path) -> None:
    assert not settings(tmp_path).exists()
    assert "custom" not in load(tmp_path).provider_ids()


def test_mcp_section_uses_documented_defaults(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        {
            "base_url": "https://gateway.example.com/v1",
            "apikey": "sk-flat",
            "model": "flash-1",
        },
    )

    config = load(tmp_path)

    assert config.mcp.loading == "lazy"
    assert config.mcp.tool_token_budget == 4_000
    assert config.mcp.connect_timeout_s == 15.0
    assert config.mcp.call_timeout_s == 60.0
    assert config.mcp.cache is True


def test_mcp_section_overrides_defaults(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        {
            "base_url": "https://gateway.example.com/v1",
            "apikey": "sk-flat",
            "model": "flash-1",
            "mcp": {
                "loading": "eager",
                "tool_token_budget": 1200,
                "connect_timeout_s": 5,
                "call_timeout_s": 30,
                "cache": False,
            },
        },
    )

    config = load(tmp_path)

    assert config.mcp.loading == "eager"
    assert config.mcp.tool_token_budget == 1200
    assert config.mcp.connect_timeout_s == 5.0
    assert config.mcp.call_timeout_s == 30.0
    assert config.mcp.cache is False


@pytest.mark.parametrize(
    ("settings_body", "expected"),
    [
        ({"loading": "sometimes"}, "loading"),
        ({"tool_token_budget": -1}, "tool_token_budget"),
        ({"connect_timeout_s": 0}, "connect_timeout_s"),
        ({"call_timeout_s": "30"}, "call_timeout_s"),
        ({"cache": "yes"}, "cache"),
        ({"unknown": True}, "unknown"),
    ],
)
def test_invalid_mcp_settings_are_rejected(
    tmp_path: Path, settings_body: dict[str, Any], expected: str
) -> None:
    write_settings(
        tmp_path,
        {
            "base_url": "https://gateway.example.com/v1",
            "apikey": "sk-flat",
            "model": "flash-1",
            "mcp": settings_body,
        },
    )

    with pytest.raises(ConfigError, match=expected):
        load(tmp_path)
