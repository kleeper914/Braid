"""配置里的 ``checkpoint``：默认值、覆盖与严格校验。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from braid_coding_agent.checkpoint import CheckpointSettings
from braid_coding_agent.config import ConfigError, load_config


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def load(tmp_path: Path, *extra: Path) -> CheckpointSettings:
    return load_config(
        agent_dir=tmp_path / "agent", cwd=str(tmp_path), extra_files=extra, env={}
    ).checkpoint


def test_defaults_enable_checkpoints(tmp_path: Path) -> None:
    settings = load(tmp_path)
    assert settings.enabled is True
    assert settings.max_file_bytes == 2 * 1024 * 1024
    assert settings.exclude == ()


def test_table_is_parsed(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "checkpoint.json",
        {
            "checkpoint": {
                "enabled": False,
                "max_file_bytes": 4096,
                "exclude": ["node_modules/**", "*.log"],
            }
        },
    )
    settings = load(tmp_path, extra)
    assert settings.enabled is False
    assert settings.max_file_bytes == 4096
    assert settings.exclude == ("node_modules/**", "*.log")


def test_project_config_overrides_global(tmp_path: Path) -> None:
    write(tmp_path / "agent" / "settings.json", {"checkpoint": {"enabled": False}})
    write(tmp_path / ".braid" / "settings.json", {"checkpoint": {"enabled": True}})
    assert load(tmp_path).enabled is True


def test_unknown_field_is_rejected_with_the_key_name(tmp_path: Path) -> None:
    extra = write(tmp_path / "bad.json", {"checkpoint": {"keep_days": 3}})
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, extra)
    assert "keep_days" in str(excinfo.value)
    assert "bad.json" in str(excinfo.value)


@pytest.mark.parametrize("value", ["0", "-1"])
def test_max_file_bytes_must_be_positive(tmp_path: Path, value: str) -> None:
    extra = write(tmp_path / "bad.json", {"checkpoint": {"max_file_bytes": int(value)}})
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, extra)
    assert "max_file_bytes" in str(excinfo.value)


def test_exclude_must_be_a_string_array(tmp_path: Path) -> None:
    extra = write(tmp_path / "bad.json", {"checkpoint": {"exclude": "*.log"}})
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, extra)
    assert "exclude" in str(excinfo.value)
