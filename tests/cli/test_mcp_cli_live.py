"""真实端点实测：模型真的会去调一个来自 MCP 服务器的工具。

```bash
uv run --env-file .env pytest tests/cli/test_mcp_live.py -m network -q -s
```

**请求预算：1 次进程、2 次模型请求（硬上限 3）。**

离线用例（``tests/cli/test_mcp_cli.py``）用 faux 脚本"假装"模型要调工具，证明的是
接线正确；这一条要让真实模型自己决定调用——它看到的只有系统提示词里的工具声明与
描述，没有脚本。如果装配只把工具塞进可执行集合、没进基线声明，这条用例会得到
一个"我不知道有 `add` 工具"的回答，而离线用例照样全绿。

MCP 服务端用 ``fixtures/mcp/fake_server.py``：本地子进程，不联网、不花钱。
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

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures" / "mcp" / "fake_server.py"
API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL = "deepseek/deepseek-flash"

#: 硬性进程上限。超过它直接断言失败，宁可测试红也不要继续花钱。
MAX_RUNS = 3

PROMPT = "请调用 mcp__fake__add 工具计算 3 加 4，然后用一句话告诉我结果。"

runs = {"n": 0}


@pytest.fixture()
def project() -> Iterator[tuple[Path, Path]]:
    """``(项目目录, HOME)``。临时目录用 ``tempfile``，与仓库其余测试一致。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project_dir = root / "project"
        (project_dir / ".braid").mkdir(parents=True)
        (project_dir / ".braid" / "mcp.json").write_text(
            json.dumps(
                {"mcpServers": {"fake": {"command": sys.executable, "args": [str(FIXTURE)]}}},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        home = root / "home"
        home.mkdir()
        yield project_dir, home


def run_cli(*args: str, home: Path) -> subprocess.CompletedProcess[str]:
    runs["n"] += 1
    assert runs["n"] <= MAX_RUNS, f"实测进程数超过上限 {MAX_RUNS}，已中止"
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={**os.environ, "HOME": str(home)},
        timeout=300.0,
    )


def events(stdout: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in stdout.splitlines() if line.strip()]


def test_real_model_calls_the_mcp_tool(project: tuple[Path, Path]) -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    project_dir, home = project

    result = run_cli(
        "--mode",
        "json",
        PROMPT,
        "--model",
        MODEL,
        "--cwd",
        str(project_dir),
        "--no-session",
        home=home,
    )
    assert result.returncode == 0, result.stderr

    records = events(result.stdout)
    ends = [
        record
        for record in records
        if record["type"] == "tool_execution_end" and record["toolName"] == "mcp__fake__add"
    ]
    assert len(ends) == 1, "真实模型没有调用 MCP 工具：检查工具声明是否进了提示词"
    content = ends[0]["result"]["content"]  # type: ignore[index]
    texts = [str(block["text"]) for block in content if block["type"] == "text"]  # type: ignore[index]
    assert texts == ["7"], texts
    assert ends[0]["isError"] is False

    final = [record for record in records if record["type"] == "message_end"][-1]
    answer = "".join(
        str(block["text"])
        for block in final["message"]["content"]  # type: ignore[index]
        if block["type"] == "text"  # type: ignore[index]
    )
    assert "7" in answer, answer
    assert final["message"]["stopReason"] == "stop"  # type: ignore[index]

    usage = final["message"]["usage"]  # type: ignore[index]
    print(
        f"\n[live] MCP 工具往返 runs={runs['n']} stops={final['message']['stopReason']} "  # type: ignore[index]
        f"input={usage['input']} output={usage['output']}"  # type: ignore[index]
    )
    print(f"[live] 回答：{answer}")
