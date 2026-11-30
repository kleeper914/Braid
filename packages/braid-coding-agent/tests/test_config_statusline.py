"""``[statusline]`` 配置：默认字段、层级覆盖与非法输入。

字段名与顺序只接受 :mod:`braid_coding_agent.statusline` 注册表里的值，配置文件
写错时在启动阶段报出文件路径，不把未知字段带进状态栏。
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from braid_coding_agent.config import CONFIG_FILE_NAME, AgentConfig, ConfigError, load_config
from braid_coding_agent.statusline import DEFAULT_STATUS_FIELDS


def _write(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")
    return path


def _load(tmp_path: Path) -> AgentConfig:
    return load_config(agent_dir=tmp_path / "agent", cwd=str(tmp_path), env={})


def test_statusline_defaults_to_the_builtin_order(tmp_path: Path) -> None:
    assert _load(tmp_path).statusline.fields == DEFAULT_STATUS_FIELDS


def test_statusline_reads_fields_from_the_global_file(tmp_path: Path) -> None:
    _write(
        tmp_path / "agent" / CONFIG_FILE_NAME,
        """
        [statusline]
        fields = ["model", "context-used", "context-remaining", "cost"]
        """,
    )

    assert _load(tmp_path).statusline.fields == (
        "model",
        "context-used",
        "context-remaining",
        "cost",
    )


def test_project_file_replaces_the_global_field_list(tmp_path: Path) -> None:
    _write(
        tmp_path / "agent" / CONFIG_FILE_NAME,
        """
        [statusline]
        fields = ["model", "cost"]
        """,
    )
    _write(
        tmp_path / ".braid" / CONFIG_FILE_NAME,
        """
        [statusline]
        fields = ["tools", "model"]
        """,
    )

    assert _load(tmp_path).statusline.fields == ("tools", "model")


def test_unknown_statusline_field_names_the_available_fields(tmp_path: Path) -> None:
    _write(
        tmp_path / "agent" / CONFIG_FILE_NAME,
        """
        [statusline]
        fields = ["model", "unknown"]
        """,
    )

    with pytest.raises(ConfigError, match="未知的状态栏字段"):
        _load(tmp_path)


def test_unknown_statusline_key_is_rejected(tmp_path: Path) -> None:
    _write(
        tmp_path / "agent" / CONFIG_FILE_NAME,
        """
        [statusline]
        items = ["model"]
        """,
    )

    with pytest.raises(ConfigError, match="statusline"):
        _load(tmp_path)


def test_statusline_fields_must_be_an_array(tmp_path: Path) -> None:
    _write(
        tmp_path / "agent" / CONFIG_FILE_NAME,
        """
        [statusline]
        fields = "model"
        """,
    )

    with pytest.raises(ConfigError, match="fields 必须是字符串数组"):
        _load(tmp_path)


def test_statusline_fields_must_not_be_empty(tmp_path: Path) -> None:
    _write(
        tmp_path / "agent" / CONFIG_FILE_NAME,
        """
        [statusline]
        fields = []
        """,
    )

    with pytest.raises(ConfigError, match="至少"):
        _load(tmp_path)


def test_statusline_field_names_must_not_be_empty(tmp_path: Path) -> None:
    _write(
        tmp_path / "agent" / CONFIG_FILE_NAME,
        """
        [statusline]
        fields = ["model", ""]
        """,
    )

    with pytest.raises(ConfigError, match="字段名不能为空"):
        _load(tmp_path)
