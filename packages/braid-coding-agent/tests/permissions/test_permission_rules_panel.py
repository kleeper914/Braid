"""``/permission-rules`` 权限面板：三类规则的增删、换类与作用域。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from braid_coding_agent.permissions.engine import PermissionEngine, PermissionSettings
from braid_coding_agent.permissions.panel import (
    PermissionRulesError,
    PermissionRulesPanel,
)
from braid_coding_agent.permissions.store import PermissionStore


def build(tmp_path: Path, *, trusted: bool = True) -> tuple[PermissionEngine, PermissionStore]:
    repo = tmp_path / "repo"
    (repo / ".braid").mkdir(parents=True)
    (repo / ".braid" / "settings.json").write_text("{}", encoding="utf-8")
    store = PermissionStore(agent_dir=tmp_path / "agent", cwd=str(repo))
    if trusted:
        store.remember_project()
    engine = PermissionEngine(
        settings=PermissionSettings(mode="full", default="ask", project_trusted=trusted),
        cwd=str(repo),
        store=store,
    )
    return engine, store


def test_panel_adds_a_project_rule_and_writes_json(tmp_path: Path) -> None:
    engine, store = build(tmp_path)
    panel = PermissionRulesPanel(engine, store)

    message = panel.command("deny Read(./secrets/**)")

    assert "已写入项目规则" in message
    document = json.loads(store.project_path.read_text(encoding="utf-8"))
    assert document["deny"] == ["Read(./secrets/**)"]
    assert any(rule.text == "Read(./secrets/**)" for rule in engine.rules)


def test_panel_moves_a_rule_between_lists(tmp_path: Path) -> None:
    engine, store = build(tmp_path)
    panel = PermissionRulesPanel(engine, store)
    panel.command("ask Bash(git push *)")
    panel.set_effect("allow")
    panel.move_selected("allow")

    document = json.loads(store.project_path.read_text(encoding="utf-8"))

    assert document["ask"] in ([], None)
    assert document["allow"] == ["Bash(git push *)"]


def test_panel_remove_selected_row(tmp_path: Path) -> None:
    engine, store = build(tmp_path)
    panel = PermissionRulesPanel(engine, store)
    panel.command("allow Read")

    message = panel.command("remove Read")

    assert "已删除" in message
    document = json.loads(store.project_path.read_text(encoding="utf-8"))
    assert document["allow"] == []


def test_panel_session_scope_does_not_touch_files(tmp_path: Path) -> None:
    engine, store = build(tmp_path)
    panel = PermissionRulesPanel(engine, store)
    panel.set_scope("session")
    panel.command("allow Bash(make test)")

    assert not store.project_path.exists()
    assert any(rule.scope == "session" for rule in engine.rules)


def test_panel_refuses_project_scope_without_trust(tmp_path: Path) -> None:
    engine, store = build(tmp_path, trusted=False)
    panel = PermissionRulesPanel(engine, store)

    with pytest.raises(PermissionRulesError, match="尚未信任"):
        panel.set_scope("project")


def test_panel_cycle_skips_project_without_trust(tmp_path: Path) -> None:
    engine, store = build(tmp_path, trusted=False)
    panel = PermissionRulesPanel(engine, store)

    panel.cycle_scope()

    assert panel.scope == "global"


def test_panel_view_lists_effects_and_hints(tmp_path: Path) -> None:
    engine, store = build(tmp_path)
    panel = PermissionRulesPanel(engine, store)
    panel.command("allow Read")
    panel.command("deny Read(./.env)")

    view = panel.view(10)

    assert any("allow" in line and "Read" in line for line in view.lines)
    assert any("deny" in line and "Read(./.env)" in line for line in view.lines)
    assert "打开" not in view.hint
