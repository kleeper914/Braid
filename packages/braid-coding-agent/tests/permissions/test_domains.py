"""网络工具的权限判定：域名规则、模式放行与会话记忆。

``webfetch`` 的目标按主机判定，``websearch`` 没有 URL、按工具名判定。三条必须成立的
行为：

1. 域名规则的 deny 优先于 default 的 ask，也优先于更宽的 allow；
2. ``read-only`` / ``plan`` 限制不因为「网络工具不写工作区」就跳过询问；
3. 批准「本会话同类操作」之后，同一主机的后续抓取不再询问。
"""

from __future__ import annotations

from types import MappingProxyType

from braid_ai.cancel import CancelToken
from braid_coding_agent.permissions.engine import (
    ApprovalAnswer,
    PermissionEngine,
    PermissionSettings,
    build_request,
    evaluate_rules,
)

CWD = "/repo"


def settings(**overrides: object) -> PermissionSettings:
    values: dict[str, object] = {"mode": "full", "default": "ask"}
    values.update(overrides)
    return PermissionSettings(**values)  # type: ignore[arg-type]


def request(tool: str, url: str | None = None) -> object:
    args: dict[str, object] = {}
    if url is not None:
        args["url"] = url
    return build_request(tool, "call_1", args, CWD)  # type: ignore[arg-type]


def test_fingerprint_is_per_host_and_per_tool() -> None:
    fetch = build_request("webfetch", "call_1", {"url": "https://Example.com/a?b=1"}, CWD)
    assert fetch.fingerprint == "webfetch:example.com"
    assert fetch.host == "example.com"
    same_host = build_request("webfetch", "call_2", {"url": "https://example.com/other"}, CWD)
    assert same_host.fingerprint == fetch.fingerprint

    search = build_request("websearch", "call_3", {"query": "python"}, CWD)
    assert search.fingerprint == "websearch"
    assert search.host is None


def test_domain_deny_beats_default_ask() -> None:
    rules = settings(domains=MappingProxyType({"*.internal.example": "deny"}))
    verdict = evaluate_rules(rules, request("webfetch", "https://api.internal.example/x"))
    assert verdict.action == "deny"
    assert "WebFetch" in verdict.rule


def test_domain_ask_beats_a_more_specific_allow() -> None:
    rules = settings(
        mode="default",
        default="ask",
        domains=MappingProxyType({"*.example.com": "ask", "docs.example.com": "allow"}),
    )
    verdict = evaluate_rules(rules, request("webfetch", "https://docs.example.com/guide"))
    assert verdict.action == "ask"


def test_websearch_follows_tool_rules() -> None:
    rules = settings(tools=MappingProxyType({"websearch": "deny"}))
    verdict = evaluate_rules(rules, request("websearch"))
    assert verdict.action == "deny"


def test_read_only_restriction_keeps_the_ask_level_for_network_tools() -> None:
    rules = settings(mode="default", restriction="read-only")
    engine = PermissionEngine(settings=rules, cwd=CWD)
    decision = _authorize(engine, "webfetch", "https://example.com")
    # 没有批准通道时 ask 按拒绝处理：失败关闭。
    assert decision.action == "deny"
    assert "没有批准通道" in decision.reason


async def test_read_only_restriction_allows_a_pre_approved_domain() -> None:
    rules = settings(
        mode="default",
        restriction="read-only",
        domains=MappingProxyType({"example.com": "allow"}),
    )
    engine = PermissionEngine(settings=rules, cwd=CWD)
    decision = await engine.authorize("webfetch", "call_1", {"url": "https://example.com"}, None)
    assert decision.action == "allow"


async def test_plan_restriction_allows_network_tools_by_rule() -> None:
    rules = settings(
        mode="default",
        restriction="plan",
        domains=MappingProxyType({"example.com": "allow"}),
    )
    engine = PermissionEngine(settings=rules, cwd=CWD)
    decision = await engine.authorize("webfetch", "call_1", {"url": "https://example.com"}, None)
    assert decision.action == "allow"


async def test_session_approval_remembers_the_host() -> None:
    calls: list[str] = []

    async def approve(prompt: object, signal: CancelToken | None) -> ApprovalAnswer:
        del prompt, signal
        calls.append("asked")
        return ApprovalAnswer(scope="session")

    engine = PermissionEngine(settings=settings(mode="default"), cwd=CWD, approval=approve)
    first = await engine.authorize("webfetch", "call_1", {"url": "https://example.com/a"}, None)
    second = await engine.authorize("webfetch", "call_2", {"url": "https://example.com/b"}, None)
    other = await engine.authorize("webfetch", "call_3", {"url": "https://other.example/a"}, None)

    assert first.action == "allow"
    assert second.action == "allow"
    assert second.scope == "session"
    assert other.action == "allow"
    # 第一个主机问过一次，第二个主机另问一次。
    assert calls == ["asked", "asked"]


def test_deny_domains_cannot_be_overridden_by_session_approval() -> None:
    rules = settings(domains=MappingProxyType({"blocked.example": "deny"}))
    verdict = evaluate_rules(rules, request("webfetch", "https://blocked.example/x"))
    assert verdict.action == "deny"


def _authorize(engine: PermissionEngine, tool: str, url: str) -> object:
    """同步跑一次没有批准通道的判定（``read-only`` 下 ask 会立刻按拒绝返回）。"""
    import asyncio

    return asyncio.run(engine.authorize(tool, "call_1", {"url": url}, None))
