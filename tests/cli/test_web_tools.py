"""CLI 端到端：网络工具接进产品（faux 模型 + 真实内容服务器）。

四条断言：

1. ``webfetch`` 与 ``websearch`` 出现在模型的工具声明里，调用真的打到服务器，
   结果带 ``<untrusted-content>`` 包裹；
2. ``[permission.domains]`` 的拒绝规则让调用以 ``is_error`` 结束，理由写清规则；
3. ``[web] enabled = false`` 把两个工具一起撤掉，调用得到「工具不存在」；
4. ``[web]`` 的抓取上限真的生效。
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
from server import CANARY, TITLE, ContentServer

ROOT = Path(__file__).resolve().parents[2]
MODEL = "faux/faux-1"


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.project = root / "project"
        self.project.mkdir()
        self.home = root / "home"
        self.home.mkdir()
        self.sessions = root / "sessions"

    def config(self, body: str) -> Path:
        path = self.project / ".braid" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body.strip() + "\n", encoding="utf-8")
        return path

    def script(self, tool_calls: list[dict[str, object]], *, final: str) -> Path:
        path = self.root / "script.json"
        path.write_text(
            json.dumps(
                {
                    "description": "S41 网络工具脚本",
                    "provider": {"seed": 0, "chunk_size": [4, 4]},
                    "script": [
                        {"tool_calls": tool_calls, "stop_reason": "toolUse"},
                        {"text": final, "stop_reason": "stop"},
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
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
            "--session-dir",
            str(self.sessions),
        ]


@pytest.fixture()
def workspace() -> Iterator[Workspace]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Workspace(Path(tmp))


def run_cli(*args: str, home: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env={**os.environ, "HOME": str(home)},
        timeout=120.0,
    )


def events(stdout: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in stdout.splitlines() if line.strip()]


def tool_end(records: list[dict[str, object]], name: str) -> dict[str, object]:
    matches = [
        record
        for record in records
        if record["type"] == "tool_execution_end" and record["toolName"] == name
    ]
    assert len(matches) == 1, matches
    return matches[0]


def result_text(record: dict[str, object]) -> str:
    content = record["result"]["content"]  # type: ignore[index]
    return "".join(
        str(block["text"])
        for block in content
        if block["type"] == "text"  # type: ignore[index]
    )


def declared_tools(workspace: Workspace) -> list[str]:
    files = sorted(workspace.sessions.rglob("*.jsonl"))
    assert len(files) == 1, files
    records = [
        json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines() if line
    ]
    systems = [
        record["message"]
        for record in records
        if record["type"] == "message" and record["message"]["role"] == "system"
    ]
    return [tool["name"] for tool in systems[0]["toolsAdded"]]


def fetch_script(url: str) -> list[dict[str, object]]:
    return [
        {
            "id": "call_fetch",
            "name": "webfetch",
            "arguments": {"url": url},
        }
    ]


def test_webfetch_reaches_the_model_with_wrapped_text(workspace: Workspace) -> None:
    with ContentServer() as server:
        workspace.config(
            """
            [web]
            allow_private_hosts = true
            """
        )
        script = workspace.script(
            fetch_script(server.url("/page.html")),
            final=f"页面里的哨兵值是 {CANARY}。",
        )
        result = run_cli(
            "--mode", "json", *workspace.args(script), "读一下这个页面", home=workspace.home
        )

        assert result.returncode == 0, result.stderr
        records = events(result.stdout)
        end = tool_end(records, "webfetch")
        assert end["isError"] is False
        text = result_text(end)
        assert '<untrusted-content source="webfetch:127.0.0.1">' in text
        assert CANARY in text
        assert f"Title: {TITLE}" in text
        assert "script-should-not-appear" not in text

        declared = declared_tools(workspace)
        assert "webfetch" in declared
        assert "websearch" in declared


def test_websearch_uses_the_configured_endpoint(workspace: Workspace) -> None:
    with ContentServer() as server:
        endpoint = server.url("/search")
        workspace.config(
            f"""
            [web]
            allow_private_hosts = true
            search_provider = "bing"
            search_endpoint = "{endpoint}"
            """
        )
        script = workspace.script(
            [{"id": "call_search", "name": "websearch", "arguments": {"query": "python"}}],
            final="找到了 Python 官方文档。",
        )
        result = run_cli(
            "--mode", "json", *workspace.args(script), "搜一下 python", home=workspace.home
        )

        assert result.returncode == 0, result.stderr
        end = tool_end(events(result.stdout), "websearch")
        assert end["isError"] is False
        text = result_text(end)
        assert '<untrusted-content source="websearch:bing">' in text
        assert "Python 官方文档" in text
        assert "https://docs.python.org/3/" in text


def test_domain_deny_rule_blocks_the_fetch(workspace: Workspace) -> None:
    with ContentServer() as server:
        workspace.config(
            """
            [web]
            allow_private_hosts = true

            [permission.domains]
            "127.0.0.1" = "deny"
            """
        )
        script = workspace.script(fetch_script(server.url("/page.html")), final="被拦住了。")
        result = run_cli("--mode", "json", *workspace.args(script), "读页面", home=workspace.home)

        assert result.returncode == 0, result.stderr
        end = tool_end(events(result.stdout), "webfetch")
        assert end["isError"] is True
        assert "权限拒绝" in result_text(end)
        assert "127.0.0.1" in result_text(end)
        assert server.requests == []


def test_disabling_web_removes_both_tools(workspace: Workspace) -> None:
    workspace.config(
        """
        [web]
        enabled = false
        """
    )
    script = workspace.script(
        [{"id": "call_fetch", "name": "webfetch", "arguments": {"url": "https://example.com"}}],
        final="没有这个工具。",
    )
    result = run_cli("--mode", "json", *workspace.args(script), "读页面", home=workspace.home)

    assert result.returncode == 0, result.stderr
    end = tool_end(events(result.stdout), "webfetch")
    assert end["isError"] is True
    assert "not found" in result_text(end)
    declared = declared_tools(workspace)
    assert "webfetch" not in declared
    assert "websearch" not in declared


def test_fetch_limit_comes_from_the_config(workspace: Workspace) -> None:
    with ContentServer() as server:
        workspace.config(
            """
            [web]
            allow_private_hosts = true
            fetch_max_chars = 300
            """
        )
        script = workspace.script(fetch_script(server.url("/big")), final="内容被截断了。")
        result = run_cli("--mode", "json", *workspace.args(script), "读页面", home=workspace.home)

        assert result.returncode == 0, result.stderr
        end = tool_end(events(result.stdout), "webfetch")
        assert end["isError"] is False
        assert "已截断" in result_text(end)
