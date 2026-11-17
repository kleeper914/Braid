"""实测：远程 MCP 工具与 ``webfetch`` 经 Agent 循环被真实模型调用。

会花真钱，默认被 ``-m "not network"`` 排除。运行方式::

    uv run --env-file .env pytest tests/cli/test_mcp_network_live.py -m network -q -s

**每个用例的模型请求预算：2 次，上限 5 次。** 一次工具调用回合 + 一次基于结果的
回答回合；``--max-tokens 256``。两条用例都用 ``--tools`` 把可用工具收窄到只有一个，
让模型的选择是确定的——实测要证明的是「接线通了」，不是模型有多聪明。

只有真实端点才能证明的事：远程 MCP 的工具声明（原始 JSON Schema 经 HTTP 传输）被
OpenAI 兼容端点接受；``webfetch`` 的结果（``<untrusted-content>`` 包裹）进入下一回合
上下文并影响最终回答。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from http_server import McpHttpServer
from server import CANARY, ContentServer

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]
API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL = "deepseek/deepseek-flash"
#: 单条用例的模型请求上限。超了直接失败，避免失控烧钱。
REQUEST_BUDGET = 5


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.project = root / "project"
        self.project.mkdir()
        self.home = root / "home"
        self.home.mkdir()

    def config(self, body: str) -> None:
        path = self.project / ".braid" / "config.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body.strip() + "\n", encoding="utf-8")

    def mcp(self, servers: dict[str, object]) -> None:
        path = self.project / ".braid" / "mcp.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")

    def args(self, tools: str) -> list[str]:
        return [
            "--mode",
            "json",
            "--model",
            MODEL,
            "--max-tokens",
            "256",
            "--cwd",
            str(self.project),
            "--no-context-files",
            "--no-session",
            "--tools",
            tools,
        ]


def run_cli(*args: str, home: Path, prompt: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args, prompt],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env={**os.environ, "HOME": str(home)},
        timeout=300.0,
    )


def events(stdout: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in stdout.splitlines() if line.strip()]


def assistant_count(records: list[dict[str, object]]) -> int:
    return sum(
        1
        for record in records
        if record.get("type") == "message_end" and record["message"]["role"] == "assistant"  # type: ignore[index]
    )


def tool_end(records: list[dict[str, object]], name: str) -> dict[str, object]:
    matches = [
        record
        for record in records
        if record.get("type") == "tool_execution_end" and record["toolName"] == name
    ]
    assert matches, f"模型没有调用 {name}；事件类型：{[r.get('type') for r in records]}"
    return matches[-1]


def final_text(records: list[dict[str, object]]) -> str:
    assistants = [
        record["message"]
        for record in records
        if record.get("type") == "message_end" and record["message"]["role"] == "assistant"  # type: ignore[index]
    ]
    assert assistants
    content = assistants[-1]["content"]  # type: ignore[index]
    if isinstance(content, str):
        return content
    return "".join(str(block.get("text", "")) for block in content)


def test_remote_mcp_tool_used_by_real_model() -> None:
    require_key()
    with tempfile.TemporaryDirectory() as tmp:
        workspace = Workspace(Path(tmp))
        with McpHttpServer() as server:
            workspace.mcp({"remote": {"type": "http", "url": server.url, "trusted": True}})
            result = run_cli(
                *workspace.args("mcp__remote__add"),
                "--trust-mcp",
                home=workspace.home,
                prompt="请调用 add 工具计算 384 加 380，然后回答结果数字。",
            )

        assert result.returncode == 0, result.stderr
        records = events(result.stdout)
        requests = assistant_count(records)
        assert requests <= REQUEST_BUDGET, f"模型请求超预算：{requests}"

        end = tool_end(records, "mcp__remote__add")
        assert end["isError"] is False
        text = "".join(
            str(block["text"])
            for block in end["result"]["content"]  # type: ignore[index]
            if block["type"] == "text"
        )
        assert "764" in text
        answer = final_text(records)
        assert "764" in answer, f"最终回答没有使用工具结果：{answer!r}"
        print(f"\n[live] 远程 MCP：模型请求 {requests}/{REQUEST_BUDGET}")
        print(f"[live] 工具结果：{text!r}")
        print(f"[live] 最终回答：{answer!r}")


def test_webfetch_used_by_real_model() -> None:
    require_key()
    with tempfile.TemporaryDirectory() as tmp:
        workspace = Workspace(Path(tmp))
        workspace.config(
            """
            [web]
            allow_private_hosts = true
            """
        )
        with ContentServer() as server:
            url = server.url("/page.html")
            result = run_cli(
                *workspace.args("webfetch"),
                home=workspace.home,
                prompt=f"请用工具读取 {url}，说明页面里 {CANARY} 出现在哪句话里。",
            )
            assert server.paths(), "服务器没有收到抓取请求"

        assert result.returncode == 0, result.stderr
        records = events(result.stdout)
        requests = assistant_count(records)
        assert requests <= REQUEST_BUDGET, f"模型请求超预算：{requests}"

        end = tool_end(records, "webfetch")
        assert end["isError"] is False
        text = "".join(
            str(block["text"])
            for block in end["result"]["content"]  # type: ignore[index]
            if block["type"] == "text"
        )
        assert '<untrusted-content source="webfetch:127.0.0.1">' in text
        assert CANARY in text
        answer = final_text(records)
        assert CANARY in answer, f"最终回答没有用上抓取内容：{answer!r}"
        print(f"\n[live] webfetch：模型请求 {requests}/{REQUEST_BUDGET}")
        print(f"[live] 抓取字节：{len(text)}")
        print(f"[live] 最终回答：{answer!r}")
