"""配置里的 ``web``：默认值、逐字段覆盖、严格校验与 ``permission.domains``。

网络工具的默认值本身是安全决定：``allow_private_hosts = false``、``enabled = true``、
搜索用不需要 Key 的 ``bing``。写错的字段必须在启动阶段报错——一个拼错的
``search_provider`` 不该等到第一次搜索才变成「provider 未知」。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from braid_coding_agent.config import ConfigError, load_config
from braid_coding_agent.network.settings import (
    MAX_FETCH_CHARS,
    MAX_SEARCH_RESULTS,
    WebSettings,
)


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def load(tmp_path: Path, *extra: Path) -> WebSettings:
    return load_config(
        agent_dir=tmp_path / "agent", cwd=str(tmp_path), extra_files=extra, env={}
    ).web


def test_defaults_are_safe(tmp_path: Path) -> None:
    settings = load(tmp_path)
    assert settings.enabled is True
    assert settings.search_provider == "bing"
    assert settings.search_max_results == 5
    assert settings.allow_private_hosts is False
    assert settings.fetch_max_chars == 20_000
    assert settings.cache_ttl_seconds == 300
    assert settings.endpoint_for("bing") == "https://www.bing.com/search"


def test_web_table_is_parsed(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "web.json",
        {
            "web": {
                "enabled": False,
                "search_provider": "tavily",
                "search_max_results": 3,
                "search_endpoint": "https://proxy.example/search",
                "fetch_max_chars": 4000,
                "cache_ttl_seconds": 30,
                "cache_max_entries": 4,
                "timeout_seconds": 8,
                "allow_private_hosts": True,
                "user_agent": "braid-test/1.0",
            }
        },
    )
    settings = load(tmp_path, extra)
    assert settings.enabled is False
    assert settings.search_provider == "tavily"
    assert settings.search_max_results == 3
    assert settings.endpoint_for("tavily") == "https://proxy.example/search"
    assert settings.fetch_max_chars == 4000
    assert settings.cache_ttl_seconds == 30
    assert settings.cache_max_entries == 4
    assert settings.timeout_seconds == 8
    assert settings.allow_private_hosts is True
    assert settings.user_agent == "braid-test/1.0"


def test_unknown_key_is_reported(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "bad.json",
        {"web": {"search_providers": "bing"}},
    )
    with pytest.raises(ConfigError) as error:
        load(tmp_path, extra)
    assert "search_providers" in str(error.value)


def test_unknown_provider_is_rejected(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "bad.json",
        {"web": {"search_provider": "google"}},
    )
    with pytest.raises(ConfigError) as error:
        load(tmp_path, extra)
    assert "google" in str(error.value)


def test_limits_are_enforced(tmp_path: Path) -> None:
    too_many = write(
        tmp_path / "a.json",
        {"web": {"search_max_results": MAX_SEARCH_RESULTS + 1}},
    )
    with pytest.raises(ConfigError):
        load(tmp_path, too_many)

    too_long = write(
        tmp_path / "b.json",
        {"web": {"fetch_max_chars": MAX_FETCH_CHARS + 1}},
    )
    with pytest.raises(ConfigError):
        load(tmp_path, too_long)


def test_non_positive_numbers_are_rejected(tmp_path: Path) -> None:
    for document in (
        {"web": {"cache_ttl_seconds": 0}},
        {"web": {"timeout_seconds": -1}},
        {"web": {"search_max_results": 0}},
    ):
        extra = write(tmp_path / "bad.json", document)
        with pytest.raises(ConfigError):
            load(tmp_path, extra)


def test_domain_rules_are_parsed(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "domains.json",
        {
            "permission": {
                "allow": ["WebFetch(domain:example.com)"],
                "deny": ["WebFetch(domain:*.internal.example)"],
            }
        },
    )
    permission = load_config(
        agent_dir=tmp_path / "agent", cwd=str(tmp_path), extra_files=(extra,), env={}
    ).permission
    assert [(rule.text, rule.effect) for rule in permission.rules] == [
        ("WebFetch(domain:example.com)", "allow"),
        ("WebFetch(domain:*.internal.example)", "deny"),
    ]


def test_domain_rules_merge_across_files(tmp_path: Path) -> None:
    write(
        tmp_path / "agent" / "settings.json",
        {"permission": {"allow": ["WebFetch(domain:example.com)"]}},
    )
    write(
        tmp_path / ".braid" / "settings.json",
        {"permission": {"deny": ["WebFetch(domain:*.internal.example)"]}},
    )
    permission = load_config(agent_dir=tmp_path / "agent", cwd=str(tmp_path), env={}).permission
    assert {rule.text for rule in permission.rules} == {
        "WebFetch(domain:example.com)",
        "WebFetch(domain:*.internal.example)",
    }
