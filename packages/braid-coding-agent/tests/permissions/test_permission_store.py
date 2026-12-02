"""运行时规则文件与项目信任记录。"""

from __future__ import annotations

from pathlib import Path

import pytest

from braid_coding_agent.permissions.model import ScopedRule
from braid_coding_agent.permissions.store import (
    PermissionStore,
    PermissionStoreError,
    load_rule_file,
    write_rule_file,
)


def store(tmp_path: Path) -> PermissionStore:
    return PermissionStore(agent_dir=tmp_path / "agent", cwd=str(tmp_path / "repo"))


def test_rule_file_round_trip(tmp_path: Path) -> None:
    current = store(tmp_path)
    rules = (
        ScopedRule("bash", "git status*", "allow", "project", str(current.project_path)),
        ScopedRule("paths", "secrets/**", "deny", "project", str(current.project_path)),
    )

    write_rule_file(current.project_path, mode="accept-edits", rules=rules)
    loaded = current.load_project(trusted=True)

    assert loaded.mode == "accept-edits"
    assert [(rule.table, rule.pattern, rule.effect) for rule in loaded.rules] == [
        ("bash", "git status*", "allow"),
        ("paths", "secrets/**", "deny"),
    ]


def test_append_replaces_the_same_pattern(tmp_path: Path) -> None:
    current = store(tmp_path)
    current.append_rule(
        ScopedRule("bash", "make test", "allow", "project", str(current.project_path))
    )
    current.append_rule(
        ScopedRule("bash", "make test", "deny", "project", str(current.project_path)),
        replace=True,
    )

    loaded = current.load_project(trusted=True)

    assert [(rule.pattern, rule.effect) for rule in loaded.rules] == [("make test", "deny")]


def test_append_conflict_requires_replace(tmp_path: Path) -> None:
    current = store(tmp_path)
    current.append_rule(
        ScopedRule("bash", "make test", "allow", "project", str(current.project_path))
    )

    with pytest.raises(PermissionStoreError, match="--force"):
        current.append_rule(
            ScopedRule("bash", "make test", "deny", "project", str(current.project_path))
        )

    loaded = current.load_project(trusted=True)
    assert loaded.rules[0].effect == "allow"


def test_remove_rule(tmp_path: Path) -> None:
    current = store(tmp_path)
    keep = ScopedRule("paths", "src/**", "allow", "project", str(current.project_path))
    drop = ScopedRule("paths", "secrets/**", "deny", "project", str(current.project_path))
    current.append_rule(keep)
    current.append_rule(drop)

    assert current.remove_rule(drop) is True
    loaded = current.load_project(trusted=True)

    assert [rule.pattern for rule in loaded.rules] == ["src/**"]
    assert current.remove_rule(drop) is False


def test_untrusted_load_keeps_only_deny(tmp_path: Path) -> None:
    current = store(tmp_path)
    write_rule_file(
        current.project_path,
        mode="full",
        rules=(
            ScopedRule("bash", "git status*", "allow", "project", ""),
            ScopedRule("paths", "secrets/**", "ask", "project", ""),
            ScopedRule("paths", ".env", "deny", "project", ""),
        ),
    )

    loaded = current.load_project(trusted=False)

    assert loaded.mode is None
    assert [(rule.pattern, rule.effect) for rule in loaded.rules] == [(".env", "deny")]


def test_project_trust_follows_the_config_fingerprint(tmp_path: Path) -> None:
    current = store(tmp_path)
    config = tmp_path / "repo" / ".braid" / "settings.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"permission": {"mode": "accept-edits"}}', encoding="utf-8")

    assert current.is_project_trusted() is False
    current.remember_project()
    assert current.is_project_trusted() is True

    config.write_text('{"permission": {"mode": "read-only"}}', encoding="utf-8")
    assert current.is_project_trusted() is False

    current.remember_project()
    assert current.is_project_trusted() is True
    current.append_rule(
        ScopedRule("bash", "make test", "allow", "project", str(current.project_path))
    )
    assert current.is_project_trusted() is True


def test_invalid_rule_file_is_rejected(tmp_path: Path) -> None:
    current = store(tmp_path)
    current.project_path.parent.mkdir(parents=True)

    current.project_path.write_text("version = 2\n", encoding="utf-8")
    with pytest.raises(PermissionStoreError, match="version"):
        current.load_project(trusted=True)

    current.project_path.write_text("version = 1\nunknown = true\n", encoding="utf-8")
    with pytest.raises(PermissionStoreError, match="unknown"):
        current.load_project(trusted=True)

    current.project_path.write_text(
        'version = 1\n\n[[rules]]\neffect = "allow"\ntable = "bash"\npattern = "a"\nunknown = 1\n',
        encoding="utf-8",
    )
    with pytest.raises(PermissionStoreError, match="unknown"):
        current.load_project(trusted=True)

    current.project_path.write_text(
        'version = 1\n\n[[rules]]\neffect = "allow"\ntable = "bash"\npattern = "a"\n\n'
        '[[rules]]\neffect = "deny"\ntable = "bash"\npattern = "a"\n',
        encoding="utf-8",
    )
    with pytest.raises(PermissionStoreError, match="重复"):
        current.load_project(trusted=True)


def test_patterns_with_quotes_round_trip(tmp_path: Path) -> None:
    current = store(tmp_path)
    pattern = 'echo "hello world"'
    write_rule_file(
        current.project_path,
        mode=None,
        rules=(ScopedRule("bash", pattern, "allow", "project", ""),),
    )

    loaded = load_rule_file(
        current.project_path,
        scope="project",
        source=str(current.project_path),
    )

    assert loaded.rules[0].pattern == pattern
