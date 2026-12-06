"""``/permission`` 的参数解析与执行。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from braid_ai.cancel import CancelToken
from braid_coding_agent.permissions.command import (
    PermissionCommandError,
    PermissionCommandResult,
    execute_permission_command,
    parse_permission_command,
)
from braid_coding_agent.permissions.engine import PermissionEngine, PermissionSettings
from braid_coding_agent.permissions.model import (
    ApprovalAnswer,
    PermissionPrompt,
    PermissionSandboxSummary,
    ReviewerSettings,
    ScopedRule,
)
from braid_coding_agent.permissions.store import PermissionStore


@pytest.mark.parametrize(
    ("text", "verb"),
    [
        ("", "status"),
        ("show", "show"),
        ("show bash", "show"),
        ("mode", "mode"),
        ("mode auto", "mode"),
        ('allow bash "git status*"', "allow"),
        ("ask paths secrets/**", "ask"),
        ("deny domains *.example.com", "deny"),
        ('remove bash "git status*"', "remove"),
        ("reset", "reset"),
        ("reset project --yes", "reset"),
        ("trust", "trust"),
        ("trust --revoke", "trust"),
    ],
)
def test_parse_accepts_valid_commands(text: str, verb: str) -> None:
    command = parse_permission_command(text)

    assert command.verb == verb


def test_parse_reads_flags_and_patterns() -> None:
    command = parse_permission_command('allow bash "git status*" --project --force')

    assert command.table == "bash"
    assert command.pattern == "git status*"
    assert command.scope == "project"
    assert command.force is True


@pytest.mark.parametrize(
    "text",
    [
        "bogus",
        "show foo",
        "mode turbo",
        "allow bash",
        "allow foo bar",
        "allow bash x --project --global",
        'allow bash "unclosed',
        "reset builtin",
    ],
)
def test_parse_rejects_invalid_input(text: str) -> None:
    with pytest.raises(PermissionCommandError):
        parse_permission_command(text)


def test_session_rule_takes_effect_without_asking(tmp_path: Path) -> None:
    engine, store = build(tmp_path)

    result = run('allow bash "make test*"', engine, store)
    decision = asyncio.run(engine.authorize("bash", "call_1", {"command": "make test"}))

    assert "已添加会话规则" in text(result)
    assert decision.action == "allow"


def test_mode_switch_and_listing(tmp_path: Path) -> None:
    engine, store = build(tmp_path)

    changed = run("mode auto", engine, store)
    listed = run("mode", engine, store)

    assert engine.settings.mode == "auto"
    assert "auto" in text(changed)
    assert "当前：auto" in text(listed)
    assert "default" in text(listed)
    assert "full" in text(listed)


def test_show_groups_rules_by_source(tmp_path: Path) -> None:
    engine, store = build(tmp_path)
    engine.add_rule(ScopedRule("bash", "make test*", "allow", "session", "session"))

    result = run("show bash", engine, store)

    assert "[内置]" in text(result)
    assert "[会话]" in text(result)
    assert "make test*" in text(result)


def test_reset_session_clears_rules_and_approvals(tmp_path: Path) -> None:
    engine, store = build(tmp_path)
    engine.add_rule(ScopedRule("bash", "make test*", "allow", "session", "session"))

    result = run("reset", engine, store)

    assert "已清空本会话批准" in text(result)
    assert not any(rule.scope == "session" for rule in engine.rules)


def test_project_rule_is_written_and_loaded(tmp_path: Path) -> None:
    engine, store = build(tmp_path, project_trusted=True)
    write_project_config(tmp_path)
    store.remember_project()

    result = run('allow paths "secrets/**" --project', engine, store)

    assert "已写入项目规则" in text(result)
    assert store.project_path.is_file()
    assert any(rule.scope == "project" and rule.pattern == "secrets/**" for rule in engine.rules)
    loaded = store.load_project(trusted=True)
    assert [(rule.pattern, rule.effect) for rule in loaded.rules] == [("secrets/**", "allow")]


def test_untrusted_project_refuses_writes(tmp_path: Path) -> None:
    engine, store = build(tmp_path, project_trusted=False)

    result = run('allow paths "secrets/**" --project', engine, store)

    assert "尚未信任" in text(result)
    assert not store.project_path.exists()


def test_remove_session_rule_shadowing_a_builtin(tmp_path: Path) -> None:
    engine, store = build(tmp_path)
    engine.add_rule(ScopedRule("bash", "rm -rf *", "ask", "session", "session"))

    result = run('remove bash "rm -rf *"', engine, store)

    assert "已删除会话规则" in text(result)
    assert any(rule.scope == "builtin" and rule.pattern == "rm -rf *" for rule in engine.rules)


def test_remove_refuses_a_config_file_rule(tmp_path: Path) -> None:
    engine, store = build(
        tmp_path,
        rules=(ScopedRule("bash", "make test*", "allow", "global", "/repo/.braid/settings.json"),),
    )

    result = run('remove bash "make test*"', engine, store)

    assert "请直接编辑" in text(result)


def test_remove_deletes_a_runtime_rule(tmp_path: Path) -> None:
    engine, store = build(tmp_path, project_trusted=True)
    write_project_config(tmp_path)
    store.remember_project()
    run('allow paths "secrets/**" --project', engine, store)

    result = run('remove paths "secrets/**" --project', engine, store)

    assert "已删除项目规则" in text(result)
    assert not any(rule.scope == "project" for rule in engine.rules)


def test_reset_project_keeps_config_rules(tmp_path: Path) -> None:
    engine, store = build(
        tmp_path,
        project_trusted=True,
        rules=(
            ScopedRule(
                "bash",
                "make test*",
                "allow",
                "project",
                "/repo/.braid/settings.json",
            ),
        ),
    )
    write_project_config(tmp_path)
    store.remember_project()
    run('allow paths "secrets/**" --project', engine, store)

    result = run("reset project --yes", engine, store)

    assert "已清空项目运行时规则" in text(result)
    assert any(rule.pattern == "make test*" for rule in engine.rules)
    assert not any(rule.pattern == "secrets/**" for rule in engine.rules)


def test_trust_and_revoke(tmp_path: Path) -> None:
    engine, store = build(tmp_path, project_trusted=False)
    write_project_config(tmp_path)

    granted = run("trust", engine, store)
    assert "已信任项目" in text(granted)
    assert store.is_project_trusted() is True
    assert engine.settings.project_trusted is True

    revoked = run("trust --revoke", engine, store)
    assert "已撤销项目信任" in text(revoked)
    assert store.is_project_trusted() is False
    assert engine.settings.project_trusted is False


def test_status_lists_the_full_permission_environment(tmp_path: Path) -> None:
    async def approval(prompt: PermissionPrompt, signal: CancelToken | None) -> ApprovalAnswer:
        del prompt, signal
        return ApprovalAnswer(scope="session")

    engine, store = build(
        tmp_path,
        mode="default",
        reviewer=ReviewerSettings(model="reviewer-model", thinking_level="minimal"),
    )
    engine.bind_sandbox_summary(
        lambda: PermissionSandboxSummary(
            mode="workspace-write",
            backend="seatbelt",
            filesystem="workspace-write",
            network="proxy",
            proxy="socks5://127.0.0.1:9",
            note="代理只放行模型与包管理器域名",
        )
    )
    engine.set_approval_handler(approval)
    asyncio.run(engine.authorize("webfetch", "call_1", {"url": "https://example.com/docs"}))

    output = text(run("", engine, store))

    assert "可用模式" in output
    assert "Reviewer（auto 模式）：启用" in output
    assert "reviewer-model" in output
    assert "沙箱边界：workspace-write · seatbelt" in output
    assert "代理 socks5://127.0.0.1:9" in output
    assert "沙箱注意：代理只放行模型与包管理器域名" in output
    assert "规则明细" in output
    assert "[内置]" in output
    assert "本会话已批准 1 类操作" in output
    assert "最近判定（1 条）" in output
    assert "风险 medium" in output


def build(tmp_path: Path, **overrides: object) -> tuple[PermissionEngine, PermissionStore]:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = PermissionStore(agent_dir=tmp_path / "agent", cwd=str(repo))
    values: dict[str, object] = {"mode": "full", "default": "ask"}
    values.update(overrides)
    engine = PermissionEngine(
        settings=PermissionSettings(**values),  # type: ignore[arg-type]
        cwd=str(repo),
        store=store,
    )
    return engine, store


def run(text: str, engine: PermissionEngine, store: PermissionStore) -> PermissionCommandResult:
    return execute_permission_command(parse_permission_command(text), engine, store)


def text(result: PermissionCommandResult) -> str:
    return "\n".join(value for _, value in result.lines)


def write_project_config(tmp_path: Path) -> None:
    config = tmp_path / "repo" / ".braid" / "settings.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('{"permission": {"mode": "auto"}}', encoding="utf-8")
