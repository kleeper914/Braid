"""``braid mcp add/remove`` 写回 mcp.json 的契约。"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from braid_coding_agent.mcp.config_store import (
    ConfigStoreError,
    config_path,
    read_document,
    remove_server,
    upsert_server,
)


def test_add_creates_the_global_file(workdir: Path) -> None:
    agent_dir = workdir / "home"
    (agent_dir / "mcp.json").parent.mkdir(parents=True)
    path = upsert_server(
        agent_dir,
        str(workdir),
        "global",
        "filesystem",
        {"command": "npx", "args": ["-y", "server"]},
        replace=False,
    )

    assert path == agent_dir / "mcp.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["mcpServers"]["filesystem"]["command"] == "npx"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_add_preserves_unknown_top_level_keys(workdir: Path) -> None:
    path = workdir / "mcp.json"
    path.write_text(
        json.dumps(
            {
                "$schema": "https://example.com/schema.json",
                "mcpServers": {"old": {"command": "old-server"}},
                "custom": {"keep": True},
            }
        ),
        encoding="utf-8",
    )

    upsert_server(
        workdir,
        str(workdir),
        "global",
        "new",
        {"url": "https://example.com/mcp"},
        replace=False,
    )

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["$schema"] == "https://example.com/schema.json"
    assert payload["custom"] == {"keep": True}
    assert payload["mcpServers"]["old"] == {"command": "old-server"}
    assert payload["mcpServers"]["new"] == {"url": "https://example.com/mcp"}


def test_duplicate_needs_replace(workdir: Path) -> None:
    upsert_server(workdir, str(workdir), "global", "a", {"command": "one"}, replace=False)
    with pytest.raises(ConfigStoreError, match="已存在"):
        upsert_server(workdir, str(workdir), "global", "a", {"command": "two"}, replace=False)

    upsert_server(workdir, str(workdir), "global", "a", {"command": "two"}, replace=True)
    payload = json.loads((workdir / "mcp.json").read_text(encoding="utf-8"))
    assert payload["mcpServers"]["a"]["command"] == "two"


def test_project_scope_writes_under_dot_braid(workdir: Path) -> None:
    path = upsert_server(
        workdir,
        str(workdir),
        "project",
        "db",
        {"url": "https://example.com/mcp"},
        replace=False,
    )
    assert path == workdir / ".braid" / "mcp.json"
    assert config_path(workdir, str(workdir), "project") == path


def test_remove_reports_whether_the_entry_existed(workdir: Path) -> None:
    upsert_server(workdir, str(workdir), "global", "a", {"command": "one"}, replace=False)
    assert remove_server(workdir, str(workdir), "global", "a") is True
    assert remove_server(workdir, str(workdir), "global", "a") is False
    payload = json.loads((workdir / "mcp.json").read_text(encoding="utf-8"))
    assert payload["mcpServers"] == {}


def test_corrupt_json_is_reported_with_the_path(workdir: Path) -> None:
    path = workdir / "mcp.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigStoreError, match=r"mcp\.json"):
        read_document(path)


def test_non_object_document_is_rejected(workdir: Path) -> None:
    path = workdir / "mcp.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(ConfigStoreError, match="JSON 对象"):
        read_document(path)
