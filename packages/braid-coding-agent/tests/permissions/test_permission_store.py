"""JSON 运行时规则文件、默认规则与项目信任记录。"""

from __future__ import annotations

import json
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


def rule(text: str, effect: str, scope: str, source: str) -> ScopedRule:
    from braid_coding_agent.permissions.rules import parse_rule

    return parse_rule(text).to_scoped(effect, scope, source)


def test_rule_file_round_trip(tmp_path: Path) -> None:
    current = store(tmp_path)
    rules = (
        rule("Bash(git status *)", "allow", "project", str(current.project_path)),
        rule("Read(./secrets/**)", "deny", "project", str(current.project_path)),
    )

    write_rule_file(current.project_path, mode="auto", restriction="read-only", rules=rules)
    loaded = current.load_project(trusted=True)

    assert loaded.mode == "auto"
    assert loaded.restriction == "read-only"
    assert [(item.effect, item.text) for item in loaded.rules] == [
        ("allow", "Bash(git status *)"),
        ("deny", "Read(./secrets/**)"),
    ]


def test_rule_file_is_json_with_three_lists(tmp_path: Path) -> None:
    current = store(tmp_path)
    write_rule_file(
        current.project_path,
        mode=None,
        rules=(
            rule("Read", "allow", "project", ""),
            rule("Bash(git push *)", "ask", "project", ""),
            rule("Read(./.env)", "deny", "project", ""),
        ),
    )

    document = json.loads(current.project_path.read_text(encoding="utf-8"))

    assert document == {
        "version": 1,
        "allow": ["Read"],
        "ask": ["Bash(git push *)"],
        "deny": ["Read(./.env)"],
    }


def test_append_replaces_the_same_rule(tmp_path: Path) -> None:
    current = store(tmp_path)
    current.append_rule(rule("Bash(make test)", "allow", "project", ""))
    current.append_rule(rule("Bash(make test)", "deny", "project", ""), replace=True)

    loaded = current.load_project(trusted=True)

    assert [(item.text, item.effect) for item in loaded.rules] == [("Bash(make test)", "deny")]


def test_append_conflict_requires_replace(tmp_path: Path) -> None:
    current = store(tmp_path)
    current.append_rule(rule("Bash(make test)", "allow", "project", ""))

    with pytest.raises(PermissionStoreError, match="--force"):
        current.append_rule(rule("Bash(make test)", "deny", "project", ""))

    loaded = current.load_project(trusted=True)
    assert loaded.rules[0].effect == "allow"


def test_move_rule_between_effects(tmp_path: Path) -> None:
    current = store(tmp_path)
    current.append_rule(rule("Bash(git push *)", "ask", "project", ""))

    current.move_rule(rule("Bash(git push *)", "ask", "project", ""), "allow")
    loaded = current.load_project(trusted=True)

    assert [(item.text, item.effect) for item in loaded.rules] == [("Bash(git push *)", "allow")]


def test_remove_rule(tmp_path: Path) -> None:
    current = store(tmp_path)
    keep = rule("Read(./src/**)", "allow", "project", "")
    drop = rule("Read(./secrets/**)", "deny", "project", "")
    current.append_rule(keep)
    current.append_rule(drop)

    assert current.remove_rule(drop) is True
    loaded = current.load_project(trusted=True)

    assert [item.text for item in loaded.rules] == ["Read(./src/**)"]
    assert current.remove_rule(drop) is False


def test_untrusted_load_keeps_only_deny(tmp_path: Path) -> None:
    current = store(tmp_path)
    write_rule_file(
        current.project_path,
        mode="full",
        rules=(
            rule("Bash(git status *)", "allow", "project", ""),
            rule("Read(./secrets/**)", "ask", "project", ""),
            rule("Read(./.env)", "deny", "project", ""),
        ),
    )

    loaded = current.load_project(trusted=False)

    assert loaded.mode is None
    assert [(item.text, item.effect) for item in loaded.rules] == [("Read(./.env)", "deny")]


def test_ensure_defaults_writes_once(tmp_path: Path) -> None:
    current = store(tmp_path)

    first = current.ensure_defaults()
    document = json.loads(current.global_path.read_text(encoding="utf-8"))
    second = current.ensure_defaults()

    assert current.global_path.name == "permissions.json"
    assert document["allow"]
    assert document["ask"]
    assert document["deny"]
    assert len(first.rules) == len(second.rules)


def test_project_trust_follows_the_config_fingerprint(tmp_path: Path) -> None:
    current = store(tmp_path)
    config = tmp_path / "repo" / ".braid" / "settings.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"permission": {"mode": "auto"}}', encoding="utf-8")

    assert current.is_project_trusted() is False
    current.remember_project()
    assert current.is_project_trusted() is True

    config.write_text('{"permission": {"mode": "full"}}', encoding="utf-8")
    assert current.is_project_trusted() is False

    current.remember_project()
    assert current.is_project_trusted() is True
    current.append_rule(rule("Bash(make test)", "allow", "project", ""))
    assert current.is_project_trusted() is True


def test_invalid_rule_file_is_rejected(tmp_path: Path) -> None:
    current = store(tmp_path)
    current.project_path.parent.mkdir(parents=True)

    current.project_path.write_text(json.dumps({"version": 2}), encoding="utf-8")
    with pytest.raises(PermissionStoreError, match="version"):
        current.load_project(trusted=True)

    current.project_path.write_text(json.dumps({"version": 1, "unknown": True}), encoding="utf-8")
    with pytest.raises(PermissionStoreError, match="unknown"):
        current.load_project(trusted=True)

    current.project_path.write_text(
        json.dumps({"version": 1, "allow": ["Bash()"]}), encoding="utf-8"
    )
    with pytest.raises(PermissionStoreError, match="allow"):
        current.load_project(trusted=True)

    current.project_path.write_text(
        json.dumps({"version": 1, "allow": ["Read", "Read"]}), encoding="utf-8"
    )
    with pytest.raises(PermissionStoreError, match="重复"):
        current.load_project(trusted=True)


def test_patterns_with_quotes_round_trip(tmp_path: Path) -> None:
    current = store(tmp_path)
    item = rule('Bash(echo "hello world")', "allow", "project", "")
    write_rule_file(current.project_path, mode=None, rules=(item,))

    loaded = load_rule_file(
        current.project_path,
        scope="project",
        source=str(current.project_path),
    )

    assert loaded.rules[0].pattern == 'echo "hello world"'
