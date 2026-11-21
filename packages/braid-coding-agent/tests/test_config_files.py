"""配置文件的版本戳、迁移与旧目录搬迁。

``config_version`` 是文件格式的版本。这一组用例固定三件事：迁移在文本上做并保住
注释与字段顺序、迁移幂等、旧布局里有同名文件时整体停下。
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from braid_coding_agent.config import ConfigError, load_config
from braid_coding_agent.config_files import (
    CONFIG_FILE_NAME,
    CURRENT_CONFIG_VERSION,
    ConfigFileError,
    apply_legacy_moves,
    file_version,
    legacy_dir_has_entries,
    migrate_text,
    migration_steps,
    plan_legacy_moves,
    read_version,
    template_text,
)

LEGACY_TEXT = textwrap.dedent(
    """\
    # 我手写的配置：注释与顺序都要保住
    default_model = "deepseek/deepseek-flash"

    [retry]
    max_retries = 1   # 只重试一次

    [providers.local]
    base_url = "http://127.0.0.1:11434/v1"
    api_key = "ollama"

    [models."local/llama"]
    context_window = 8192
    max_tokens = 1024
    """
)


def test_read_version_defaults_to_zero() -> None:
    assert read_version("[retry]\nenabled = true\n", where="probe") == 0


def test_read_version_rejects_non_integer() -> None:
    with pytest.raises(ConfigFileError, match="config_version"):
        read_version('config_version = "1"\n', where="probe")


def test_migration_stamps_version_and_keeps_every_other_byte() -> None:
    migrated, applied = migrate_text(LEGACY_TEXT, where="probe")

    assert [step.version for step in applied] == [1]
    assert migrated == f"config_version = 1\n{LEGACY_TEXT}"
    # 注释、空行、行尾注释与字段顺序逐字保留。
    assert "max_retries = 1   # 只重试一次" in migrated
    assert migrated.endswith('[models."local/llama"]\ncontext_window = 8192\nmax_tokens = 1024\n')


def test_migration_is_idempotent() -> None:
    once, _ = migrate_text(LEGACY_TEXT, where="probe")
    twice, applied = migrate_text(once, where="probe")

    assert applied == ()
    assert twice == once


def test_existing_version_line_is_replaced_in_place() -> None:
    text = "# 头注释\nconfig_version = 0\n[retry]\nenabled = true\n"
    migrated, applied = migrate_text(text, where="probe")

    assert [step.version for step in applied] == [1]
    assert migrated == "# 头注释\nconfig_version = 1\n[retry]\nenabled = true\n"


def test_future_version_is_refused() -> None:
    with pytest.raises(ConfigFileError, match="高于本程序支持"):
        migrate_text(f"config_version = {CURRENT_CONFIG_VERSION + 1}\n", where="probe")


def test_migration_table_is_contiguous() -> None:
    versions = [step.version for step in migration_steps()]
    assert versions == list(range(1, CURRENT_CONFIG_VERSION + 1))


def test_every_migration_produces_parseable_idempotent_text() -> None:
    text = "[retry]\nenabled = true\n"
    for step in migration_steps():
        text = step.apply(text)
        assert read_version(text, where=f"迁移到 {step.version}") == step.version
        assert step.apply(text) == text


def test_template_declares_current_version() -> None:
    assert read_version(template_text(), where="模板") == CURRENT_CONFIG_VERSION


def test_template_loads_through_the_config_loader(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    agent_dir.mkdir()
    (agent_dir / CONFIG_FILE_NAME).write_text(template_text(), encoding="utf-8")

    config = load_config(agent_dir=agent_dir, cwd=str(tmp_path), env={})

    assert config.config_version == CURRENT_CONFIG_VERSION
    assert config.pending_migrations == ()
    assert config.default_model is None


def test_loader_reports_files_that_needed_migration(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    agent_dir.mkdir()
    path = agent_dir / CONFIG_FILE_NAME
    path.write_text("[retry]\nmax_retries = 1\n", encoding="utf-8")

    config = load_config(agent_dir=agent_dir, cwd=str(tmp_path), env={})

    assert config.retry.max_retries == 1
    assert config.pending_migrations == (str(path),)
    # 读取只做内存迁移：磁盘上的文件保持原样，写回是 braid config migrate 的动作。
    assert file_version(path) == 0


def test_loader_refuses_future_config_version(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    agent_dir.mkdir()
    (agent_dir / CONFIG_FILE_NAME).write_text("config_version = 9\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="高于本程序支持"):
        load_config(agent_dir=agent_dir, cwd=str(tmp_path), env={})


def test_legacy_moves_report_conflicts(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    legacy = agent_dir / "agent"
    legacy.mkdir(parents=True)
    (legacy / CONFIG_FILE_NAME).write_text("[retry]\n", encoding="utf-8")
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
    (legacy / CONFIG_FILE_NAME).write_text("[retry]\n", encoding="utf-8")

    moves, conflicts = plan_legacy_moves(agent_dir)
    assert conflicts == ()
    moved = apply_legacy_moves(moves)

    assert moved == (agent_dir / CONFIG_FILE_NAME,)
    assert (agent_dir / CONFIG_FILE_NAME).is_file()
    assert legacy.is_dir()  # 目录本身留给用户删
    assert not legacy_dir_has_entries(agent_dir)


def test_file_version_returns_none_for_missing_file(tmp_path: Path) -> None:
    assert file_version(tmp_path / "nope.toml") is None
