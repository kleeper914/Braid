"""配置里的 ``permission``：取值、逐键合并、严格校验与语法错误的行列号。

权限规则表与 ``instructions`` 不同：两份配置文件各写一条规则应当累加，
项目配置不该把全局配置里那条 ``~/.ssh/** = deny`` 抹掉。
"""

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
    assert settings.mode == "full"
    assert settings.tools == {}
    assert settings.bash == {}
    assert settings.paths == {}


def test_permission_table_is_parsed(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "rules.json",
        {
            "permission": {
                "default": "deny",
                "mode": "accept-edits",
                "approval_timeout_seconds": 12.5,
                "tools": {"read": "allow", "mcp__*": "ask"},
                "bash": {
                    "*": "ask",
                    "git status*": "allow",
                    "rm -rf *": "deny",
                },
                "paths": {"~/.ssh/**": "deny", "**/.env": "ask"},
            }
        },
    )

    settings = load(tmp_path, extra)

    assert settings.default == "deny"
    assert settings.mode == "accept-edits"
    assert settings.approval_timeout_seconds == 12.5
    assert dict(settings.tools) == {"read": "allow", "mcp__*": "ask"}
    assert dict(settings.bash) == {
        "*": "ask",
        "git status*": "allow",
        "rm -rf *": "deny",
    }
    assert dict(settings.paths) == {"~/.ssh/**": "deny", "**/.env": "ask"}


def test_rule_tables_merge_key_by_key_across_files(tmp_path: Path) -> None:
    write(
        tmp_path / "agent" / "settings.json",
        {
            "permission": {
                "bash": {"*": "ask", "git status*": "allow"},
            }
        },
    )
    write(
        tmp_path / ".braid" / "settings.json",
        {
            "permission": {
                "bash": {"git status*": "ask", "rm -rf *": "deny"},
                "paths": {"~/.ssh/**": "deny"},
            }
        },
    )
    extra = write(
        tmp_path / "extra.json",
        {"permission": {"mode": "read-only"}},
    )

    settings = load(tmp_path, extra)

    assert settings.mode == "read-only"
    assert dict(settings.bash) == {
        "*": "ask",
        "git status*": "ask",
        "rm -rf *": "deny",
    }
    assert dict(settings.paths) == {"~/.ssh/**": "deny"}


def test_untrusted_project_keeps_only_deny_rules(tmp_path: Path) -> None:
    write(
        tmp_path / "agent" / "settings.json",
        {"permission": {"mode": "accept-edits", "default": "ask"}},
    )
    write(
        tmp_path / ".braid" / "settings.json",
        {
            "permission": {
                "mode": "full",
                "default": "allow",
                "bash": {"git status*": "allow", "rm -rf *": "deny"},
                "paths": {"secrets/**": "ask"},
            }
        },
    )

    settings = load(tmp_path, trust_project=False)

    assert settings.project_trusted is False
    assert settings.mode == "accept-edits"
    assert settings.default == "ask"
    assert dict(settings.bash) == {"rm -rf *": "deny"}
    assert dict(settings.paths) == {}
    assert [(rule.table, rule.pattern, rule.effect) for rule in settings.rules] == [
        ("bash", "rm -rf *", "deny")
    ]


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


def test_unknown_rule_table_names_the_file_and_key(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.json", {"permission": {"command": {"*": "deny"}}})

    with pytest.raises(ConfigError, match=r"rules\.json.*permission.*command"):
        load(tmp_path, extra)


def test_invalid_action_names_the_rule_key(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.json", {"permission": {"bash": {"*": "allwo"}}})

    with pytest.raises(ConfigError, match=r"permission\.bash\.\*.*allwo"):
        load(tmp_path, extra)


def test_invalid_mode_is_rejected(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.json", {"permission": {"mode": "everything"}})

    with pytest.raises(ConfigError, match=r"everything"):
        load(tmp_path, extra)


def test_rule_table_must_be_a_table(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.json", {"permission": {"bash": "allow"}})

    with pytest.raises(ConfigError, match=r"permission\.bash 必须是 JSON 对象"):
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
