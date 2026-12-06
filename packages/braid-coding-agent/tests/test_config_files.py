"""配置文件的版本检查、模板与旧目录搬迁。

``config_version`` 记录文件格式版本。这一组用例固定四件事：缺失版本按当前版本
处理、未来版本直接失败、模板能被完整读取、旧布局里有同名文件时整体停下。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from braid_coding_agent.config import ConfigError, load_config
from braid_coding_agent.config_files import (
    CONFIG_FILE_NAME,
    CURRENT_CONFIG_VERSION,
    ConfigFileError,
    apply_legacy_moves,
    document_version,
    file_version,
    legacy_dir_has_entries,
    plan_legacy_moves,
    template_text,
)


def test_missing_version_means_current() -> None:
    assert document_version({"retry": {"enabled": True}}, where="probe") == (CURRENT_CONFIG_VERSION)


@pytest.mark.parametrize("value", [True, 0, -1, "1"])
def test_version_must_be_positive_integer(value: object) -> None:
    with pytest.raises(ConfigFileError, match="config_version"):
        document_version({"config_version": value}, where="probe")


def test_future_version_is_refused() -> None:
    with pytest.raises(ConfigFileError, match="高于本程序支持"):
        document_version(
            {"config_version": CURRENT_CONFIG_VERSION + 1},
            where="probe",
        )


def test_template_is_json_and_declares_current_version() -> None:
    parsed = json.loads(template_text())

    assert parsed["config_version"] == CURRENT_CONFIG_VERSION
    reviewer = parsed["permission"]["reviewer"]
    assert reviewer["enabled"] is True
    assert reviewer["model"] is None
    assert reviewer["thinking_level"] == "minimal"
    assert parsed["sandbox"]["mode"] == "workspace-write"


def test_template_loads_through_the_config_loader(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    agent_dir.mkdir()
    (agent_dir / CONFIG_FILE_NAME).write_text(template_text(), encoding="utf-8")

    config = load_config(agent_dir=agent_dir, cwd=str(tmp_path), env={})

    assert config.config_version == CURRENT_CONFIG_VERSION
    assert config.default_model is None
    assert config.permission.mode == "default"
    assert config.permission.reviewer.enabled is True
    assert config.permission.reviewer.thinking_level == "minimal"


def test_loader_refuses_future_config_version(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    agent_dir.mkdir()
    (agent_dir / CONFIG_FILE_NAME).write_text(
        json.dumps({"config_version": CURRENT_CONFIG_VERSION + 1}),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="高于本程序支持"):
        load_config(agent_dir=agent_dir, cwd=str(tmp_path), env={})


def test_loader_refuses_legacy_toml_file(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    agent_dir.mkdir()
    (agent_dir / "config.toml").write_text(
        'default_model = "deepseek/deepseek-flash"\n',
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="TOML 配置支持已移除"):
        load_config(agent_dir=agent_dir, cwd=str(tmp_path), env={})


def test_legacy_moves_report_conflicts(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    legacy = agent_dir / "agent"
    legacy.mkdir(parents=True)
    (legacy / CONFIG_FILE_NAME).write_text("{}", encoding="utf-8")
    (legacy / "skills").mkdir()
    (legacy / "AGENTS.md").write_text("旧的规则\n", encoding="utf-8")
    (agent_dir / "AGENTS.md").write_text("新的规则\n", encoding="utf-8")

    moves, conflicts = plan_legacy_moves(agent_dir)

    assert [move.source.name for move in moves] == [CONFIG_FILE_NAME, "skills"]
    assert len(conflicts) == 1
    assert "AGENTS.md" in conflicts[0]


def test_legacy_moves_keep_the_old_directory(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    legacy = agent_dir / "agent"
    legacy.mkdir(parents=True)
    (legacy / CONFIG_FILE_NAME).write_text("{}", encoding="utf-8")

    moves, conflicts = plan_legacy_moves(agent_dir)
    assert conflicts == ()
    moved = apply_legacy_moves(moves)

    assert moved == (agent_dir / CONFIG_FILE_NAME,)
    assert (agent_dir / CONFIG_FILE_NAME).is_file()
    assert legacy.is_dir()  # 目录本身留给用户删
    assert not legacy_dir_has_entries(agent_dir)


def test_file_version_returns_none_for_missing_file(tmp_path: Path) -> None:
    assert file_version(tmp_path / "nope.json") is None
