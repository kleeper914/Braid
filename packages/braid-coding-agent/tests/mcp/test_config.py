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
                    "broken": {"url": "ftp://example.com/mcp"},
                }
            }
        )
        assert list(servers) == ["good"]
        assert len(errors) == 1
        assert "http" in errors[0]

    def test_http_entry_is_parsed_with_url_and_headers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("TENANT", "acme")
        servers, errors = parse(
            {
                "mcpServers": {
                    "docs": {
                        "type": "http",
                        "url": "https://example.com/mcp",
                        "headers": {"X-Tenant": "${TENANT}"},
                    }
                }
            }
        )
        assert errors == []
        config = servers["docs"]
        assert config.transport == "http"
        assert config.url == "https://example.com/mcp"
        assert config.headers == {"X-Tenant": "acme"}
        assert config.command is None
        assert config.endpoint == "https://example.com/mcp"

    def test_plain_http_is_only_allowed_on_loopback(self) -> None:
        _, errors = parse({"mcpServers": {"s": {"url": "http://mcp.example.com/mcp"}}})
        assert len(errors) == 1
        assert "https" in errors[0]

        servers, errors = parse({"mcpServers": {"local": {"url": "http://127.0.0.1:8080/mcp"}}})
        assert errors == []
        assert servers["local"].transport == "http"

    def test_url_must_not_embed_credentials(self) -> None:
        _, errors = parse({"mcpServers": {"s": {"url": "https://user:pw@example.com/mcp"}}})
        assert len(errors) == 1
        assert "headers" in errors[0]

    def test_command_and_url_are_mutually_exclusive(self) -> None:
        _, errors = parse(
            {"mcpServers": {"s": {"command": "python", "url": "https://example.com/mcp"}}}
        )
        assert len(errors) == 1
        assert "只能给一个" in errors[0]

    def test_stdio_only_fields_are_rejected_on_http(self) -> None:
        for key, value in (("env", {"A": "1"}), ("args", []), ("cwd", "/tmp")):
            _, errors = parse({"mcpServers": {"s": {"url": "https://example.com/mcp", key: value}}})
            assert len(errors) == 1, key
            assert key in errors[0]

    def test_http_only_fields_are_rejected_on_stdio(self) -> None:
        for key, value in (("headers", {"A": "1"}), ("oauth", True)):
            _, errors = parse({"mcpServers": {"s": {"command": "python", key: value}}})
            assert len(errors) == 1, key
            assert key in errors[0]

    def test_oauth_accepts_true_and_object(self) -> None:
        servers, errors = parse(
            {
                "mcpServers": {
                    "auto": {"url": "https://example.com/mcp", "oauth": True},
                    "manual": {
                        "url": "https://example.com/mcp",
                        "oauth": {
                            "client_id": "abc",
                            "scopes": ["mcp.read"],
                            "authorization_server": "https://as.example.com",
                        },
                    },
                }
            }
        )
        assert errors == []
        assert servers["auto"].oauth is not None
        assert servers["auto"].oauth.client_id is None
        assert servers["manual"].oauth is not None
        assert servers["manual"].oauth.client_id == "abc"
        assert servers["manual"].oauth.scopes == ("mcp.read",)

    def test_oauth_unknown_field_is_reported(self) -> None:
        _, errors = parse(
            {"mcpServers": {"s": {"url": "https://example.com/mcp", "oauth": {"token": "x"}}}}
        )
        assert len(errors) == 1
        assert "token" in errors[0]

    def test_enabled_false_keeps_the_entry_for_status(self) -> None:
        servers, errors = parse({"mcpServers": {"off": {"command": "python", "enabled": False}}})
        assert errors == []
        assert servers["off"].enabled is False

    def test_enabled_must_be_boolean(self) -> None:
        _, errors = parse({"mcpServers": {"off": {"command": "python", "enabled": "no"}}})
        assert len(errors) == 1
        assert "enabled" in errors[0]

    def test_sse_entry_uses_http_scheme(self) -> None:
        servers, errors = parse(
            {"mcpServers": {"legacy": {"type": "sse", "url": "https://example.com/sse"}}}
        )
        assert errors == []
        assert servers["legacy"].transport == "sse"
        assert servers["legacy"].url == "https://example.com/sse"

    def test_ws_entry_uses_websocket_scheme(self) -> None:
        servers, errors = parse(
            {"mcpServers": {"socket": {"type": "ws", "url": "wss://example.com/mcp"}}}
        )
        assert errors == []
        assert servers["socket"].transport == "ws"

    def test_ws_rejects_plain_remote_address(self) -> None:
        _, errors = parse({"mcpServers": {"socket": {"type": "ws", "url": "ws://example.com/mcp"}}})
        assert len(errors) == 1
        assert "wss" in errors[0]

    def test_ws_allows_plain_loopback_address(self) -> None:
        servers, errors = parse(
            {"mcpServers": {"socket": {"type": "ws", "url": "ws://127.0.0.1:9000/mcp"}}}
        )
        assert errors == []
        assert servers["socket"].transport == "ws"

    def test_http_transport_rejects_websocket_scheme(self) -> None:
        _, errors = parse(
            {"mcpServers": {"docs": {"type": "http", "url": "wss://example.com/mcp"}}}
        )
        assert len(errors) == 1
        assert "http" in errors[0]

    def test_loading_and_connect_timeout_are_parsed(self) -> None:
        servers, errors = parse(
            {
                "mcpServers": {
                    "docs": {
                        "type": "http",
                        "url": "https://example.com/mcp",
                        "loading": "eager",
                        "connectTimeout": 3.5,
                    }
                }
            }
        )
        assert errors == []
        assert servers["docs"].loading == "eager"
        assert servers["docs"].connect_timeout_s == 3.5

    def test_loading_only_accepts_two_modes(self) -> None:
        _, errors = parse({"mcpServers": {"docs": {"command": "python", "loading": "always"}}})
        assert len(errors) == 1
        assert "loading" in errors[0]

    def test_tool_settings_support_boolean_and_object_forms(self) -> None:
        servers, errors = parse(
            {
                "mcpServers": {
                    "db": {
                        "command": "python",
                        "tools": {
                            "read_query": True,
                            "delete_table": False,
                            "list_tables": {"eager": True},
                        },
                    }
                }
            }
        )
        assert errors == []
        settings = servers["db"].tool_settings
        assert settings["read_query"].enabled is True
        assert settings["delete_table"].enabled is False
        assert settings["list_tables"].eager is True

    def test_tool_settings_reject_unknown_fields(self) -> None:
        _, errors = parse(
            {"mcpServers": {"db": {"command": "python", "tools": {"read": {"lazy": True}}}}}
        )
        assert len(errors) == 1
        assert "read" in errors[0]

    def test_permissions_are_parsed_per_server(self) -> None:
        servers, errors = parse(
            {
                "mcpServers": {
                    "db": {
                        "command": "python",
                        "permissions": {
                            "allow": ["read_*"],
                            "ask": ["write_*"],
                            "deny": ["drop_*"],
                        },
                    }
                }
            }
        )
        assert errors == []
        permissions = servers["db"].permissions
        assert permissions is not None
        assert permissions.allow == ("read_*",)
        assert permissions.ask == ("write_*",)
        assert permissions.deny == ("drop_*",)

    def test_permissions_reject_unknown_keys(self) -> None:
        _, errors = parse(
            {"mcpServers": {"db": {"command": "python", "permissions": {"approve": []}}}}
        )
        assert len(errors) == 1
        assert "approve" in errors[0]

    def test_type_must_match_the_fields(self) -> None:
        _, errors = parse({"mcpServers": {"s": {"command": "python", "type": "http"}}})
        assert len(errors) == 1
        assert "不一致" in errors[0]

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
