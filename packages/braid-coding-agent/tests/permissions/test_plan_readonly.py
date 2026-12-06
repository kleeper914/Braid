"""plan 只读限制的边界：工具级拦截与只读命令的结构判定。

两层分开测：

- :func:`read_only_command_problem` 是纯函数，回答"这条命令能不能确认只读"；
- :class:`PermissionEngine` 的判定回答"这次工具调用放不放行"，并保证批准通道
  不能把模式级拒绝翻过来。

真实端点不参与：这里全是纯判定。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from braid_ai.types import JsonValue
from braid_coding_agent.permissions.engine import (
    ApprovalAnswer,
    PermissionEngine,
    PermissionSettings,
    build_request,
    evaluate_rules,
)
from braid_coding_agent.permissions.readonly import read_only_command_problem

CWD = "/workspace/project"


def decide(tool: str, args: dict[str, JsonValue], restriction: str = "plan") -> Any:
    return evaluate_rules(
        PermissionSettings(
            mode="default",
            restriction=restriction,  # type: ignore[arg-type]
            default="allow",
        ),
        build_request(tool, "call_1", args, CWD),
    )


def command_problem(command: str) -> str | None:
    return read_only_command_problem(build_request("bash", "call_1", {"command": command}, CWD))


# ------------------------------------------------------------------ 只读工具


@pytest.mark.parametrize("tool", ["read", "grep", "find", "ls", "lsp"])
def test_read_only_tools_are_allowed(tool: str) -> None:
    decision = decide(tool, {"path": "src/app.py", "pattern": "x", "query": "y"})

    assert decision.action == "allow", decision.reason


@pytest.mark.parametrize("tool", ["update_plan", "question", "submit_plan", "skill", "task"])
def test_plan_tools_are_allowed(tool: str) -> None:
    decision = decide(tool, {})

    assert decision.action == "allow", decision.reason


def test_network_tools_follow_the_default_rule() -> None:
    """网络工具不写工作区，但仍按 default / 域名规则判定：规划模式不放宽出网。"""
    decision = decide("webfetch", {"url": "https://example.com"})

    assert decision.action == "allow"

    strict = evaluate_rules(
        PermissionSettings(mode="default", restriction="plan", default="ask"),
        build_request("webfetch", "call_1", {"url": "https://example.com"}, CWD),
    )
    assert strict.action == "ask"


# ------------------------------------------------------------------ 写工具


@pytest.mark.parametrize("tool", ["write", "edit", "format"])
def test_write_tools_are_blocked(tool: str) -> None:
    decision = decide(tool, {"path": "src/app.py", "content": "x"})

    assert decision.action == "deny"
    assert "plan" in decision.reason


def test_plan_file_is_still_writable() -> None:
    decision = decide("write", {"path": "plan.md", "content": "# 计划"})

    assert decision.action == "allow"


def test_verify_and_unknown_tools_are_blocked() -> None:
    """``verify`` 跑项目命令，MCP 工具副作用未知：两者都按默认拒绝处理。"""
    assert decide("verify", {}).action == "deny"
    assert decide("mcp__github__create_issue", {"title": "x"}).action == "deny"
    assert decide("some_extension_tool", {}).action == "deny"


# ------------------------------------------------------------------ 命令


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "pwd",
        "cat notes.txt",
        "head -20 src/app.py",
        "wc -l src/app.py",
        "git status --short",
        "git diff --stat",
        "git log --oneline -5",
        "git show HEAD",
        "git -C sub rev-parse HEAD",
        "grep -rn plan_mode src",
        "find . -name '*.py'",
        "sort README.md",
        "ls | wc -l",
        "git status 2>&1",
        "ls -la 2>/dev/null",
        "git log --oneline 2>&1 | head -5",
    ],
)
def test_read_only_commands_are_allowed(command: str) -> None:
    assert command_problem(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf build",
        "git commit -m 'x'",
        "git add -A",
        "git checkout main",
        "git branch -D old",
        "git -c core.pager=less status",
        "git diff --output=patch.txt",
        "git diff --ext-diff",
        "echo hi > notes.txt",
        "echo hi >> notes.txt",
        "cat a.txt | tee b.txt",
        "find . -name '*.pyc' -delete",
        "find . -name '*.py' -exec rm {} ;",
        "sed -i 's/a/b/' notes.txt",
        "sort -o out.txt README.md",
        "tree -o out.txt",
        'python -c \'open("x","w")\'',
        "bash -c 'echo hi'",
        "sh -c 'echo hi'",
        "make test",
        "uv sync",
        "pytest -q",
        "cat .env",
        "cat config/id_rsa",
        "head .env.local",
        "curl https://example.com",
        "ls $(pwd)",
        "ls `pwd`",
        "cat <<EOF",
    ],
)
def test_mutating_or_unprovable_commands_are_rejected(command: str) -> None:
    problem = command_problem(command)

    assert problem is not None, command


def test_engine_denies_mutating_command_in_plan_mode() -> None:
    decision = decide("bash", {"command": "git commit -m x"})

    assert decision.action == "deny"
    assert "只读命令" in decision.reason


def test_engine_allows_read_only_command_in_plan_mode() -> None:
    decision = decide("bash", {"command": "git status --short"})

    assert decision.action == "allow", decision.reason


def test_read_only_permission_mode_still_denies_all_commands() -> None:
    """``read-only`` 与 ``plan`` 是两种边界：前者连只读命令都不执行。"""
    decision = decide("bash", {"command": "ls"}, restriction="read-only")

    assert decision.action == "deny"


# ------------------------------------------------------------------ 批准不能越权


def test_approval_cannot_lift_a_mode_level_deny() -> None:
    """模式级拒绝先于批准判定：用户点"允许"也执行不了写工具。"""
    asked: list[str] = []

    async def approve(prompt: Any, signal: Any) -> ApprovalAnswer:
        del signal
        asked.append(prompt.request.tool_name)
        return ApprovalAnswer(scope="once")

    engine = PermissionEngine(
        settings=PermissionSettings(mode="default", restriction="plan", default="allow"),
        cwd=CWD,
        approval=approve,
    )

    decision = asyncio.run(
        engine.authorize("write", "call_1", {"path": "src/app.py", "content": "x"})
    )

    assert decision.action == "deny"
    assert asked == []
