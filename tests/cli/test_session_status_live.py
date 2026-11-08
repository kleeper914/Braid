"""S27 真实端点实测：累计用量与上下文状态在真实账单上是否成立。

```bash
uv run --env-file .env pytest tests/cli/test_session_status_live.py -m network -q -s
```

**请求预算：3 次（硬上限 5）。**

1. JSON 模式两轮对话（2 次请求）：``agent_settled.usage`` 必须等于两条
   ``message_end`` 自报的用量之和，客户端因此不需要自己累加。
2. RPC 一轮对话（1 次请求）：``get_state`` 的 ``usage`` / ``context`` / ``cost`` /
   ``tools`` 在请求前后有真实数值，``contextWindow - 16384`` 等于触发线。

离线用例用 faux 的估算用量只能证明形状；真实端点返回的是服务端计数（含缓存命中、
思考块与提示词模板），这两条补的是"数字本身对不对"这一段。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any

import pytest
from _rpc_process import ROOT, RpcProcess

pytestmark = pytest.mark.network

MODEL = "deepseek/deepseek-flash"
API_KEY_ENV = "DEEPSEEK_API_KEY"
RESERVE_TOKENS = 16_384

#: 硬性请求上限。超过它直接断言失败，宁可测试红也不要继续花钱。
MAX_REQUESTS = 5
requests = {"n": 0}


def reserve(count: int) -> None:
    requests["n"] += count
    assert requests["n"] <= MAX_REQUESTS, f"实测请求数超过上限 {MAX_REQUESTS}，已中止"


def common_args() -> list[str]:
    return [
        "--model",
        MODEL,
        "--no-session",
        "--no-context-files",
        "--thinking",
        "off",
        "--max-tokens",
        "200",
    ]


def assistant_usages(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        record["message"]["usage"]
        for record in records
        if record.get("type") == "message_end"
        and record.get("message", {}).get("role") == "assistant"
    ]


@pytest.mark.skipif(not os.environ.get(API_KEY_ENV), reason=f"没有 {API_KEY_ENV}")
def test_json_settled_usage_matches_the_real_message_end_totals() -> None:
    reserve(2)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pi_coding_agent.cli",
            "--mode",
            "json",
            *common_args(),
            "用一句话说明什么是上下文窗口，不要使用任何工具。",
            "再补充一句，不要使用任何工具。",
        ],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=300.0,
    )
    assert result.returncode == 0, result.stderr
    records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    settled = [record for record in records if record["type"] == "agent_settled"]
    usages = assistant_usages(records)
    assert len(usages) == 2, result.stdout[-2000:]
    assert len(settled) == 2

    last = settled[1]["usage"]
    assert last["input"] == sum(item["input"] for item in usages)
    assert last["output"] == sum(item["output"] for item in usages)
    assert last["cacheRead"] == sum(item["cacheRead"] for item in usages)
    assert last["totalTokens"] == sum(item["totalTokens"] for item in usages)
    assert last["input"] > 0 and usages[1]["input"] > 0

    print(
        f"\n[live] JSON requests={requests['n']} "
        f"input={last['input']} output={last['output']} "
        f"cacheRead={last['cacheRead']} total={last['totalTokens']} "
        f"two_round_inputs={[item['input'] for item in usages]}"
    )


@pytest.mark.skipif(not os.environ.get(API_KEY_ENV), reason=f"没有 {API_KEY_ENV}")
def test_rpc_get_state_reports_real_usage_and_context() -> None:
    reserve(1)
    rpc = RpcProcess(*common_args(), timeout=180.0)
    try:
        rpc.send({"id": "s1", "type": "get_state"})
        before = rpc.read()
        rpc.send(
            {"id": "p", "type": "prompt", "message": "用一句话说明上下文窗口，不要使用任何工具。"}
        )
        rpc.read_until(lambda record: record.get("type") == "agent_settled", timeout=180.0)
        rpc.send({"id": "s2", "type": "get_state"})
        after = rpc.read()
    finally:
        code = rpc.close()

    assert code == 0, "".join(rpc.stderr)
    assert before["success"] is True and after["success"] is True
    first, second = before["data"], after["data"]
    assert first["usage"]["totalTokens"] == 0
    assert second["usage"]["input"] > 0
    assert second["context"]["contextWindow"] == first["model"]["contextWindow"]
    assert second["context"]["threshold"] == first["model"]["contextWindow"] - RESERVE_TOKENS
    assert second["context"]["usageTokens"] > 0
    assert second["context"]["tokens"] == (
        second["context"]["usageTokens"] + second["context"]["trailingTokens"]
    )
    assert 0 < second["context"]["percent"] < 100
    assert second["tools"]["count"] == 7
    assert isinstance(second["cost"]["total"], float)

    usages = assistant_usages(rpc.records)
    assert len(usages) == 1
    assert second["usage"]["totalTokens"] == usages[0]["totalTokens"]

    print(
        f"\n[live] RPC requests={requests['n']} "
        f"input={second['usage']['input']} output={second['usage']['output']} "
        f"cacheRead={second['usage']['cacheRead']} cost=${second['cost']['total']:.6f} "
        f"context={second['context']['tokens']}/{second['context']['contextWindow']} "
        f"threshold={second['context']['threshold']}"
    )
