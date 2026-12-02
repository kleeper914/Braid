"""配置里的 ``agents``：默认值、覆盖、层级与严格校验。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from braid_coding_agent.config import ConfigError, load_config
from braid_coding_agent.subagents.settings import SubagentSettings


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def load(tmp_path: Path, *extra: Path) -> SubagentSettings:
    return load_config(
        agent_dir=tmp_path / "agent", cwd=str(tmp_path), extra_files=extra, env={}
    ).subagents


def test_defaults_bound_depth_and_concurrency(tmp_path: Path) -> None:
    settings = load(tmp_path)
    assert settings.max_depth == 1
    assert settings.max_background == 2
    assert settings.max_concurrent == 8
    assert settings.timeout_seconds == 300.0


def test_table_is_parsed(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "agents.json",
        {
            "agents": {
                "max_depth": 2,
                "max_background": 4,
                "max_concurrent": 16,
                "timeout_seconds": 90.5,
            }
        },
    )
    settings = load(tmp_path, extra)
    assert settings.max_depth == 2
    assert settings.max_background == 4
    assert settings.max_concurrent == 16
    assert settings.timeout_seconds == 90.5


def test_project_config_overrides_global_field_by_field(tmp_path: Path) -> None:
    write(
        tmp_path / "agent" / "settings.json",
        {"agents": {"max_depth": 2, "max_background": 6}},
    )
    write(tmp_path / ".braid" / "settings.json", {"agents": {"max_depth": 1}})
    settings = load(tmp_path)
    assert settings.max_depth == 1
    assert settings.max_background == 6


def test_unknown_field_is_rejected_with_the_key_name(tmp_path: Path) -> None:
    extra = write(tmp_path / "bad.json", {"agents": {"max_nesting": 9}})
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, extra)
    assert "max_nesting" in str(excinfo.value)
    assert "bad.json" in str(excinfo.value)


@pytest.mark.parametrize("value", [0, 3, -1])
def test_max_depth_is_one_or_two(tmp_path: Path, value: int) -> None:
    extra = write(tmp_path / "bad.json", {"agents": {"max_depth": value}})
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, extra)
    assert "max_depth" in str(excinfo.value)


@pytest.mark.parametrize("value", [0, -2])
def test_max_background_must_be_positive(tmp_path: Path, value: int) -> None:
    extra = write(tmp_path / "bad.json", {"agents": {"max_background": value}})
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, extra)
    assert "max_background" in str(excinfo.value)


@pytest.mark.parametrize("value", [0, -1, "30"])
def test_timeout_must_be_a_positive_number(tmp_path: Path, value: object) -> None:
    extra = write(tmp_path / "bad.json", {"agents": {"timeout_seconds": value}})
    with pytest.raises(ConfigError) as excinfo:
        load(tmp_path, extra)
    assert "timeout_seconds" in str(excinfo.value)


def test_env_does_not_override_agent_settings(tmp_path: Path) -> None:
    """子代理的三个数只从配置文件来：环境变量里没有对应的名字。"""
    extra = write(tmp_path / "agents.json", {"agents": {"max_depth": 2}})
    settings = load_config(
        agent_dir=tmp_path / "agent",
        cwd=str(tmp_path),
        extra_files=(extra,),
        env={"BRAID_SUBAGENT_MAX_DEPTH": "1"},
    ).subagents
    assert settings.max_depth == 2
