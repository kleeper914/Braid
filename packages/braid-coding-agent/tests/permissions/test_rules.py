"""纯规则的边界：复合命令、绝对路径、符号链接、维度之间的严重程度。"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

from braid_ai.types import JsonValue
from braid_coding_agent.permissions.engine import (
    PermissionDecision,
    PermissionSettings,
    build_request,
    evaluate_rules,
    proposal_for,
)

CWD = "/workspace/project"


def rules(**kwargs: object) -> PermissionSettings:
    values: dict[str, object] = {"mode": "full", "default": "ask"}
    values.update(kwargs)
    return PermissionSettings(**values)  # type: ignore[arg-type]


def decide(
    tool: str, args: Mapping[str, JsonValue], settings: PermissionSettings
) -> PermissionDecision:
    return evaluate_rules(settings, build_request(tool, "call_1", args, CWD))


def test_compound_command_denies_when_any_segment_denies() -> None:
    settings = rules(bash=MappingProxyType({"git status*": "allow", "rm -rf *": "deny"}))

    decision = decide("bash", {"command": "git status && rm -rf build"}, settings)

    assert decision.action == "deny"
    assert "rm -rf" in decision.rule


def test_compound_command_asks_when_a_segment_has_no_allow() -> None:
    settings = rules(
        mode="accept-edits",
        bash=MappingProxyType({"git status*": "allow"}),
    )

    decision = decide("bash", {"command": "git status && echo hi"}, settings)

    assert decision.action == "ask"


def test_absolute_program_matches_deny_by_basename() -> None:
    settings = rules(bash=MappingProxyType({"rm -rf *": "deny"}))

    decision = decide("bash", {"command": "/bin/rm -rf build"}, settings)

    assert decision.action == "deny"


def test_allow_does_not_fall_back_to_basename() -> None:
    settings = rules(
        mode="accept-edits",
        bash=MappingProxyType({"git status*": "allow"}),
    )

    decision = decide("bash", {"command": "/tmp/evil/git status"}, settings)

    assert decision.action == "ask"


def test_dynamic_command_asks_even_with_a_broad_allow() -> None:
    settings = rules(bash=MappingProxyType({"bash*": "allow"}))

    decision = decide("bash", {"command": "bash -c 'git status'"}, settings)

    assert decision.action == "ask"


def test_full_mode_does_not_relax_an_explicit_ask() -> None:
    settings = rules(mode="full", default="ask", bash=MappingProxyType({"*": "ask"}))

    decision = decide("bash", {"command": "echo hi"}, settings)

    assert decision.action == "ask"
    assert decision.rule == "bash:*"


def test_accept_edits_does_not_relax_an_explicit_ask_on_a_write() -> None:
    settings = rules(
        mode="accept-edits",
        default="ask",
        paths=MappingProxyType({"src/**": "ask"}),
    )

    decision = decide("write", {"path": "src/a.py", "content": "x"}, settings)

    assert decision.action == "ask"


def test_accept_edits_relaxes_the_default_write() -> None:
    settings = rules(mode="accept-edits", default="ask")

    decision = decide("write", {"path": "a.py", "content": "x"}, settings)

    assert decision.action == "allow"


def test_tool_deny_cannot_be_overridden_by_a_specific_bash_allow() -> None:
    settings = rules(
        tools=MappingProxyType({"bash": "deny"}),
        bash=MappingProxyType({"git status*": "allow"}),
    )

    decision = decide("bash", {"command": "git status"}, settings)

    assert decision.action == "deny"


def test_external_read_asks_even_when_the_tool_is_allowed() -> None:
    settings = rules(default="allow", tools=MappingProxyType({"read": "allow"}))

    decision = decide("read", {"path": "/etc/hosts"}, settings)

    assert decision.action == "ask"
    assert "external_directory" in decision.rule


def test_symlink_target_is_checked_against_path_rules(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    workspace = tmp_path / "repo"
    workspace.mkdir()
    link = workspace / "link.txt"
    link.symlink_to(outside)

    request = build_request("read", "call_1", {"path": "link.txt"}, str(workspace))
    settings = rules(
        default="allow",
        paths=MappingProxyType({"**/outside.txt": "deny"}),
    )
    decision = evaluate_rules(settings, request)

    assert str(outside) in request.real_paths
    assert decision.action == "deny"


def test_symlinked_cwd_does_not_mark_inside_paths_external(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.txt").write_text("x", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)

    request = build_request("read", "call_1", {"path": "a.txt"}, str(link))

    assert request.external is False


def test_compound_command_has_no_project_proposal() -> None:
    request = build_request("bash", "call_1", {"command": "git status && echo hi"}, CWD)

    assert len(request.segments) == 2
    assert proposal_for(request) is None


def test_dynamic_command_has_no_project_proposal() -> None:
    request = build_request("bash", "call_1", {"command": "bash -c 'git status'"}, CWD)

    assert request.dynamic is True
    assert proposal_for(request) is None


def test_single_command_has_an_exact_project_proposal() -> None:
    request = build_request("bash", "call_1", {"command": "echo hi"}, CWD)

    proposal = proposal_for(request)

    assert proposal is not None
    assert proposal.table == "bash"
    assert proposal.pattern == "echo hi"


def test_compound_command_fingerprint_uses_the_full_command() -> None:
    request = build_request("bash", "call_1", {"command": "git status && echo hi"}, CWD)

    assert request.fingerprint == "bash:git status && echo hi"


def test_single_command_fingerprint_keeps_the_two_word_family() -> None:
    request = build_request("bash", "call_1", {"command": "git status --short"}, CWD)

    assert request.fingerprint == "bash:git status"
