"""策略层：域名匹配与网络判定。

这一层是纯函数，测试的价值在于把「用户会怎么写规则」逐条钉住：通配符覆盖裸域、
拒绝优先于放行、空允许表不表示全关（``mode`` 才表示）。
"""

from __future__ import annotations

import pytest

from braid_coding_agent.sandbox.policy import (
    NetworkPolicy,
    SandboxSettings,
    dedupe_domains,
    host_matches,
    normalize_host,
    split_host_port,
)


@pytest.mark.parametrize(
    ("pattern", "host"),
    [
        ("api.deepseek.com", "api.deepseek.com"),
        ("API.DeepSeek.COM", "api.deepseek.com"),
        ("api.deepseek.com.", "api.deepseek.com"),
        ("*", "anything.example"),
        ("*.deepseek.com", "api.deepseek.com"),
        # 星号模式同时覆盖裸域：用户写一次就该管住这家公司自己的站。
        ("*.deepseek.com", "deepseek.com"),
        (".internal.corp", "db.internal.corp"),
    ],
)
def test_patterns_that_match(pattern: str, host: str) -> None:
    assert host_matches(pattern, host)


@pytest.mark.parametrize(
    ("pattern", "host"),
    [
        ("api.deepseek.com", "api.deepseek.com.evil.io"),
        ("api.deepseek.com", "other.deepseek.com"),
        ("*.deepseek.com", "notdeepseek.com"),
        ("", "example.com"),
    ],
)
def test_patterns_that_do_not_match(pattern: str, host: str) -> None:
    assert not host_matches(pattern, host)


def test_normalize_host_handles_ipv6_brackets_and_trailing_dot() -> None:
    assert normalize_host("[::1]") == "::1"
    assert normalize_host(" Example.COM. ") == "example.com"


@pytest.mark.parametrize(
    ("authority", "expected"),
    [
        ("example.com:443", ("example.com", 443)),
        ("example.com", ("example.com", 80)),
        ("[::1]:8443", ("::1", 8443)),
        ("[::1]", ("::1", 80)),
        ("::1", ("::1", 80)),
        ("example.com:0", ("example.com", 80)),
        ("example.com:abc", ("example.com", 80)),
    ],
)
def test_split_host_port(authority: str, expected: tuple[str, int]) -> None:
    assert split_host_port(authority, default_port=80) == expected


def test_deny_list_wins_over_allow_list() -> None:
    policy = NetworkPolicy(
        mode="proxy",
        allow=("*.example.com",),
        deny=("secret.example.com",),
    )
    assert policy.check("api.example.com", 443) is None
    reason = policy.check("secret.example.com", 443)
    assert reason is not None
    assert "拒绝列表" in reason


def test_proxy_mode_without_allow_list_denies_everything() -> None:
    # 空允许表按失败关闭处理；要全通就显式写 ``mode = "allow"``。
    reason = NetworkPolicy(mode="proxy").check("example.com", 443)
    assert reason is not None
    assert "允许列表为空" in reason


def test_proxy_mode_reports_the_host_it_blocked() -> None:
    policy = NetworkPolicy(mode="proxy", allow=("api.deepseek.com",))
    reason = policy.check("example.com", 443)
    assert reason is not None
    assert "example.com:443" in reason
    assert "不在允许列表" in reason


def test_deny_mode_blocks_even_allowlisted_hosts() -> None:
    policy = NetworkPolicy(mode="deny", allow=("api.deepseek.com",))
    reason = policy.check("api.deepseek.com", 443)
    assert reason is not None
    assert "deny" in reason


def test_allow_mode_ignores_every_list() -> None:
    policy = NetworkPolicy(mode="allow", deny=("example.com",))
    # 拒绝列表仍然先判：allow 是"不做域名过滤"，不是"忽略 deny"。
    assert policy.check("other.example.com", 80) is None
    assert policy.check("example.com", 80) is not None


def test_network_policy_merges_model_hosts_first_and_dedupes() -> None:
    settings = SandboxSettings(
        mode="workspace-write",
        allow_domains=("API.DeepSeek.com", "example.com"),
    )
    policy = settings.network_policy(["api.deepseek.com", "localhost"])
    assert policy.allow == ("api.deepseek.com", "localhost", "example.com")
    assert policy.mode == "proxy"


def test_mode_properties() -> None:
    assert SandboxSettings().enabled is False
    assert SandboxSettings().filesystem_scope == "unconfined"
    assert SandboxSettings(mode="network-only").needs_kernel_backend is False
    assert SandboxSettings(mode="network-only").filesystem_scope == "unconfined"
    assert SandboxSettings(mode="workspace-write").needs_kernel_backend is True
    assert SandboxSettings(mode="workspace-write").filesystem_scope == "workspace-write"
    assert SandboxSettings(mode="read-only").filesystem_scope == "read-only"


def test_dedupe_domains_keeps_first_spelling_order() -> None:
    assert dedupe_domains(["B.example", "a.example", "b.example.", ""]) == (
        "b.example",
        "a.example",
    )
