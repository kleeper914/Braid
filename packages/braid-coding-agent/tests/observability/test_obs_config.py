"""配置：``observability`` 对象与 CLI 的 --log-format / --log-level。

未知字段直接报错，符合 config 层既有纪律；日志格式与级别只接受白名单值。
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from braid_coding_agent.cli import parse_args
from braid_coding_agent.config import ConfigError, load_config
from braid_coding_agent.observability.logging_setup import normalize_level
from braid_coding_agent.observability.settings import (
    LOG_FORMATS,
    LOG_LEVELS,
    ObservabilitySettings,
)


def write_config(root: Path, body: dict[str, object]) -> Path:
    path = root / "settings.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def test_defaults_are_fail_closed_on_export() -> None:
    settings = ObservabilitySettings()
    assert settings.enabled is True
    assert settings.log_format == "text"
    assert settings.log_level == "WARNING"
    assert settings.otel_enabled is False


def test_config_section_is_parsed() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = write_config(
            Path(tmp),
            {
                "observability": {
                    "enabled": True,
                    "log_level": "INFO",
                    "log_format": "json",
                    "otel_enabled": False,
                }
            },
        )
        config = load_config(agent_dir=Path(tmp) / "agent", cwd=tmp, extra_files=[path])
        assert config.observability.log_level == "INFO"
        assert config.observability.log_format == "json"
        assert config.observability.enabled is True


def test_unknown_observability_key_raises() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = write_config(
            Path(tmp),
            {"observability": {"log_formt": "json"}},
        )
        with pytest.raises(ConfigError, match="log_formt"):
            load_config(agent_dir=Path(tmp) / "agent", cwd=tmp, extra_files=[path])


def test_cli_flags_are_parsed() -> None:
    args = parse_args(["--log-format", "json", "--log-level", "DEBUG", "-p", "hi"])
    assert args.log_format == "json"
    assert args.log_level == "DEBUG"
    assert args.messages == ["hi"]


def test_invalid_log_format_is_reported() -> None:
    args = parse_args(["--log-format", "yaml", "-p", "hi"])
    assert any("log-format" in message for _, message in args.diagnostics)


def test_level_normalization() -> None:
    assert normalize_level("warning") == "WARNING"
    assert set(LOG_LEVELS) >= {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
    assert set(LOG_FORMATS) == {"text", "json"}
