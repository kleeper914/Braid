"""CLI 端到端：远程（Streamable HTTP）MCP 服务器接进产品。

用例的形状与 ``test_mcp_cli.py`` 一致——断言落在进程之外：模型收到工具结果、会话
文件里的工具声明、``/mcp`` 的显示、以及进程退出时服务端收到 DELETE。

服务端是真实的 HTTP 服务（``fixtures/mcp/http_server.py``），不是替身：会话头、
SSE 分帧、DELETE 这些行为只有在真套接字上才验证得到。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from http_server import McpHttpServer

ROOT = Path(__file__).resolve().parents[2]
MCP_ADD = ROOT / "fixtures" / "scripts" / "s41_mcp_http_add.json"
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"
MODEL = "faux/faux-1"


class Workspace:
    """一次用例的临时工作区：项目目录、HOME、会话目录。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.project = root / "project"
        self.project.mkdir()
        self.home = root / "home"
        self.home.mkdir()
        self.sessions = root / "sessions"

    def config(self, servers: dict[str, object]) -> Path:
        path = self.project / ".braid" / "mcp.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"mcpServers": servers}, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return path

    def args(self, script: Path) -> list[str]:
        return [
            "--model",
            MODEL,
            "--script",
            str(script),
            "--cwd",
            str(self.project),
            "--no-context-files",
            "--trust-mcp",
            "--permission-mode",
            "full",
        ]

    def session_files(self) -> list[Path]:
        return sorted(self.sessions.rglob("*.jsonl"))


def run_cli(*args: str, home: Path, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env={**os.environ, "HOME": str(home)},
        timeout=120.0,
    )


def events(stdout: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in stdout.splitlines() if line.strip()]


def first_system_message(workspace: Workspace) -> dict[str, object]:
    files = workspace.session_files()
    assert len(files) == 1, files
    records = [
        json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines() if line
    ]
    systems = [
        record["message"]
        for record in records
        if record["type"] == "message" and record["message"]["role"] == "system"
    ]
    assert systems, systems
    return systems[0]  # type: ignore[no-any-return]


@pytest.fixture()
def workspace() -> Iterator[Workspace]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Workspace(Path(tmp))


def test_remote_tools_are_declared_and_called_then_session_is_deleted(
    workspace: Workspace,
) -> None:
    with McpHttpServer() as server:
        workspace.config(
            {"remote": {"type": "http", "url": server.url, "trusted": True, "loading": "eager"}}
        )
        result = run_cli(
            "--mode",
            "json",
            *workspace.args(MCP_ADD),
            "--session-dir",
            str(workspace.sessions),
            "算一下 3+4",
            home=workspace.home,
        )

        assert result.returncode == 0, result.stderr
        records = events(result.stdout)
        ends = [
            record
            for record in records
            if record["type"] == "tool_execution_end" and record["toolName"] == "mcp__remote__add"
        ]
        assert len(ends) == 1
        assert ends[0]["isError"] is False
        text = "".join(
            str(block["text"])
            for block in ends[0]["result"]["content"]  # type: ignore[index]
            if block["type"] == "text"
        )
        assert '<untrusted-content source="mcp:remote/add">' in text
        assert "\n7\n" in text

        declared = [
            tool["name"]
            for tool in first_system_message(workspace)["toolsAdded"]  # type: ignore[union-attr,index]
        ]
        assert "mcp__remote__add" in declared

        # 进程退出时 DELETE 关掉服务端会话：远端不该留着一个没人用的会话。
        assert server.deleted_sessions, "进程退出后没有发 DELETE"


def test_repl_mcp_command_shows_the_transport(workspace: Workspace) -> None:
    with McpHttpServer() as server:
        workspace.config(
            {"remote": {"type": "http", "url": server.url, "trusted": True, "loading": "eager"}}
        )
        result = run_cli(
            "--repl",
            *workspace.args(HELLO),
            "--no-session",
            stdin="/mcp\n/quit\n",
            home=workspace.home,
        )

    assert result.returncode == 0, result.stderr
    assert "MCP 服务器（1 个）" in result.stdout
    assert "remote" in result.stdout
    assert "http" in result.stdout
    assert "ready" in result.stdout


def test_remote_server_requires_trust_confirmation(workspace: Workspace) -> None:
    """远程服务器同样要过信任门：它会收到令牌，也能决定工具声明。"""
    with McpHttpServer() as server:
        workspace.config({"remote": {"type": "http", "url": server.url}})
        result = run_cli(
            "-p",
            "你好",
            "--model",
            MODEL,
            "--script",
            str(HELLO),
            "--cwd",
            str(workspace.project),
            "--no-context-files",
            "--no-session",
            home=workspace.home,
        )

        assert result.returncode == 0, result.stderr
        assert "已跳过 MCP 服务器 remote" in result.stderr
        assert "远程服务" in result.stderr
        assert server.requests == []


def test_rpc_status_reports_http_transport(workspace: Workspace) -> None:
    with McpHttpServer() as server:
        workspace.config(
            {"remote": {"type": "http", "url": server.url, "trusted": True, "loading": "eager"}}
        )
        result = run_cli(
            "--mode",
            "rpc",
            *workspace.args(HELLO),
            "--no-session",
            stdin='{"id":"1","type":"mcp_status"}\n',
            home=workspace.home,
        )

    assert result.returncode == 0, result.stderr
    responses = [
        record
        for record in events(result.stdout)
        if record.get("type") == "response" and record.get("command") == "mcp_status"
    ]
    assert len(responses) == 1
    servers = responses[0]["data"]["servers"]  # type: ignore[index]
    assert servers[0]["transport"] == "http"
    assert servers[0]["state"] == "ready"
