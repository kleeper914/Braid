"""``braid mcp`` 子命令：状态显示、浏览器授权（含回调）、注销。

授权流程用真实的授权服务器（``fixtures/mcp/oauth_server.py``）与真实的回环回调：
测试扮演浏览器去访问授权地址，服务端 302 到本机回调端口，命令随后换票并落盘。
没有任何一步被替换成桩。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from http_server import McpHttpServer
from oauth_server import OAuthServer

from braid_coding_agent.commands import CommandError
from braid_coding_agent.commands.mcp import run as run_mcp_command

ROOT = Path(__file__).resolve().parents[2]


class Capture:
    """收集命令输出，供测试等待某一行出现。``print(..., file=...)`` 只需要 ``write``。"""

    def __init__(self) -> None:
        self.text = ""
        self._changed = threading.Event()

    def write(self, value: str) -> int:
        self.text += value
        self._changed.set()
        return len(value)

    def flush(self) -> None:
        return

    def read_url(self, timeout: float = 10.0) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            match = re.search(r"https?://\S+", self.text)
            if match is not None:
                return match.group(0)
            self._changed.wait(0.05)
            self._changed.clear()
        raise AssertionError(f"没有等到授权地址，输出是：{self.text!r}")


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.project = root / "project"
        self.project.mkdir()
        self.home = root / "home"
        self.home.mkdir()
        self.agent_dir = self.home / ".braid" / "agent"

    def config(self, servers: dict[str, object]) -> Path:
        path = self.project / ".braid" / "mcp.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
        return path

    def token_path(self) -> Path:
        return self.agent_dir / "mcp_oauth.json"


def run_cli(*args: str, home: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env={**os.environ, "HOME": str(home)},
        timeout=120.0,
    )


@pytest.fixture()
def workspace() -> Iterator[Workspace]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Workspace(Path(tmp))


def remote_entry(url: str, **extra: object) -> dict[str, object]:
    return {"type": "http", "url": url, "trusted": True, **extra}


def test_status_lists_transport_trust_and_oauth(workspace: Workspace) -> None:
    with McpHttpServer() as server:
        workspace.config(
            {
                "remote": remote_entry(server.url, oauth=True),
                "plain": remote_entry(server.url),
                "local": {"command": sys.executable, "args": [str(ROOT / "x.py")]},
            }
        )
        result = run_cli("mcp", "status", "--cwd", str(workspace.project), home=workspace.home)

    assert result.returncode == 0, result.stderr
    assert "[http]" in result.stdout
    assert "[stdio]" in result.stdout
    assert "信任：已信任" in result.stdout
    assert "信任：未信任" in result.stdout
    assert "没有本地令牌" in result.stdout
    assert "OAuth：未配置" in result.stdout


def test_login_through_the_callback_and_logout(workspace: Workspace) -> None:
    with OAuthServer() as oauth_server:
        resource = f"{oauth_server.issuer}/mcp"
        workspace.config(
            {
                "remote": remote_entry(
                    resource,
                    oauth={
                        "scopes": ["mcp.read"],
                        "authorization_server": oauth_server.issuer,
                    },
                )
            }
        )
        capture = Capture()

        async def scenario() -> None:
            task = asyncio.create_task(
                run_mcp_command(
                    ["login", "remote", "--no-browser", "--timeout", "20"],
                    agent_dir=workspace.agent_dir,
                    cwd=str(workspace.project),
                    out=capture,
                )
            )
            url = await asyncio.to_thread(capture.read_url)
            async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as browser:
                # 扮演浏览器：访问授权页，服务端 302 到本机回调。
                response = await browser.get(url)
                assert response.status_code == 200
            return await task

        assert asyncio.run(scenario()) == 0
        assert "已保存 remote 的令牌" in capture.text
        stored = json.loads(workspace.token_path().read_text(encoding="utf-8"))
        assert stored["servers"]["remote"]["tokens"]["access_token"]
        assert stored["servers"]["remote"]["resource"] == resource

        result = run_cli("mcp", "status", "--cwd", str(workspace.project), home=workspace.home)
        assert "已授权" in result.stdout

        logged_out = run_cli(
            "mcp", "logout", "remote", "--cwd", str(workspace.project), home=workspace.home
        )
        assert logged_out.returncode == 0, logged_out.stderr
        assert "已删除" in logged_out.stdout
        remaining = json.loads(workspace.token_path().read_text(encoding="utf-8"))
        assert "remote" not in remaining["servers"]


def test_login_rejects_a_stdio_server(workspace: Workspace) -> None:
    workspace.config({"local": {"command": "python"}})
    with pytest.raises(CommandError) as error:
        asyncio.run(
            run_mcp_command(
                ["login", "local"],
                agent_dir=workspace.agent_dir,
                cwd=str(workspace.project),
                out=Capture(),
            )
        )
    assert "stdio" in str(error.value)


def test_login_requires_the_oauth_block(workspace: Workspace) -> None:
    with McpHttpServer() as server:
        workspace.config({"remote": remote_entry(server.url)})
        with pytest.raises(CommandError) as error:
            asyncio.run(
                run_mcp_command(
                    ["login", "remote"],
                    agent_dir=workspace.agent_dir,
                    cwd=str(workspace.project),
                    out=Capture(),
                )
            )
    assert "oauth" in str(error.value)


def test_status_reports_unknown_server(workspace: Workspace) -> None:
    workspace.config({"remote": {}})
    with pytest.raises(CommandError):
        asyncio.run(
            run_mcp_command(
                ["status", "nope"],
                agent_dir=workspace.agent_dir,
                cwd=str(workspace.project),
                out=Capture(),
            )
        )
