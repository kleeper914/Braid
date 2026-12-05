"""三类审批模式的运行时行为：请求批准、自动审核与完全访问。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import MappingProxyType

from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue
from braid_coding_agent.permissions.engine import (
    ApprovalAnswer,
    PermissionEngine,
    PermissionMode,
    PermissionPrompt,
    PermissionSandboxSummary,
    PermissionSettings,
    ReviewOutcome,
    build_request,
    proposal_for,
)

CWD = "/workspace/project"


def settings(**overrides: object) -> PermissionSettings:
    values: dict[str, object] = {"mode": "default", "default": "ask"}
    values.update(overrides)
    return PermissionSettings(**values)  # type: ignore[arg-type]


async def _deny(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
    del prompt, signal
    return ApprovalAnswer(scope="deny")


async def test_default_mode_runs_reads_writes_and_commands_inside_the_sandbox() -> None:
    asked: list[PermissionPrompt] = []

    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        asked.append(prompt)
        return ApprovalAnswer(scope="deny")

    engine = PermissionEngine(settings=settings(mode="default"), cwd=CWD, approval=approval)

    read = await engine.authorize("read", "c1", {"path": "src/a.py"})
    write = await engine.authorize("write", "c2", {"path": "src/a.py", "content": "x"})
    command = await engine.authorize("bash", "c3", {"command": "ls -la"})

    assert read.action == write.action == command.action == "allow"
    assert asked == []


async def test_default_mode_prompt_carries_work_paths_risk_and_sandbox() -> None:
    seen: list[PermissionPrompt] = []

    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        seen.append(prompt)
        return ApprovalAnswer(scope="deny", note="用户拒绝")

    engine = PermissionEngine(settings=settings(mode="default"), cwd=CWD, approval=approval)
    engine.bind_sandbox_summary(
        lambda: PermissionSandboxSummary(
            mode="workspace-write",
            backend="seatbelt",
            filesystem="workspace-write",
            network="proxy",
            proxy="http://127.0.0.1:9000",
        )
    )

    decision = await engine.authorize("webfetch", "c1", {"url": "https://example.com/docs"})

    assert decision.action == "deny"
    assert len(seen) == 1
    prompt = seen[0]
    assert prompt.work == "访问网络：example.com"
    assert prompt.request.cwd == CWD
    assert prompt.request.paths == ()
    assert prompt.request.host == "example.com"
    assert prompt.risk.level == "medium"
    assert prompt.sandbox is not None and prompt.sandbox.backend == "seatbelt"
    assert prompt.options == ("once", "session", "deny")


async def test_sandbox_escalation_asks_and_keeps_a_distinct_fingerprint() -> None:
    seen: list[PermissionPrompt] = []

    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        seen.append(prompt)
        return ApprovalAnswer(scope="session")

    engine = PermissionEngine(
        settings=settings(mode="default", bash=MappingProxyType({"*": "ask"})),
        cwd=CWD,
        approval=approval,
    )
    escalated_args: dict[str, JsonValue] = {
        "command": "cat /etc/hosts",
        "sandbox_permissions": "require_escalated",
        "justification": "需要读取系统主机名映射",
    }

    first = await engine.authorize("bash", "c1", escalated_args)
    second = await engine.authorize("bash", "c2", escalated_args)
    plain = await engine.authorize("bash", "c3", {"command": "cat /etc/hosts"})

    assert first.action == second.action == plain.action == "allow"
    assert len(seen) == 2
    assert seen[0].request.escalation is True
    assert seen[0].request.fingerprint.startswith("escalated:")
    assert seen[0].justification == "需要读取系统主机名映射"
    assert seen[0].work.startswith("越过沙箱执行命令：")
    assert proposal_for(seen[0].request) is None
    assert plain.scope == "session"


async def test_auto_mode_hands_the_prompt_to_the_reviewer_once() -> None:
    approval_calls: list[PermissionPrompt] = []
    review_calls: list[PermissionPrompt] = []

    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        approval_calls.append(prompt)
        return ApprovalAnswer(scope="deny")

    async def review(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        review_calls.append(prompt)
        return ApprovalAnswer(
            scope="session",
            note="风险可接受",
            review=ReviewOutcome(
                risk="medium",
                authorization="high",
                decision="allow",
                reason="读取公开文档",
            ),
        )

    engine = PermissionEngine(settings=settings(mode="auto"), cwd=CWD, approval=approval)
    engine.set_review_handler(review)

    first = await engine.authorize("webfetch", "c1", {"url": "https://example.com/a"})
    second = await engine.authorize("webfetch", "c2", {"url": "https://example.com/b"})

    assert first.action == second.action == "allow"
    assert first.scope == second.scope == "once"
    assert first.review is not None and first.review.reason == "读取公开文档"
    assert len(review_calls) == 2
    assert approval_calls == []
    assert engine.approved_fingerprints == frozenset()


async def test_auto_mode_without_a_reviewer_denies() -> None:
    engine = PermissionEngine(settings=settings(mode="auto"), cwd=CWD)

    decision = await engine.authorize("webfetch", "c1", {"url": "https://example.com"})

    assert decision.action == "deny"
    assert "Reviewer" in decision.reason


async def test_auto_mode_reviewer_timeout_denies() -> None:
    async def slow(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del prompt, signal
        await asyncio.sleep(1.0)
        return ApprovalAnswer(scope="once")

    engine = PermissionEngine(
        settings=replace_reviewer(settings(mode="auto"), timeout=0.01),
        cwd=CWD,
    )
    engine.set_review_handler(slow)

    decision = await engine.authorize("webfetch", "c1", {"url": "https://example.com"})

    assert decision.action == "deny"
    assert "Reviewer" in decision.reason and "超时" in decision.reason


async def test_full_mode_skips_escalation_approval_and_explicit_ask() -> None:
    asked: list[PermissionPrompt] = []

    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        asked.append(prompt)
        return ApprovalAnswer(scope="deny")

    engine = PermissionEngine(
        settings=settings(mode="full", bash=MappingProxyType({"*": "ask"})),
        cwd=CWD,
        approval=approval,
    )

    decision = await engine.authorize(
        "bash",
        "c1",
        {
            "command": "cat /etc/hosts",
            "sandbox_permissions": "require_escalated",
        },
    )

    assert decision.action == "allow"
    assert asked == []


async def test_full_mode_keeps_an_explicit_deny() -> None:
    engine = PermissionEngine(settings=settings(mode="full"), cwd=CWD)

    decision = await engine.authorize("bash", "c1", {"command": "rm -rf build"})

    assert decision.action == "deny"


def test_mode_and_restriction_changes_notify_the_execution_boundary() -> None:
    seen: list[tuple[PermissionMode, str]] = []
    engine = PermissionEngine(settings=settings(mode="full"), cwd=CWD)
    engine.bind_mode_listener(lambda mode, restriction: seen.append((mode, restriction)))

    previous = engine.set_mode("default")
    engine.set_restriction("read-only")

    assert previous == "full"
    assert seen == [("default", "normal"), ("default", "read-only")]


def replace_reviewer(base: PermissionSettings, *, timeout: float) -> PermissionSettings:
    return replace(
        base,
        reviewer=replace(base.reviewer, timeout_seconds=timeout),
    )


def test_build_request_marks_escalation_and_justification() -> None:
    request = build_request(
        "bash",
        "c1",
        {
            "command": "cat /etc/hosts",
            "sandbox_permissions": "require_escalated",
            "justification": "  需要系统主机映射  ",
        },
        CWD,
    )

    assert request.escalation is True
    assert request.justification == "需要系统主机映射"
    assert request.fingerprint.startswith("escalated:")
