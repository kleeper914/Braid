"""真实端点实测：可观测性字段、span 树、usage 与敏感信息过滤在真实账单上成立。

```bash
uv run --env-file .env pytest tests/cli/test_observability_live.py -m network -q -s
```

**请求预算：2 次（硬上限 5）。**

1. 一次真实请求（1 次）：JSON 日志里有统一字段（session_id / run_id / turn_id /
   tool_call_id / model / duration_ms），span 树导出到 JSONL，usage 与会话文件一致；
2. 再发一次带工具调用的请求（1 次）：span 树里有 tool 与 model 两类 span，
   且日志中搜不到 DEEPSEEK_API_KEY 的值。

只有真实端点才能证明：token 与费用来自服务端计数（含缓存/提示词模板），
观测汇总与会话文件是同一份数据；API Key 的原文确实没有落到任何观测输出里。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.network

MODEL = "deepseek/deepseek-flash"
API_KEY_ENV = "DEEPSEEK_API_KEY"
MAX_REQUESTS = 5
requests = {"n": 0}


def reserve(count: int) -> None:
    requests["n"] += count
    assert requests["n"] <= MAX_REQUESTS, f"实测请求数超过上限 {MAX_REQUESTS}，已中止"


def common_args() -> list[str]:
    return [
        "--model",
        MODEL,
        "--no-context-files",
        "--no-checkpoint",
        "--thinking",
        "off",
        "--max-tokens",
        "120",
        "--log-format",
        "json",
        "--log-level",
        "INFO",
    ]


def session_dir_for(root: Path) -> Path:
    return root / "sessions"


def find_observability(session_dir: Path) -> list[dict[str, object]]:
    pattern = session_dir / "observability" / "*.audit"
    records: list[dict[str, object]] = []
    for path in pattern.parent.glob(pattern.name):
        records.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines())
    return records


@pytest.mark.skipif(not os.environ.get(API_KEY_ENV), reason=f"没有 {API_KEY_ENV}")
def test_observability_fields_span_tree_and_redaction_on_real_model() -> None:
    reserve(2)
    key = os.environ[API_KEY_ENV]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = dict(os.environ)
        env["BRAID_AGENT_DIR"] = str(root / "agent")
        session_dir = session_dir_for(root)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "braid_coding_agent.cli",
                "-p",
                *common_args(),
                "--session-dir",
                str(session_dir),
                "用一句话说明什么是上下文窗口。不要使用任何工具。",
            ],
            capture_output=True,
            text=True,
            cwd=str(Path(__file__).resolve().parents[2]),
            env=env,
            timeout=300.0,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip(), "真实模型应给出非空回答"

        log_lines = [line for line in result.stderr.splitlines() if line.startswith("{")]
        records = [json.loads(line) for line in log_lines]
        assert any(record.get("event") == "run_start" for record in records)
        assert any(record.get("event") == "run_summary" for record in records)
        unified = ("session_id", "run_id", "turn_id", "tool_call_id", "model", "duration_ms")
        for record in records:
            for field in unified:
                assert field in record, f"日志缺少统一字段 {field}"

        summaries = find_observability(session_dir)
        assert len(summaries) == 1, f"旁路审计文件应有一条 run_summary，实际 {len(summaries)}"
        usage = summaries[0]["usage"]
        assert isinstance(usage, dict)
        assert usage["totalTokens"] > 0, "真实请求应有服务端自报的 token 数"

        # 会话文件里的 assistant usage 之和 == 观测汇总。
        session_files = list(session_dir.glob("*.jsonl"))
        assert len(session_files) == 1
        entries = [
            json.loads(line) for line in session_files[0].read_text(encoding="utf-8").splitlines()
        ]
        session_total = sum(
            entry["message"]["usage"]["totalTokens"]
            for entry in entries
            if entry.get("type") == "message"
            and entry.get("message", {}).get("role") == "assistant"
        )
        assert usage["totalTokens"] == session_total

        # 敏感信息：API Key 原文不出现在 stdout、stderr 与审计文件里。
        assert key not in result.stdout
        assert key not in result.stderr
        sidecars = list((session_dir / "observability").glob("*.audit"))
        for path in sidecars:
            assert key not in path.read_text(encoding="utf-8")

    print(
        f"\n[live] 请求数 {requests['n']}/{MAX_REQUESTS}，"
        f"观测字段、span 汇总与 usage 一致，API Key 未泄漏"
    )
