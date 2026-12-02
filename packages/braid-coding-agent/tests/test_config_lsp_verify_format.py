"""配置里的 ``lsp`` / ``verify`` / ``format``：形状、覆盖与严格校验。

三段配置的共同约定是"没配就没有这个工具"：缺 ``lsp`` 条目时 ``has_servers`` 为假，
缺 ``verify.commands`` 时 ``has_commands`` 为假。写错字段、写成启用了却没有命令、
格式化命令里没有 ``{path}`` 占位符，都必须在启动阶段失败——它们都不该等到第一次调用
才表现成"工具报了个看不懂的错"。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from braid_coding_agent.config import ConfigError, load_config


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def load(tmp_path: Path, *extra: Path):  # noqa: ANN201 - 返回 AgentConfig
    return load_config(agent_dir=tmp_path / "agent", cwd=str(tmp_path), extra_files=extra, env={})


def test_all_three_are_empty_by_default(tmp_path: Path) -> None:
    config = load(tmp_path)
    assert config.lsp.servers == ()
    assert config.lsp.has_servers is False
    assert config.verify.commands == ()
    assert config.verify.has_commands is False
    assert config.format.commands == {}
    assert config.format.has_commands is False


def test_lsp_server_table_is_parsed(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "lsp.json",
        {
            "lsp": {
                "python": {
                    "command": ["pyright-langserver", "--stdio"],
                    "extensions": [".py", "PYI"],
                    "language_id": "python",
                    "root_markers": ["pyproject.toml"],
                    "timeout_seconds": 20,
                    "env": {"PYTHONPATH": "src"},
                    "initialization_options": {"useLibraryCodeForTypes": True},
                }
            }
        },
    )
    settings = load(tmp_path, extra).lsp
    assert settings.has_servers is True
    server = settings.servers[0]
    assert server.name == "python"
    assert server.command == ("pyright-langserver", "--stdio")
    # 扩展名归一化：补前导点、转小写。
    assert server.extensions == (".py", ".pyi")
    assert server.timeout_seconds == 20
    assert server.env == {"PYTHONPATH": "src"}
    assert server.initialization_options == {"useLibraryCodeForTypes": True}
    assert settings.server_for("a.py").name == "python"  # type: ignore[union-attr]
    assert settings.server_for("a.ts") is None


def test_first_matching_server_wins_and_disabled_ones_are_skipped(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "lsp.json",
        {
            "lsp": {
                "ruff": {
                    "extensions": [".py"],
                    "language_id": "python",
                    "command": ["ruff", "server"],
                    "enabled": False,
                },
                "pyright": {
                    "extensions": [".py"],
                    "language_id": "python",
                    "command": ["pyright-langserver", "--stdio"],
                },
            }
        },
    )
    settings = load(tmp_path, extra).lsp
    assert settings.server_for("a.py").name == "pyright"  # type: ignore[union-attr]
    assert settings.extensions() == (".py",)
    assert "pyright[.py]" in settings.describe()


def test_later_files_override_fields_and_merge_tables(tmp_path: Path) -> None:
    base = write(
        tmp_path / "base.json",
        {
            "lsp": {
                "python": {
                    "command": ["pyright-langserver", "--stdio"],
                    "extensions": [".py"],
                    "language_id": "python",
                    "env": {"A": "1"},
                }
            }
        },
    )
    over = write(
        tmp_path / "over.json",
        {"lsp": {"python": {"timeout_seconds": 5, "env": {"B": "2"}}}},
    )
    server = load(tmp_path, base, over).lsp.servers[0]
    assert server.command == ("pyright-langserver", "--stdio")
    assert server.timeout_seconds == 5
    assert server.env == {"A": "1", "B": "2"}


def test_unknown_lsp_field_is_rejected(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "lsp.json",
        {
            "lsp": {
                "python": {
                    "command": ["pyright-langserver"],
                    "extensions": [".py"],
                    "language_id": "python",
                    "initialize_params": {},
                }
            }
        },
    )
    with pytest.raises(ConfigError, match="未知字段 initialize_params"):
        load(tmp_path, extra)


def test_enabled_server_without_command_fails_at_startup(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "lsp.json",
        {"lsp": {"python": {"extensions": [".py"], "language_id": "python"}}},
    )
    with pytest.raises(ConfigError, match=r"lsp.python.command"):
        load(tmp_path, extra)


def test_verify_commands_keep_their_order_and_names(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "verify.json",
        {
            "verify": {
                "timeout_seconds": 120,
                "fail_fast": True,
                "max_consecutive_failures": 2,
                "commands": [
                    {"name": "lint", "command": "ruff check ."},
                    {"command": "pytest -q", "timeout_seconds": 30},
                ],
            }
        },
    )
    settings = load(tmp_path, extra).verify
    assert settings.timeout_seconds == 120
    assert settings.fail_fast is True
    assert settings.max_consecutive_failures == 2
    assert settings.names() == ("lint", "step-2")
    assert settings.timeout_for(settings.commands[1]) == 30
    assert settings.timeout_for(settings.commands[0]) == 120


def test_duplicate_verify_command_names_are_rejected(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "verify.json",
        {
            "verify": {
                "commands": [
                    {"name": "lint", "command": "ruff check ."},
                    {"name": "lint", "command": "ruff check src"},
                ]
            }
        },
    )
    with pytest.raises(ConfigError, match="命令名重复 lint"):
        load(tmp_path, extra)


def test_verify_commands_must_be_a_table_array(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "verify.json",
        {"verify": {"commands": ["ruff check ."]}},
    )
    with pytest.raises(ConfigError, match=r"commands\[0\]: 必须是 JSON 对象"):
        load(tmp_path, extra)


def test_format_commands_are_keyed_by_extension(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "format.json",
        {
            "format": {
                "timeout_seconds": 10,
                "commands": {
                    "py": ["ruff", "format", "{path}"],
                    ".TS": ["prettier", "--write", "{path}"],
                },
            }
        },
    )
    settings = load(tmp_path, extra).format
    assert settings.commands[".py"] == ("ruff", "format", "{path}")
    assert settings.commands[".ts"] == ("prettier", "--write", "{path}")
    assert settings.command_for("a.py") == ("ruff", "format", "{path}")
    assert settings.timeout_seconds == 10


def test_format_command_without_placeholder_is_rejected(tmp_path: Path) -> None:
    extra = write(
        tmp_path / "format.json",
        {"format": {"commands": {".py": ["ruff", "format"]}}},
    )
    with pytest.raises(ConfigError, match="必须包含 \\{path\\} 占位符"):
        load(tmp_path, extra)


def test_format_commands_merge_across_files(tmp_path: Path) -> None:
    base = write(
        tmp_path / "base.json",
        {"format": {"commands": {".py": ["ruff", "format", "{path}"]}}},
    )
    over = write(
        tmp_path / "over.json",
        {"format": {"commands": {".ts": ["prettier", "--write", "{path}"]}}},
    )
    settings = load(tmp_path, base, over).format
    assert sorted(settings.commands) == [".py", ".ts"]
