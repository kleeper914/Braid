"""配置里的 ``permission``：取值、逐层累加、严格校验与语法错误的行列号。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from braid_coding_agent.config import ConfigError, load_config
from braid_coding_agent.permissions.engine import PermissionSettings


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def load(tmp_path: Path, *extra: Path, trust_project: bool = True) -> PermissionSettings:
    return load_config(
        agent_dir=tmp_path / "agent",
        cwd=str(tmp_path),
        extra_files=extra,
        env={},
        trust_project=trust_project,
    ).permission


def test_defaults_need_no_permission_table(tmp_path: Path) -> None:
    settings = load(tmp_path)

    assert settings.default == "ask"
    assert settings.mode == "default"
    assert settings.restriction == "normal"
    assert settings.rules == ()
    assert settings.reviewer.enabled is True
    assert settings.reviewer.model is None
    assert settings.reviewer.thinking_level == "minimal"
    assert settings.reviewer.max_evidence_files == 4


def test_permission_arrays_are_parsed(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "rules.json",
        {
            "permission": {
                "default": "deny",
                "mode": "auto",
                "approval_timeout_seconds": 12.5,
                "allow": ["Read", "mcp__github__*"],
                "ask": ["Bash(git push *)"],
                "deny": ["Bash(rm -rf *)", "Read(./.env)"],
            }
        },
    )

    settings = load(tmp_path, extra)

    assert settings.default == "deny"
    assert settings.mode == "auto"
    assert settings.approval_timeout_seconds == 12.5
    assert [(rule.effect, rule.text, rule.table, rule.tool) for rule in settings.rules] == [
        ("allow", "Read", "tools", None),
        ("allow", "mcp__github__*", "tools", None),
        ("ask", "Bash(git push *)", "bash", None),
        ("deny", "Bash(rm -rf *)", "bash", None),
        ("deny", "Read(./.env)", "paths", "read"),
    ]


def test_rules_accumulate_across_files(tmp_path: Path) -> None:
    write(
        tmp_path / "agent" / "settings.json",
        {"permission": {"allow": ["Bash(git status *)"]}},
    )
    write(
        tmp_path / ".braid" / "settings.json",
        {
            "permission": {
                "allow": ["Bash(git diff *)"],
                "deny": ["Read(./.env)"],
            }
        },
    )
    extra = write(tmp_path / "extra.json", {"permission": {"mode": "auto"}})

    settings = load(tmp_path, extra)

    assert settings.mode == "auto"
    assert {rule.text for rule in settings.rules} == {
        "Bash(git status *)",
        "Bash(git diff *)",
        "Read(./.env)",
    }


def test_untrusted_project_keeps_only_deny_rules(tmp_path: Path) -> None:
    write(
        tmp_path / "agent" / "settings.json",
        {"permission": {"mode": "auto", "default": "ask"}},
    )
    write(
        tmp_path / ".braid" / "settings.json",
        {
            "permission": {
                "mode": "full",
                "default": "allow",
                "allow": ["Bash(git status *)"],
                "ask": ["Bash(git push *)"],
                "deny": ["Read(./secrets/**)"],
            }
        },
    )

    settings = load(tmp_path, trust_project=False)

    assert settings.project_trusted is False
    assert settings.mode == "auto"
    assert settings.default == "ask"
    assert [(rule.effect, rule.text) for rule in settings.rules] == [("deny", "Read(./secrets/**)")]


def test_untrusted_project_still_validates_scalars(tmp_path: Path) -> None:
    write(
        tmp_path / ".braid" / "settings.json",
        {"permission": {"mode": "everything"}},
    )

    with pytest.raises(ConfigError, match="everything"):
        load(tmp_path, trust_project=False)


def test_unknown_permission_field_names_the_file_and_key(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.json", {"permission": {"defaults": "deny"}})

    with pytest.raises(ConfigError, match=r"rules\.json.*permission.*defaults"):
        load(tmp_path, extra)


def test_legacy_mode_names_fold_into_the_restriction_layer(tmp_path: Path) -> None:
    read_only = write(tmp_path / "read-only.json", {"permission": {"mode": "read-only"}})
    plan = write(tmp_path / "plan.json", {"permission": {"mode": "plan"}})

    read_only_settings = load(tmp_path, read_only)
    plan_settings = load(tmp_path, plan)

    assert (read_only_settings.mode, read_only_settings.restriction) == ("default", "read-only")
    assert (plan_settings.mode, plan_settings.restriction) == ("default", "plan")


def test_explicit_restriction_can_be_set_without_a_legacy_mode(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "restricted.json",
        {"permission": {"mode": "auto", "restriction": "read-only"}},
    )

    settings = load(tmp_path, extra)

    assert settings.mode == "auto"
    assert settings.restriction == "read-only"


def test_reviewer_settings_are_parsed(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "reviewer.json",
        {
            "permission": {
                "mode": "auto",
                "reviewer": {
                    "enabled": True,
                    "model": "faux/faux-1",
                    "thinking_level": "low",
                    "timeout_seconds": 12.5,
                    "context_messages": 8,
                    "max_context_chars": 9000,
                    "max_evidence_files": 2,
                    "max_evidence_bytes": 4096,
                },
            }
        },
    )

    reviewer = load(tmp_path, extra).reviewer

    assert reviewer.enabled is True
    assert reviewer.model == "faux/faux-1"
    assert reviewer.thinking_level == "low"
    assert reviewer.timeout_seconds == 12.5
    assert reviewer.context_messages == 8
    assert reviewer.max_context_chars == 9000
    assert reviewer.max_evidence_files == 2
    assert reviewer.max_evidence_bytes == 4096


def test_unknown_reviewer_field_is_rejected(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "reviewer.json",
        {"permission": {"reviewer": {"max_turns": 3}}},
    )

    with pytest.raises(ConfigError, match=r"reviewer.*max_turns"):
        load(tmp_path, extra)


def test_old_rule_tables_are_rejected(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.json", {"permission": {"bash": {"*": "deny"}}})

    with pytest.raises(ConfigError, match=r"permission.*bash"):
        load(tmp_path, extra)


def test_invalid_rule_names_the_file_and_index(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.json", {"permission": {"allow": ["Bash()"]}})

    with pytest.raises(ConfigError, match=r"permission\.allow\[0\]"):
        load(tmp_path, extra)


def test_parameter_rule_cannot_be_allowed(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "rules.json",
        {"permission": {"allow": ["Bash(run_in_background:true)"]}},
    )

    with pytest.raises(ConfigError, match=r"permission\.allow\[0\].*只能用于 ask 或 deny"):
        load(tmp_path, extra)


def test_invalid_mode_is_rejected(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.json", {"permission": {"mode": "everything"}})

    with pytest.raises(ConfigError, match=r"everything"):
        load(tmp_path, extra)


def test_rule_list_must_be_an_array(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.json", {"permission": {"allow": "Read"}})

    with pytest.raises(ConfigError, match=r"permission\.allow 必须是字符串数组"):
        load(tmp_path, extra)


def test_timeout_must_be_positive(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.json", {"permission": {"approval_timeout_seconds": 0}})

    with pytest.raises(ConfigError, match=r"approval_timeout_seconds"):
        load(tmp_path, extra)


def test_broken_json_reports_the_line_and_column(tmp_path: Path) -> None:
    extra = tmp_path / "rules.json"
    extra.write_text('{\n  "permission": {\n    "default": @\n  }\n}\n', encoding="utf-8")

    with pytest.raises(ConfigError, match=r"line 3"):
        load(tmp_path, extra)


def test_permission_does_not_disturb_retry_and_compaction(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "rules.json",
        {
            "retry": {"max_retries": 1},
            "compaction": {"reserve_tokens": 4096},
            "permission": {"default": "allow"},
        },
    )

    config = load_config(
        agent_dir=tmp_path / "agent", cwd=str(tmp_path), extra_files=(extra,), env={}
    )

    assert config.retry.max_retries == 1
    assert config.compaction.reserve_tokens == 4096
    assert config.permission.default == "allow"


def test_legacy_permission_toml_is_rejected(tmp_path: Path) -> None:
    legacy = tmp_path / ".braid" / "permissions.local.toml"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("version = 1\n", encoding="utf-8")

    with pytest.raises(ConfigError, match=r"permissions\.local\.toml"):
        load(tmp_path)
