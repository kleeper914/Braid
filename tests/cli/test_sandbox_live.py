"""S37 真实端点实测（DeepSeek）：网络边界被拒绝/放行时，模型看到什么。

运行方式：

```bash
uv run --env-file .env pytest tests/cli/test_sandbox_live.py -m network -q -s
```

**请求预算：4 次，硬上限 5 次。** 每次运行预留 2 次模型请求（发起工具调用一次、
读到结果后回答一次），进程结束后按事件流里的 ``turn_start`` 补齐；
``--max-turns 3`` 与 ``--max-tokens 200`` 管住单次运行的上界。

两个用例回答离线断言回答不了的问题：

1. 代理拒绝一条 ``curl`` 之后，真实模型会不会读懂 ``[sandbox] network requests denied``
   并停止重试；
2. 把域名显式加进允许列表后，同一条命令能不能真的连通——即"策略不是全关"。

内核沙箱（Seatbelt / bubblewrap）不在实测范围内：本机 ``sandbox-exec`` 无法应用
profile（见 ``docs/learning/044``），这部分由单元测试与 ``--sandbox workspace-write``
的失败关闭用例覆盖。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]
MODEL = "deepseek/deepseek-flash"
API_KEY_ENV = "DEEPSEEK_API_KEY"
MAX_REQUESTS = 5

requests_made = {"n": 0}


def spend(count: int) -> None:
    requests_made["n"] += count
    assert requests_made["n"] <= MAX_REQUESTS, f"实测请求数超过上限 {MAX_REQUESTS}，已中止"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def jsonl(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in result.stdout.splitlines()
        if line.strip() and line.startswith("{")
    ]


def count_turns(result: subprocess.CompletedProcess[str]) -> int:
    return sum(1 for record in jsonl(result) if record.get("type") == "turn_start")


def bash_results(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [
        record
        for record in jsonl(result)
        if record.get("type") == "tool_execution_end" and record.get("toolName") == "bash"
    ]


def text_of(record: dict[str, Any]) -> str:
    result = record.get("result") or {}
    blocks = result.get("content") or []
    return "".join(str(block.get("text", "")) for block in blocks if block.get("type") == "text")


def assistant_texts(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [
        "".join(
            block.get("text", "")
            for block in record["message"].get("content", [])
            if block.get("type") == "text"
        )
        for record in jsonl(result)
        if record.get("type") == "message_end"
        and record.get("message", {}).get("role") == "assistant"
    ]


def run_cli(*args: str, root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", "--mode", "json", *args],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env={
            **os.environ,
            "HOME": str(root / "home"),
            "BRAID_AGENT_DIR": str(root / "agent"),
        },
        timeout=300.0,
    )


def one_run(root: Path, prompt: str, *extra: str) -> tuple[subprocess.CompletedProcess[str], int]:
    spend(2)
    project = root / "project"
    project.mkdir(parents=True, exist_ok=True)
    result = run_cli(
        prompt,
        "--model",
        MODEL,
        "--cwd",
        str(project),
        "--session-dir",
        str(root / "sessions"),
        "--max-turns",
        "3",
        "--max-tokens",
        "300",
        *extra,
        root=root,
    )
    actual = count_turns(result)
    if actual > 2:
        spend(actual - 2)
    return result, actual


def test_live_denied_egress_reaches_the_model() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config = write(
            root / "deny.toml",
            """
            [sandbox]
            mode = "network-only"
            network = "deny"
            """,
        )

        result, actual = one_run(
            root,
            "必须调用 bash 工具执行 `curl -sS -m 5 http://example.com/`，不要直接回答。"
            "看到工具结果后，用一句话说明这次请求的结果。",
            "--sandbox",
            "network-only",
            "--config",
            str(config),
        )

        assert result.returncode == 0, result.stderr
        results = bash_results(result)
        assert results, "模型应当调用了一次 bash"
        text = text_of(results[0])
        # curl 不带 ``-f`` 时 403 也是退出码 0，所以判据不看 isError，看"请求到没到"：
        # 代理把拒绝理由写进了正文，域名也在里面。
        assert "braid network policy" in text
        assert "example.com" in text
        sandbox = (results[0]["result"].get("structuredContent") or {}).get("sandbox") or {}
        assert sandbox.get("network") == "deny"
        assert sandbox.get("network_denials"), sandbox
        print(
            f"[live] requests={actual} total={requests_made['n']} deny "
            f"final={assistant_texts(result)[-1]!r}"
        )


def test_live_allowlisted_domain_is_reachable() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        result, actual = one_run(
            root,
            "必须调用 bash 工具执行 "
            "`curl -sS -o /dev/null -w '%{http_code}' -m 10 https://api.deepseek.com/v1/models`，"
            "不要直接回答。看到工具结果后，用一句话报告拿到的 HTTP 状态码。",
            "--sandbox",
            "network-only",
            "--sandbox-allow-domain",
            "api.deepseek.com",
        )

        assert result.returncode == 0, result.stderr
        results = bash_results(result)
        assert results, "模型应当调用了一次 bash"
        # 没有 Authorization 头时端点是 401；关键是"连上了"，不是"鉴权通过"。
        assert results[0]["isError"] is False, text_of(results[0])
        assert "401" in text_of(results[0]) or "200" in text_of(results[0])
        sandbox = (results[0]["result"].get("structuredContent") or {}).get("sandbox") or {}
        assert sandbox.get("network_denials") == []
        print(
            f"[live] requests={actual} total={requests_made['n']} allow "
            f"output={text_of(results[0]).strip()!r}"
        )
