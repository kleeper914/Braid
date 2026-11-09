"""``[retry]``：产品装配的重试设置（纯数据层）。

默认值、两份 TOML 的逐字段合并、非法字段的报错路径、端点刷新后的保留，
以及命令行参数压过配置的优先级都在这里钉住。进程级行为见
``tests/cli/test_auto_retry.py``；真实端点实测见 ``tests/cli/test_auto_retry_live.py``。
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

import pytest

from braid_coding_agent.cli import _resolve_retry_policy, parse_args
from braid_coding_agent.config import (
    CONFIG_FILE_NAME,
    ConfigError,
    ModelCatalog,
    RetrySettings,
    load_model_catalog,
)
from braid_coding_agent.discovery import CACHE_VERSION, merge_cached


def write(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")
    return path


def load(tmp_path: Path) -> ModelCatalog:
    return load_model_catalog(agent_dir=tmp_path / "agent", cwd=str(tmp_path))


def test_defaults_match_the_upstream_settings(tmp_path: Path) -> None:
    """没有配置文件时，产品设置逐项等于 ``SETTINGS_DEFAULTS.retry``。"""
    catalog = load(tmp_path)

    assert catalog.retry == RetrySettings(
        enabled=True, max_retries=3, base_delay_ms=2000, max_agent_delay_ms=60_000
    )


def test_two_config_files_merge_field_by_field(tmp_path: Path) -> None:
    write(
        tmp_path / "agent" / CONFIG_FILE_NAME,
        """
        [retry]
        enabled = false
        max_retries = 5
        base_delay_ms = 7
        max_agent_delay_ms = 9000
        """,
    )
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        """
        [retry]
        enabled = true
        max_retries = 2
        """,
    )

    catalog = load(tmp_path)

    assert catalog.retry == RetrySettings(
        enabled=True, max_retries=2, base_delay_ms=7, max_agent_delay_ms=9000
    )


def test_zero_is_legal_for_retries_and_base_delay(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        """
        [retry]
        max_retries = 0
        base_delay_ms = 0
        """,
    )

    catalog = load(tmp_path)

    assert catalog.retry.max_retries == 0
    assert catalog.retry.base_delay_ms == 0


def test_retry_section_must_be_a_table(tmp_path: Path) -> None:
    write(tmp_path / ".braid" / CONFIG_FILE_NAME, 'retry = "on"\n')

    with pytest.raises(ConfigError, match="retry 必须是一个表"):
        load(tmp_path)


def test_unknown_retry_field_names_the_file(tmp_path: Path) -> None:
    write(tmp_path / ".braid" / CONFIG_FILE_NAME, "[retry]\nretries = 9\n")

    with pytest.raises(ConfigError, match="retry 里的未知字段 retries"):
        load(tmp_path)


@pytest.mark.parametrize("value", ['"yes"', "1", "[]"])
def test_enabled_must_be_boolean(tmp_path: Path, value: str) -> None:
    write(tmp_path / ".braid" / CONFIG_FILE_NAME, f"[retry]\nenabled = {value}\n")

    with pytest.raises(ConfigError, match=r"retry\.enabled: 必须是 true 或 false"):
        load(tmp_path)


@pytest.mark.parametrize("field", ["max_retries", "base_delay_ms"])
def test_negative_retry_values_are_rejected(tmp_path: Path, field: str) -> None:
    write(tmp_path / ".braid" / CONFIG_FILE_NAME, f"[retry]\n{field} = -1\n")

    with pytest.raises(ConfigError, match=rf"retry\.{field}: 必须是非负整数"):
        load(tmp_path)


@pytest.mark.parametrize("value", ["true", "1.5", '"3"'])
def test_numeric_fields_reject_non_integers(tmp_path: Path, value: str) -> None:
    write(tmp_path / ".braid" / CONFIG_FILE_NAME, f"[retry]\nmax_retries = {value}\n")

    with pytest.raises(ConfigError, match=r"retry\.max_retries: 必须是非负整数"):
        load(tmp_path)


@pytest.mark.parametrize("value", ["0", "-1"])
def test_max_agent_delay_must_be_positive(tmp_path: Path, value: str) -> None:
    write(tmp_path / ".braid" / CONFIG_FILE_NAME, f"[retry]\nmax_agent_delay_ms = {value}\n")

    with pytest.raises(ConfigError, match=r"retry\.max_agent_delay_ms: 必须是正整数"):
        load(tmp_path)


def test_endpoint_refresh_keeps_the_retry_settings(tmp_path: Path) -> None:
    """``merge_cached`` 走 ``replace`` 分支时，非模型字段不能被丢掉。"""
    write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        """
        [retry]
        max_retries = 1
        base_delay_ms = 3
        """,
    )
    agent_dir = tmp_path / "agent"
    payload = {
        "version": CACHE_VERSION,
        "providers": {
            "deepseek": {
                "models": [{"id": "from-endpoint", "context_window": 8000, "max_tokens": 1000}]
            }
        },
    }
    write(agent_dir / "models-cache.json", json.dumps(payload, ensure_ascii=False))

    catalog = load(tmp_path)
    merged = merge_cached(catalog, agent_dir=agent_dir)

    assert merged.retry == RetrySettings(max_retries=1, base_delay_ms=3)
    assert merged.find("deepseek", "from-endpoint") is not None


def test_cli_flags_override_the_settings() -> None:
    settings = RetrySettings(max_retries=5, base_delay_ms=7, max_agent_delay_ms=9000)

    plain = _resolve_retry_policy(parse_args([]), settings)
    assert (
        plain.enabled,
        plain.max_retries,
        plain.base_delay_ms,
        plain.max_agent_delay_ms,
    ) == (True, 5, 7, 9000)

    off = _resolve_retry_policy(parse_args(["--no-retry"]), settings)
    assert off.enabled is False
    assert off.max_retries == 5

    capped = _resolve_retry_policy(parse_args(["--max-retries", "2"]), settings)
    assert capped.max_retries == 2
    assert capped.base_delay_ms == 7

    # 配置里关掉后，只给次数不会把它重新打开：关与开是两件事。
    disabled = _resolve_retry_policy(
        parse_args(["--max-retries", "2"]), RetrySettings(enabled=False)
    )
    assert disabled.enabled is False
    assert disabled.max_retries == 2
