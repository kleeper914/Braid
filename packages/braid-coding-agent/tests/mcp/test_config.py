"""MCP 配置读取：文件合并、条目校验与 ``${NAME}`` 展开。

配置是用户唯一能写错的地方，所以这里的断言几乎全是"写错时会怎样"：错误必须
带着文件路径与服务器名，且**只丢那一条**——一个二十个服务器的配置里写错一个名字，
另外十九个仍然要能连上。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from braid_coding_agent.mcp import (
    DEFAULT_TIMEOUT_SECONDS,
    McpServerConfig,
    load_mcp_config,
    parse_mcp_document,
)

SOURCE = Path("/repo/.braid/mcp.json")


def parse(payload: object) -> tuple[dict[str, McpServerConfig], list[str]]:
    return parse_mcp_document(payload, source=SOURCE)  # type: ignore[arg-type]


class TestParseDocument:
    def test_minimal_stdio_entry(self) -> None:
        servers, errors = parse(
            {"mcpServers": {"fake": {"command": "python", "args": ["server.py"]}}}
        )
        assert errors == []
        config = servers["fake"]
        assert config.command == "python"
        assert config.args == ("server.py",)
        assert config.timeout_s == DEFAULT_TIMEOUT_SECONDS
        assert config.timeout_ms == DEFAULT_TIMEOUT_SECONDS * 1000

    def test_missing_command_is_reported_with_path_and_name(self) -> None:
        servers, errors = parse({"mcpServers": {"broken": {"args": []}}})
        assert servers == {}
        assert len(errors) == 1
        assert str(SOURCE) in errors[0]
        assert "broken" in errors[0]
        assert "command" in errors[0]

    def test_one_bad_entry_does_not_drop_the_others(self) -> None:
        servers, errors = parse(
            {
                "mcpServers": {
                    "good": {"command": "python"},
                    "broken": {"url": "https://example.com/mcp"},
                }
            }
        )
        assert list(servers) == ["good"]
        assert len(errors) == 1
        assert "stdio" in errors[0]

    def test_http_entry_is_rejected_explicitly(self) -> None:
        _, errors = parse({"mcpServers": {"docs": {"url": "https://example.com/mcp"}}})
        assert len(errors) == 1
        assert "url" in errors[0]

    def test_enabled_false_skips_without_error(self) -> None:
        servers, errors = parse({"mcpServers": {"off": {"command": "python", "enabled": False}}})
        assert servers == {}
        assert errors == []

    def test_type_must_be_stdio(self) -> None:
        _, errors = parse({"mcpServers": {"s": {"command": "python", "type": "http"}}})
        assert len(errors) == 1
        assert "stdio" in errors[0]

    def test_timeout_must_be_positive(self) -> None:
        for value in (0, -1, "30"):
            _, errors = parse({"mcpServers": {"s": {"command": "python", "timeout": value}}})
            assert len(errors) == 1, value
            assert "timeout" in errors[0]

    def test_env_and_args_expand_environment_variables(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DB_PATH", "/tmp/db.sqlite")
        servers, errors = parse(
            {
                "mcpServers": {
                    "db": {
                        "command": "uvx",
                        "args": ["--db=${DB_PATH}"],
                        "env": {"DB": "${DB_PATH}"},
                    }
                }
            }
        )
        assert errors == []
        assert servers["db"].args == ("--db=/tmp/db.sqlite",)
        assert servers["db"].env == {"DB": "/tmp/db.sqlite"}

    def test_missing_environment_variable_drops_the_entry(self) -> None:
        servers, errors = parse(
            {"mcpServers": {"db": {"command": "uvx", "env": {"DB": "${NOT_SET_ANYWHERE}"}}}}
        )
        assert servers == {}
        assert len(errors) == 1
        assert "NOT_SET_ANYWHERE" in errors[0]

    def test_top_level_shape_errors(self) -> None:
        _, errors = parse({"mcpServers": []})
        assert errors == [f"{SOURCE}: mcpServers 必须是对象"]
        _, errors = parse([])
        assert errors == [f"{SOURCE}: MCP 配置必须是 JSON 对象"]


class TestLoadConfig:
    def test_project_entry_replaces_global_entry(self, workdir: Path) -> None:
        agent_dir = workdir / "agent"
        agent_dir.mkdir()
        (agent_dir / "mcp.json").write_text(
            '{"mcpServers": {"fake": {"command": "global-python", "args": ["a"]}}}',
            encoding="utf-8",
        )
        project = workdir / "project"
        (project / ".braid").mkdir(parents=True)
        (project / ".braid" / "mcp.json").write_text(
            '{"mcpServers": {"fake": {"command": "project-python", "args": ["b"]}}}',
            encoding="utf-8",
        )

        loaded = load_mcp_config(agent_dir, str(project))

        assert loaded.errors == []
        assert loaded.servers["fake"].command == "project-python"
        assert loaded.servers["fake"].args == ("b",)
        assert loaded.sources == [
            str(agent_dir / "mcp.json"),
            str(project / ".braid" / "mcp.json"),
        ]

    def test_global_and_project_entries_merge(self, workdir: Path) -> None:
        agent_dir = workdir / "agent"
        agent_dir.mkdir()
        (agent_dir / "mcp.json").write_text(
            '{"mcpServers": {"global": {"command": "g"}}}', encoding="utf-8"
        )
        project = workdir / "project"
        (project / ".braid").mkdir(parents=True)
        (project / ".braid" / "mcp.json").write_text(
            '{"mcpServers": {"local": {"command": "l"}}}', encoding="utf-8"
        )

        loaded = load_mcp_config(agent_dir, str(project))

        assert sorted(loaded.servers) == ["global", "local"]

    def test_missing_files_are_not_an_error(self, workdir: Path) -> None:
        loaded = load_mcp_config(workdir / "agent", str(workdir / "project"))
        assert loaded.servers == {}
        assert loaded.errors == []
        assert loaded.sources == []

    def test_invalid_json_is_reported_once(self, workdir: Path) -> None:
        agent_dir = workdir / "agent"
        agent_dir.mkdir()
        (agent_dir / "mcp.json").write_text("{not json", encoding="utf-8")

        loaded = load_mcp_config(agent_dir, str(workdir / "project"))

        assert loaded.servers == {}
        assert len(loaded.errors) == 1
        assert "无法读取 MCP 配置" in loaded.errors[0]

    def test_bom_prefixed_file_is_accepted(self, workdir: Path) -> None:
        agent_dir = workdir / "agent"
        agent_dir.mkdir()
        (agent_dir / "mcp.json").write_bytes(
            b'\xef\xbb\xbf{"mcpServers": {"fake": {"command": "python"}}}'
        )

        loaded = load_mcp_config(agent_dir, str(workdir / "project"))

        assert loaded.errors == []
        assert loaded.servers["fake"].command == "python"
