"""配置里的 ``[permission]``：取值、逐键合并、严格校验与语法错误的行号。

权限规则表与 ``instructions`` 不同：两份配置文件各写一条规则应当累加，
项目配置不该把全局配置里那条 ``~/.ssh/** = deny`` 抹掉。
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from braid_coding_agent.config import ConfigError, load_config
from braid_coding_agent.permissions.engine import PermissionSettings


def write(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")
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
        tmp_path / "rules.toml",
        """
        [permission]
        default = "deny"
        mode = "accept-edits"
        approval_timeout_seconds = 12.5

        [permission.tools]
        read = "allow"
        "mcp__*" = "ask"

        [permission.bash]
        "*" = "ask"
        "git status*" = "allow"
        "rm -rf *" = "deny"

        [permission.paths]
        "~/.ssh/**" = "deny"
        "**/.env" = "ask"
        """,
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
        tmp_path / "agent" / "config.toml",
        """
        [permission.bash]
        "*" = "ask"
        "git status*" = "allow"
        """,
    )
    write(
        tmp_path / ".braid" / "config.toml",
        """
        [permission.bash]
        "git status*" = "ask"
        "rm -rf *" = "deny"

        [permission.paths]
        "~/.ssh/**" = "deny"
        """,
    )
    extra = write(
        tmp_path / "extra.toml",
        """
        [permission]
        mode = "read-only"
        """,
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
        tmp_path / "agent" / "config.toml",
        """
        [permission]
        mode = "accept-edits"
        default = "ask"
        """,
    )
    write(
        tmp_path / ".braid" / "config.toml",
        """
        [permission]
        mode = "full"
        default = "allow"

        [permission.bash]
        "git status*" = "allow"
        "rm -rf *" = "deny"

        [permission.paths]
        "secrets/**" = "ask"
        """,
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
        tmp_path / ".braid" / "config.toml",
        """
        [permission]
        mode = "everything"
        """,
    )

    with pytest.raises(ConfigError, match="everything"):
        load(tmp_path, trust_project=False)


def test_unknown_permission_field_names_the_file_and_key(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.toml", '[permission]\ndefaults = "deny"\n')

    with pytest.raises(ConfigError, match=r"rules\.toml.*permission.*defaults"):
        load(tmp_path, extra)


def test_unknown_rule_table_names_the_file_and_key(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.toml", '[permission]\ncommand = {"*" = "deny"}\n')

    with pytest.raises(ConfigError, match=r"rules\.toml.*permission.*command"):
        load(tmp_path, extra)


def test_invalid_action_names_the_rule_key(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.toml", '[permission.bash]\n"*" = "allwo"\n')

    with pytest.raises(ConfigError, match=r"permission\.bash\.\*.*allwo"):
        load(tmp_path, extra)


def test_invalid_mode_is_rejected(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.toml", '[permission]\nmode = "everything"\n')

    with pytest.raises(ConfigError, match=r"everything"):
        load(tmp_path, extra)


def test_rule_table_must_be_a_table(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.toml", '[permission]\nbash = "allow"\n')

    with pytest.raises(ConfigError, match=r"permission\.bash 必须是一个表"):
        load(tmp_path, extra)


def test_timeout_must_be_positive(tmp_path: Path) -> None:
    extra = write(tmp_path / "rules.toml", "[permission]\napproval_timeout_seconds = 0\n")

    with pytest.raises(ConfigError, match=r"approval_timeout_seconds"):
        load(tmp_path, extra)


def test_broken_toml_reports_the_line_number(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "rules.toml",
        """
        [permission]
        default = "ask"
        broken = @
        """,
    )

    with pytest.raises(ConfigError, match=r"第 3 行"):
        load(tmp_path, extra)


def test_permission_does_not_disturb_retry_and_compaction(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "rules.toml",
        """
        [retry]
        max_retries = 1

        [compaction]
        reserve_tokens = 4096

        [permission]
        default = "allow"
        """,
    )

    config = load_config(
        agent_dir=tmp_path / "agent", cwd=str(tmp_path), extra_files=(extra,), env={}
    )

    assert config.retry.max_retries == 1
    assert config.compaction.reserve_tokens == 4096
    assert config.permission.default == "allow"
