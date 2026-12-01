"""``~/.braid/settings.json``：最小自定义供应商入口。

断言点对着 :func:`~braid_coding_agent.config.load_config` 的产物：扁平写法与分组写法
生成什么 provider、凭证落在哪一层、与 config.toml 的字段级覆盖、以及错误文案。
进程级行为在 ``tests/cli/test_settings_json_cli.py``。
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from braid_coding_agent.config import AgentConfig, ConfigError, load_config
from braid_coding_agent.credentials import Credentials
from braid_coding_agent.settings import SettingsError, read_settings

SETTINGS_NAME = "settings.json"


def settings(tmp_path: Path) -> Path:
    """全局配置根就是 tmp_path，settings.json 直接落在它下面。"""
    return tmp_path / SETTINGS_NAME


def write_settings(tmp_path: Path, body: str) -> Path:
    path = settings(tmp_path)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")
    return path


def write_toml(tmp_path: Path, body: str) -> Path:
    path = tmp_path / ".braid" / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")
    return path


def load(tmp_path: Path) -> AgentConfig:
    return load_config(agent_dir=tmp_path, cwd=str(tmp_path), env={})


def test_flat_settings_creates_custom_provider_and_default(tmp_path: Path) -> None:
    path = write_settings(
        tmp_path,
        """
        {
          "base_url": "https://gateway.example.com/v1",
          "apikey": "sk-flat",
          "model": "flash-1"
        }
        """,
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
        """
        {
          "providers": {
            "gateway": {
              "base_url": "https://gateway.example.com/v1",
              "apikey": "sk-grouped",
              "api": "openai-responses",
              "max_tokens_field": "max_completion_tokens",
              "context_window": 200000,
              "max_tokens": 8192,
              "models": ["flash-1", "pro-1"]
            }
          },
          "default_model": "gateway/flash-1"
        }
        """,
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


def test_config_toml_overrides_settings_field_by_field(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        """
        {
          "base_url": "https://gateway.example.com/v1",
          "apikey": "sk-flat",
          "model": "flash-1"
        }
        """,
    )
    write_toml(
        tmp_path,
        """
        [models."custom/flash-1"]
        max_tokens = 4096
        """,
    )
    config = load(tmp_path)

    model = config.find("custom", "flash-1")
    assert model is not None
    assert model.max_tokens == 4096  # TOML 改过的字段
    assert model.context_window == 128_000  # settings.json 给的字段保留
    entry = config.provider("custom")
    assert entry is not None
    assert entry.api_key == "sk-flat"


def test_settings_api_key_is_allowed_on_remote_endpoint(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        """
        {
          "base_url": "https://gateway.example.com/v1",
          "apikey": "sk-remote",
          "model": "flash-1"
        }
        """,
    )
    config = load(tmp_path)

    entry = config.provider("custom")
    assert entry is not None
    assert entry.api_key_source == SETTINGS_NAME
    credentials = Credentials(config, env={}, keychain=_NoKeychain())
    assert credentials.secret("custom") == "sk-remote"
    assert credentials.status("custom").source == "config"
    assert SETTINGS_NAME in credentials.status("custom").detail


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
    path = write_settings(tmp_path, '{"base_url": "https://x",}')

    with pytest.raises(ConfigError, match=str(path)):
        load(tmp_path)


def test_unknown_field_reports_path_and_field(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        """
        {
          "base_url": "https://gateway.example.com/v1",
          "apikey": "sk-flat",
          "model": "flash-1",
          "api_keys": "typo"
        }
        """,
    )

    with pytest.raises(ConfigError) as caught:
        load(tmp_path)
    assert SETTINGS_NAME in str(caught.value)
    assert "api_keys" in str(caught.value)


def test_flat_and_grouped_together_are_rejected(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        """
        {
          "base_url": "https://gateway.example.com/v1",
          "apikey": "sk-flat",
          "model": "flash-1",
          "providers": {"other": {"base_url": "https://other.example/v1",
                                  "apikey": "sk-other", "models": ["m"]}}
        }
        """,
    )

    with pytest.raises(ConfigError, match="二选一"):
        load(tmp_path)


@pytest.mark.parametrize(
    "body, expected",
    [
        ('{"apikey": "k", "model": "m"}', "base_url"),
        ('{"base_url": "https://x/v1", "model": "m"}', "apikey"),
        ('{"base_url": "https://x/v1", "apikey": "k"}', "model"),
        ('{"providers": {"p": {"apikey": "k", "models": ["m"]}}}', "base_url"),
        ('{"providers": {"p": {"base_url": "https://x/v1", "models": ["m"]}}}', "apikey"),
        ('{"providers": {"p": {"base_url": "https://x/v1", "apikey": "k"}}}', "models"),
    ],
)
def test_required_fields(tmp_path: Path, body: str, expected: str) -> None:
    write_settings(tmp_path, body)

    with pytest.raises(ConfigError, match=expected):
        load(tmp_path)


def test_unknown_api_is_rejected(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        """
        {
          "base_url": "https://gateway.example.com/v1",
          "apikey": "sk-flat",
          "model": "flash-1",
          "api": "gemini-generate"
        }
        """,
    )

    with pytest.raises(ConfigError, match="anthropic-messages"):
        load(tmp_path)


def test_anthropic_messages_api_is_accepted(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        """
        {
          "base_url": "https://api.anthropic.com",
          "apikey": "sk-ant",
          "model": "claude-sonnet-4-6",
          "api": "anthropic-messages",
          "cache_breakpoints": ["system", "messages"]
        }
        """,
    )
    config = load(tmp_path)

    entry = config.provider("custom")
    assert entry is not None
    assert entry.api == "anthropic-messages"
    assert entry.cache_breakpoints == ("system", "messages")


def test_unknown_cache_anchor_in_settings_is_rejected(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        """
        {
          "base_url": "https://api.anthropic.com",
          "apikey": "sk-ant",
          "model": "claude-sonnet-4-6",
          "api": "anthropic-messages",
          "cache_breakpoints": "system"
        }
        """,
    )

    with pytest.raises(ConfigError, match="cache_breakpoints"):
        load(tmp_path)


def test_missing_settings_file_is_fine(tmp_path: Path) -> None:
    assert not settings(tmp_path).exists()
    assert "custom" not in load(tmp_path).provider_ids()


def test_mcp_section_uses_documented_defaults(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        """
        {
          "base_url": "https://gateway.example.com/v1",
          "apikey": "sk-flat",
          "model": "flash-1"
        }
        """,
    )

    parsed = read_settings(tmp_path)

    assert parsed is not None
    assert parsed.mcp.loading == "lazy"
    assert parsed.mcp.tool_token_budget == 4_000
    assert parsed.mcp.connect_timeout_s == 15.0
    assert parsed.mcp.call_timeout_s == 60.0
    assert parsed.mcp.cache is True


def test_mcp_section_overrides_defaults(tmp_path: Path) -> None:
    write_settings(
        tmp_path,
        """
        {
          "base_url": "https://gateway.example.com/v1",
          "apikey": "sk-flat",
          "model": "flash-1",
          "mcp": {
            "loading": "eager",
            "tool_token_budget": 1200,
            "connect_timeout_s": 5,
            "call_timeout_s": 30,
            "cache": false
          }
        }
        """,
    )

    parsed = read_settings(tmp_path)

    assert parsed is not None
    assert parsed.mcp.loading == "eager"
    assert parsed.mcp.tool_token_budget == 1200
    assert parsed.mcp.connect_timeout_s == 5.0
    assert parsed.mcp.call_timeout_s == 30.0
    assert parsed.mcp.cache is False


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('"loading": "sometimes"', "loading"),
        ('"tool_token_budget": -1', "tool_token_budget"),
        ('"connect_timeout_s": 0', "connect_timeout_s"),
        ('"call_timeout_s": "30"', "call_timeout_s"),
        ('"cache": "yes"', "cache"),
        ('"unknown": true', "unknown"),
    ],
)
def test_invalid_mcp_settings_are_rejected(tmp_path: Path, body: str, expected: str) -> None:
    write_settings(
        tmp_path,
        f"""
        {{
          "base_url": "https://gateway.example.com/v1",
          "apikey": "sk-flat",
          "model": "flash-1",
          "mcp": {{ {body} }}
        }}
        """,
    )

    with pytest.raises(SettingsError, match=expected):
        read_settings(tmp_path)
