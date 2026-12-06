"""Claude Code 风格规则文本的解析边界。"""

from __future__ import annotations

import os

import pytest

from braid_coding_agent.permissions.rules import (
    PermissionRuleError,
    normalize_path_pattern,
    parse_rule,
    rule_text,
)


def test_bare_tool_matches_every_call_of_that_tool() -> None:
    parsed = parse_rule("Bash")

    assert parsed.kind == "tool"
    assert parsed.tool == "bash"
    assert parsed.specifier is None


def test_tool_name_with_wildcard_is_kept() -> None:
    parsed = parse_rule("mcp__github__*")

    assert parsed.kind == "tool"
    assert parsed.tool == "mcp__github__*"


def test_bash_prefix_rule() -> None:
    parsed = parse_rule("Bash(git push *)")

    assert parsed.kind == "bash"
    assert parsed.tool == "bash"
    assert parsed.specifier == "git push *"


def test_bash_parameter_rule() -> None:
    parsed = parse_rule("Bash(run_in_background:true)")

    assert parsed.kind == "param"
    assert parsed.param == "run_in_background"
    assert parsed.specifier == "true"


@pytest.mark.parametrize(
    ("text", "tool", "pattern"),
    [
        ("Read(./.env)", "read", ".env"),
        ("Read(./secrets/**)", "read", "secrets/**"),
        ("Edit(//etc/hosts)", "edit", "/etc/hosts"),
        ("Grep(src/**)", "grep", "src/**"),
        ("Glob(docs/**)", "find", "docs/**"),
        ("LS(.)", "ls", "."),
    ],
)
def test_path_rules_keep_the_tool(text: str, tool: str, pattern: str) -> None:
    parsed = parse_rule(text)

    assert parsed.kind == "path"
    assert parsed.tool == tool
    assert parsed.specifier == pattern


def test_home_path_is_expanded() -> None:
    parsed = parse_rule("Read(~/.ssh/**)")

    assert parsed.specifier == os.path.expanduser("~/.ssh/**")


def test_webfetch_domain_rule() -> None:
    parsed = parse_rule("WebFetch(domain:*.example.com)")

    assert parsed.kind == "domain"
    assert parsed.tool == "webfetch"
    assert parsed.specifier == "*.example.com"


def test_task_parameter_rule() -> None:
    parsed = parse_rule("Task(model:opus)")

    assert parsed.kind == "param"
    assert parsed.tool == "task"
    assert parsed.param == "model"
    assert parsed.specifier == "opus"


def test_task_agent_parameter_uses_the_project_field_name() -> None:
    parsed = parse_rule("Task(agent:explore)")

    assert parsed.kind == "param"
    assert parsed.tool == "task"
    assert parsed.param == "agent"
    assert parsed.specifier == "explore"


def test_parameter_rules_cannot_be_allowed() -> None:
    parsed = parse_rule("Bash(run_in_background:true)")

    with pytest.raises(PermissionRuleError, match="只能用于 ask 或 deny"):
        parsed.to_scoped("allow", "session")


def test_claude_display_names_normalize_to_project_tool_names() -> None:
    assert parse_rule("Read").tool == "read"
    assert parse_rule("Glob").tool == "find"
    assert parse_rule("Agent").tool == "task"


def test_rule_text_round_trips_canonical_forms() -> None:
    assert rule_text("bash", "git status *") == "Bash(git status *)"
    assert rule_text("bash", "*") == "Bash"
    assert rule_text("paths", ".env", tool="read") == "Read(.env)"
    assert rule_text("domains", "example.com", tool="webfetch") == ("WebFetch(domain:example.com)")
    assert rule_text("tools", "opus", tool="task", param="model") == "Task(model:opus)"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Bash(",
        "Bash()",
        "Read()",
        "WebFetch(example.com)",
        "Task(unknown:value)",
        "Bash!",
    ],
)
def test_invalid_rules_raise(text: str) -> None:
    with pytest.raises(PermissionRuleError):
        parse_rule(text)


def test_normalize_path_pattern_rejects_empty() -> None:
    with pytest.raises(PermissionRuleError):
        normalize_path_pattern("  ")
