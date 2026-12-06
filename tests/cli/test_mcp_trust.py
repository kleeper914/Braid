"""MCP 首次连接的风险确认：外部进程不受沙箱保护。

三种确认方式各测一条：配置里写 ``"trusted": true``、命令行 ``--trust-mcp``、以及
``~/.braid/mcp_trust.json`` 里已有的指纹记录。没确认的服务器必须**不连接**
（失败关闭），并在 stderr 说明怎么确认。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from braid_coding_agent.cli import _mcp_trust_gate  # pyright: ignore[reportPrivateUsage]
from braid_coding_agent.mcp.config import McpServerConfig

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "mcp" / "fake_server.py"
MCP_ADD = ROOT / "fixtures" / "scripts" / "mcp_add.json"
MODEL = "faux/faux-1"


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.project = root / "project"
        self.project.mkdir()
        self.home = root / "home"
        self.home.mkdir()

    def mcp_config(self, servers: dict[str, object]) -> Path:
        path = self.project / ".braid" / "mcp.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
        return path

    def trust_store(self, entries: dict[str, str]) -> Path:
        path = self.home / ".braid" / "mcp_trust.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "servers": {
                        name: {
                            "fingerprint": fingerprint,
                            "trusted_at": "2026-11-14T00:00:00+00:00",
                        }
                        for name, fingerprint in entries.items()
                    }
                }
            ),
            encoding="utf-8",
        )
        return path

    def args(self) -> list[str]:
        return [
            "-p",
            "你好",
            "--mode",
            "json",
            "--model",
            MODEL,
            "--script",
            str(MCP_ADD),
            "--cwd",
            str(self.project),
            "--no-context-files",
            "--no-session",
            "--permission-mode",
            "full",
        ]


def run_cli(*args: str, home: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env={**os.environ, "HOME": str(home)},
        timeout=120.0,
    )


def tool_error(stdout: str, name: str) -> bool | None:
    """这条工具调用有没有以错误结束。``None`` 表示模型根本没发起它。

    不要用"工具名出现在 stdout 里"当判据：faux 脚本无论工具在不在都会被喂给模型，
    模型照旧发出那条调用——差别在结果里（``isError`` 为真表示工具不存在）。
    """
    for line in stdout.splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("type") == "tool_execution_end" and record.get("toolName") == name:
            return bool(record.get("isError"))
    return None


def server_entry() -> dict[str, object]:
    return {"command": sys.executable, "args": [str(FIXTURE)], "loading": "eager"}


def fingerprint_of(server: McpServerConfig) -> str:
    payload = "\0".join((server.command, *server.args, server.cwd or ""))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@pytest.fixture
def workspace() -> Iterator[Workspace]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Workspace(Path(tmp))


def test_untrusted_server_is_skipped_with_a_reason(workspace: Workspace) -> None:
    workspace.mcp_config({"fake": server_entry()})
    result = run_cli(*workspace.args(), home=workspace.home)

    assert result.returncode == 0, result.stderr
    # 风险说明要说清"外部进程、不受沙箱保护"，跳过要说清怎么确认。
    assert "外部进程" in result.stderr
    assert "不经过操作系统沙箱" in result.stderr
    assert "已跳过 MCP 服务器 fake" in result.stderr
    # 服务器没连上，这条工具调用只能以"未知工具"结束。
    assert tool_error(result.stdout, "mcp__fake__add") is True


def test_trusted_flag_connects(workspace: Workspace) -> None:
    workspace.mcp_config({"fake": server_entry()})
    result = run_cli(*workspace.args(), "--trust-mcp", home=workspace.home)

    assert result.returncode == 0, result.stderr
    assert "已跳过" not in result.stderr
    assert tool_error(result.stdout, "mcp__fake__add") is False
    # 命令行批准不落盘：下一次运行仍然要重新表达意图。
    assert not (workspace.home / ".braid" / "mcp_trust.json").exists()


def test_trusted_key_in_config_connects(workspace: Workspace) -> None:
    workspace.mcp_config({"fake": {**server_entry(), "trusted": True}})
    result = run_cli(*workspace.args(), home=workspace.home)

    assert result.returncode == 0, result.stderr
    assert "已跳过" not in result.stderr
    assert tool_error(result.stdout, "mcp__fake__add") is False


def test_trust_store_lets_the_second_run_through(workspace: Workspace) -> None:
    workspace.mcp_config({"fake": server_entry()})
    server = McpServerConfig(name="fake", command=sys.executable, args=(str(FIXTURE),))
    workspace.trust_store({"fake": fingerprint_of(server)})

    result = run_cli(*workspace.args(), home=workspace.home)
    assert result.returncode == 0, result.stderr
    assert "已跳过" not in result.stderr
    assert tool_error(result.stdout, "mcp__fake__add") is False


def test_changed_command_invalidates_the_trust_record(workspace: Workspace) -> None:
    workspace.mcp_config({"fake": {**server_entry(), "args": [str(FIXTURE), "--extra"]}})
    stale = McpServerConfig(name="fake", command=sys.executable, args=(str(FIXTURE),))
    workspace.trust_store({"fake": fingerprint_of(stale)})

    result = run_cli(*workspace.args(), home=workspace.home)
    assert result.returncode == 0, result.stderr
    # 参数变了就是另一个程序：旧的信任不该延伸过来。
    assert "已跳过 MCP 服务器 fake" in result.stderr
    assert tool_error(result.stdout, "mcp__fake__add") is True


def test_interactive_answer_yes_persists_the_decision(
    monkeypatch: pytest.MonkeyPatch, workspace: Workspace
) -> None:
    server = McpServerConfig(name="fake", command="/bin/true", args=())
    monkeypatch.setattr("sys.stdin", io.StringIO("y\n"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setenv("HOME", str(workspace.home))

    approved = _mcp_trust_gate([server], trust_all=False)

    assert [item.name for item in approved] == ["fake"]
    stored = json.loads((workspace.home / ".braid" / "mcp_trust.json").read_text(encoding="utf-8"))
    assert stored["servers"]["fake"]["fingerprint"] == fingerprint_of(server)


def test_interactive_answer_no_skips(monkeypatch: pytest.MonkeyPatch, workspace: Workspace) -> None:
    server = McpServerConfig(name="fake", command="/bin/true", args=())
    monkeypatch.setattr("sys.stdin", io.StringIO("n\n"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setenv("HOME", str(workspace.home))

    assert _mcp_trust_gate([server], trust_all=False) == []
    assert not (workspace.home / ".braid" / "mcp_trust.json").exists()
