"""S36 权限引擎的判定契约：规则优先级、四种运行模式与会话批准。

``evaluate_rules`` 是纯函数，只回答"规则怎么说"；``PermissionEngine.authorize``
才负责交互批准与会话记忆。两层分开测，规则错了不会被批准逻辑掩盖。
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue
from braid_coding_agent.permissions.engine import (
    BUILTIN_BASH_RULES,
    BUILTIN_PATH_RULES,
    ApprovalAnswer,
    PermissionDecision,
    PermissionEngine,
    PermissionPrompt,
    PermissionSettings,
    build_request,
    evaluate_rules,
)
from braid_coding_agent.permissions.rules import parse_rule
from braid_coding_agent.permissions.store import PermissionStore

CWD = "/workspace/project"
LEGACY_MODES = {
    "read-only": ("default", "read-only"),
    "plan": ("default", "plan"),
    "accept-edits": ("default", "normal"),
    "full": ("full", "normal"),
}


def rules(**kwargs: Any) -> PermissionSettings:
    mode = kwargs.get("mode")
    if isinstance(mode, str) and mode in LEGACY_MODES:
        kwargs["mode"], kwargs["restriction"] = LEGACY_MODES[mode]
    return PermissionSettings(**kwargs)


def asking(**kwargs: Any) -> PermissionSettings:
    kwargs.setdefault("bash", MappingProxyType({"*": "ask"}))
    return rules(**kwargs)


def decide(tool: str, args: dict[str, JsonValue], cfg: PermissionSettings) -> PermissionDecision:
    return evaluate_rules(cfg, build_request(tool, "call_1", args, CWD))


def test_default_action_applies_when_no_rule_matches() -> None:
    decision = decide("mcp__demo__run", {}, rules(default="ask", mode="default"))

    assert decision.action == "ask"
    assert decision.rule == "default:*"


def test_deny_wins_over_allow_at_the_same_specificity() -> None:
    cfg = rules(default="ask", mode="accept-edits", bash={"echo *": "allow", "echo ?": "deny"})

    assert decide("bash", {"command": "echo x"}, cfg).action == "deny"


def test_ask_wins_over_allow_regardless_of_specificity() -> None:
    cfg = rules(default="deny", mode="accept-edits", bash={"*": "deny", "git status*": "allow"})

    decision = decide("bash", {"command": "git status --short"}, cfg)

    assert decision.action == "deny"
    assert "Bash" in decision.rule


def test_wildcard_allow_does_not_override_builtin_rm_deny() -> None:
    assert "rm -rf *" in BUILTIN_BASH_RULES
    cfg = rules(default="allow", mode="full", bash={"*": "allow"})

    decision = decide("bash", {"command": "rm -rf build"}, cfg)

    assert decision.action == "deny"
    assert "rm -rf" in decision.rule


def test_a_more_specific_allow_cannot_override_a_builtin_deny() -> None:
    cfg = rules(default="allow", mode="full", bash={"rm -rf build": "allow"})

    assert decide("bash", {"command": "rm -rf build"}, cfg).action == "deny"


def test_dotenv_is_denied_by_default() -> None:
    assert "**/.env" in BUILTIN_PATH_RULES

    decision = decide("read", {"path": ".env"}, rules(default="allow", mode="full"))

    assert decision.action == "deny"
    assert "**/.env" in decision.rule


def test_dotenv_example_is_allowed() -> None:
    decision = decide("read", {"path": ".env.example"}, rules(default="allow", mode="full"))

    assert decision.action == "allow"


def test_external_directory_asks() -> None:
    decision = decide(
        "write",
        {"path": "/etc/hosts", "content": "x"},
        rules(default="allow", mode="default"),
    )

    assert decision.action == "ask"
    assert "external_directory" in decision.rule


def test_read_only_denies_all_writes_and_commands() -> None:
    cfg = rules(mode="default", restriction="read-only", default="allow")
    cases: tuple[tuple[str, dict[str, JsonValue]], ...] = (
        ("write", {"path": "a.txt", "content": "x"}),
        ("edit", {"path": "a.txt", "edits": []}),
        ("bash", {"command": "echo hi"}),
    )

    for tool, args in cases:
        decision = decide(tool, args, cfg)
        assert decision.action == "deny", tool
        assert decision.rule == "restriction:read-only", tool

    assert decide("read", {"path": "a.txt"}, cfg).action == "allow"


def test_read_only_falls_back_to_allow_even_when_default_is_ask() -> None:
    cfg = rules(mode="default", restriction="read-only", default="ask")

    assert decide("read", {"path": "a.txt"}, cfg).action == "allow"
    assert decide("read", {"path": ".env"}, cfg).action == "deny"


def test_default_mode_allows_edit_and_bash() -> None:
    cfg = rules(mode="default", default="ask")

    assert decide("edit", {"path": "a.txt", "edits": []}, cfg).action == "allow"
    assert decide("bash", {"command": "echo hi"}, cfg).action == "allow"


def test_accept_edits_still_honours_a_deny_rule() -> None:
    cfg = rules(mode="default", default="allow")

    assert decide("write", {"path": ".env", "content": "x"}, cfg).action == "deny"


def test_plan_allows_only_plan_file_writes() -> None:
    cfg = rules(mode="default", restriction="plan", default="allow")

    assert decide("write", {"path": "plan.md", "content": "x"}, cfg).action == "allow"
    assert decide("write", {"path": "src/a.py", "content": "x"}, cfg).action == "deny"
    assert decide("update_plan", {"steps": []}, cfg).action == "allow"
    assert decide("read", {"path": "a.py"}, cfg).action == "allow"


def test_path_resolution_marks_external_and_keeps_posix() -> None:
    request = build_request("read", "call_1", {"path": "../outside.txt"}, CWD)

    assert request.paths == ("/workspace/outside.txt",)
    assert request.external is True


def test_fingerprint_groups_the_same_command_family() -> None:
    first = build_request("bash", "a", {"command": "echo one two"}, CWD)
    second = build_request("bash", "b", {"command": "echo one three"}, CWD)
    other = build_request("bash", "c", {"command": "git status"}, CWD)

    assert first.fingerprint == second.fingerprint == "bash:echo one"
    assert other.fingerprint != first.fingerprint


async def test_full_mode_never_starts_an_approval() -> None:
    asked: list[PermissionPrompt] = []

    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        asked.append(prompt)
        return ApprovalAnswer(scope="deny")

    engine = PermissionEngine(
        settings=rules(mode="full", default="ask"), cwd=CWD, approval=approval
    )

    decision = await engine.authorize("bash", "call_1", {"command": "echo hi"})

    assert decision.action == "allow"
    assert asked == []


async def test_missing_approval_channel_denies() -> None:
    engine = PermissionEngine(settings=asking(default="ask"), cwd=CWD)

    decision = await engine.authorize("bash", "call_1", {"command": "echo hi"})

    assert decision.action == "deny"
    assert "批准通道" in decision.reason


async def test_denied_rule_never_reaches_the_approval_channel() -> None:
    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del prompt, signal
        raise AssertionError("deny 规则不该请求批准")

    engine = PermissionEngine(
        settings=rules(mode="full", default="allow"), cwd=CWD, approval=approval
    )

    decision = await engine.authorize("bash", "call_1", {"command": "rm -rf build"})

    assert decision.action == "deny"


async def test_session_approval_reuses_the_fingerprint() -> None:
    asked: list[PermissionPrompt] = []

    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        asked.append(prompt)
        return ApprovalAnswer(scope="session")

    engine = PermissionEngine(settings=asking(default="ask"), cwd=CWD, approval=approval)

    first = await engine.authorize("bash", "call_1", {"command": "echo same"})
    second = await engine.authorize("bash", "call_2", {"command": "echo same"})

    assert first.action == second.action == "allow"
    assert len(asked) == 1
    assert second.scope == "session"
    assert "bash:echo same" in engine.approved_fingerprints


async def test_once_approval_asks_again() -> None:
    asked: list[PermissionPrompt] = []

    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        asked.append(prompt)
        return ApprovalAnswer(scope="once")

    engine = PermissionEngine(settings=asking(default="ask"), cwd=CWD, approval=approval)

    await engine.authorize("bash", "call_1", {"command": "echo same"})
    await engine.authorize("bash", "call_2", {"command": "echo same"})

    assert len(asked) == 2
    assert engine.approved_fingerprints == frozenset()


async def test_denied_approval_blocks_and_is_not_remembered() -> None:
    asked: list[PermissionPrompt] = []

    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        asked.append(prompt)
        return ApprovalAnswer(scope="deny", note="用户拒绝")

    engine = PermissionEngine(settings=asking(default="ask"), cwd=CWD, approval=approval)

    first = await engine.authorize("bash", "call_1", {"command": "echo same"})
    await engine.authorize("bash", "call_2", {"command": "echo same"})

    assert first.action == "deny"
    assert "用户拒绝" in first.reason
    assert len(asked) == 2


async def test_clear_approvals_forces_a_new_question() -> None:
    asked: list[PermissionPrompt] = []

    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        asked.append(prompt)
        return ApprovalAnswer(scope="session")

    engine = PermissionEngine(settings=asking(default="ask"), cwd=CWD, approval=approval)

    await engine.authorize("bash", "call_1", {"command": "echo same"})
    engine.clear_approvals()
    await engine.authorize("bash", "call_2", {"command": "echo same"})

    assert len(asked) == 2


async def test_approval_timeout_denies() -> None:
    async def slow(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del prompt, signal
        await asyncio.sleep(10.0)
        return ApprovalAnswer(scope="once")

    settings = replace(asking(default="ask"), approval_timeout_seconds=0.01)
    engine = PermissionEngine(settings=settings, cwd=CWD, approval=slow)

    decision = await engine.authorize("bash", "call_1", {"command": "echo hi"})

    assert decision.action == "deny"
    assert "超时" in decision.reason


async def test_cancelled_signal_denies_before_asking() -> None:
    asked: list[PermissionPrompt] = []

    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        asked.append(prompt)
        return ApprovalAnswer(scope="once")

    engine = PermissionEngine(settings=asking(default="ask"), cwd=CWD, approval=approval)
    signal = CancelToken(cancelled=True, reason="abort")

    decision = await engine.authorize("bash", "call_1", {"command": "echo hi"}, signal=signal)

    assert decision.action == "deny"
    assert asked == []


async def test_recent_decisions_keep_the_call_order() -> None:
    engine = PermissionEngine(settings=rules(mode="full", default="allow"), cwd=CWD)

    await engine.authorize("read", "call_1", {"path": "a.txt"})
    await engine.authorize("bash", "call_2", {"command": "rm -rf build"})

    assert [item.tool_call_id for item in engine.recent] == ["call_1", "call_2"]
    assert [item.action for item in engine.recent] == ["allow", "deny"]


def test_set_restriction_returns_previous_and_updates_settings() -> None:
    engine = PermissionEngine(settings=rules(mode="full", default="allow"), cwd=CWD)

    previous = engine.set_restriction("plan")

    assert previous == "normal"
    assert engine.settings.restriction == "plan"


async def test_set_restriction_takes_effect_for_later_authorization() -> None:
    """钩子持有的是引擎对象引用：原地改限制后，下一次判定立刻按新限制走。"""
    engine = PermissionEngine(settings=rules(mode="full", default="allow"), cwd=CWD)

    # full 模式放行写入；切到 plan 限制后同样的调用变成限制级拒绝。
    write_args = {"path": "src/main.py", "content": "x"}
    assert (await engine.authorize("write", "c1", write_args)).action == "allow"

    engine.set_restriction("plan")
    plan_decision = await engine.authorize("write", "c2", write_args)
    assert plan_decision.action == "deny"
    assert "plan" in plan_decision.reason

    # 计划工具在 plan 模式下放行。
    assert (await engine.authorize("update_plan", "c3", {"steps": []})).action == "allow"

    # 恢复限制后写操作重新放行。
    engine.set_restriction("normal")
    assert (await engine.authorize("write", "c4", write_args)).action == "allow"


def test_set_mode_rejects_unknown_mode() -> None:
    engine = PermissionEngine(settings=rules(mode="full"), cwd=CWD)

    with pytest.raises(ValueError):
        engine.set_mode("yolo")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        engine.set_restriction("yolo")  # type: ignore[arg-type]
    assert engine.settings.mode == "full"


async def test_project_approval_writes_an_exact_rule(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".braid").mkdir(parents=True)
    (repo / ".braid" / "settings.json").write_text('{"permission": {}}', encoding="utf-8")
    store = PermissionStore(agent_dir=tmp_path / "agent", cwd=str(repo))
    store.remember_project()
    asked: list[PermissionPrompt] = []

    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        asked.append(prompt)
        return ApprovalAnswer(scope="project")

    engine = PermissionEngine(
        settings=rules(
            mode="default",
            default="ask",
            project_trusted=True,
            bash=MappingProxyType({"*": "ask"}),
        ),
        cwd=str(repo),
        approval=approval,
        store=store,
    )

    decision = await engine.authorize("bash", "call_1", {"command": "echo hi"})

    assert decision.action == "allow"
    assert decision.scope == "project"
    assert "project" in asked[0].options
    assert asked[0].proposal is not None
    loaded = store.load_project(trusted=True)
    assert [(rule.pattern, rule.effect) for rule in loaded.rules] == [("echo hi", "allow")]


async def test_untrusted_project_does_not_offer_persistence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = PermissionStore(agent_dir=tmp_path / "agent", cwd=str(repo))
    asked: list[PermissionPrompt] = []

    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del signal
        asked.append(prompt)
        return ApprovalAnswer(scope="project")

    engine = PermissionEngine(
        settings=rules(
            mode="default",
            default="ask",
            project_trusted=False,
            bash=MappingProxyType({"*": "ask"}),
        ),
        cwd=str(repo),
        approval=approval,
        store=store,
    )

    decision = await engine.authorize("bash", "call_1", {"command": "echo hi"})

    assert "project" not in asked[0].options
    assert decision.action == "deny"
    assert "尚未信任" in decision.reason


def _scoped_rules(*items: tuple[str, str]) -> tuple[Any, ...]:
    return tuple(parse_rule(text).to_scoped(effect, "session", "test") for text, effect in items)


def test_path_rule_is_scoped_to_the_named_tool() -> None:
    cfg = rules(
        mode="full",
        default="allow",
        rules=_scoped_rules(("Read(./src/**)", "deny")),
    )

    assert decide("read", {"path": "src/a.py"}, cfg).action == "deny"
    assert decide("write", {"path": "src/a.py", "content": "x"}, cfg).action == "allow"


def test_parameter_rule_matches_a_top_level_argument() -> None:
    cfg = rules(
        mode="full",
        default="allow",
        rules=_scoped_rules(("Bash(run_in_background:true)", "deny")),
    )

    assert decide("bash", {"command": "sleep 1", "run_in_background": True}, cfg).action == "deny"
    assert decide("bash", {"command": "sleep 1", "run_in_background": False}, cfg).action == "allow"


def test_task_parameter_rule_matches_the_agent_field() -> None:
    cfg = rules(
        mode="full",
        default="allow",
        rules=_scoped_rules(("Task(agent:explore)", "deny")),
    )

    assert decide("task", {"agent": "explore", "prompt": "find it"}, cfg).action == "deny"
    assert decide("task", {"agent": "general", "prompt": "fix it"}, cfg).action == "allow"


def test_mcp_tool_pattern_matches_provider_names() -> None:
    cfg = rules(
        mode="full",
        default="allow",
        rules=_scoped_rules(("mcp__github__*", "deny")),
    )

    assert decide("mcp__github__create_issue", {}, cfg).action == "deny"
    assert decide("mcp__fs__read_file", {}, cfg).action == "allow"


def test_domain_rule_is_scoped_to_webfetch() -> None:
    cfg = rules(
        mode="full",
        default="allow",
        rules=_scoped_rules(("WebFetch(domain:*.example.com)", "deny")),
    )

    assert decide("webfetch", {"url": "https://api.example.com/a"}, cfg).action == "deny"
    assert decide("websearch", {"query": "x"}, cfg).action == "allow"


def test_explicit_path_allow_can_permit_an_external_read() -> None:
    cfg = rules(
        mode="default",
        default="deny",
        rules=_scoped_rules(("Read(//etc/hosts)", "allow")),
    )

    assert decide("read", {"path": "/etc/hosts"}, cfg).action == "allow"
    assert decide("read", {"path": "/etc/passwd"}, cfg).action == "deny"
