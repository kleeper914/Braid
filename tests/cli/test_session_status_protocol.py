"""协议通道：RPC ``get_state`` 的新字段与 JSON ``agent_settled`` 的累计用量。

``get_state`` 的 golden 保证四组新字段的键与值类型不变，同时逐项检查
``RpcSessionState`` 的既有字段一个不少。JSON 模式的两轮对话证明客户端不必自己
累加 ``message_end``：收尾事件直接给出整段会话的账单。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from _rpc_process import HELLO, ROOT, RpcProcess

TWO_PROMPTS = ROOT / "fixtures" / "scripts" / "two_prompts.json"


@pytest.fixture(autouse=True)
def _isolated_agent_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """隔离全局配置根：开发机上的用户技能会注册 skill 工具，工具数不再是固定值。"""
    monkeypatch.setenv("BRAID_AGENT_DIR", str(tmp_path / "agent"))


LEGACY_KEYS = {
    "model",
    "thinkingLevel",
    "isStreaming",
    "isCompacting",
    "steeringMode",
    "followUpMode",
    "autoCompactionEnabled",
    "messageCount",
    "pendingMessageCount",
    "sessionId",
}


def start() -> RpcProcess:
    return RpcProcess("--model", "faux/faux-1", "--script", str(HELLO), "--no-session")


def assert_shape(state: dict[str, Any]) -> None:
    """验收 3：四个新增字段的键与值类型固定。"""
    assert LEGACY_KEYS.issubset(state)
    assert {"usage", "context", "cost", "tools"}.issubset(state)

    usage = state["usage"]
    assert set(usage) == {
        "input",
        "output",
        "cacheRead",
        "cacheWrite",
        "cacheHitRate",
        "totalTokens",
    }
    assert all(
        type(usage[key]) is int
        for key in ("input", "output", "cacheRead", "cacheWrite", "totalTokens")
    )
    # 派生值：0–1 的命中率，客户端不必自己按公式算一遍。
    assert type(usage["cacheHitRate"]) is float

    context = state["context"]
    assert set(context) == {
        "model",
        "contextWindow",
        "usageTokens",
        "trailingTokens",
        "tokens",
        "percent",
        "autoCompactionEnabled",
        "reserveTokens",
        "threshold",
        "remainingTokens",
        "nearLimit",
    }
    assert type(context["model"]) is str
    for key in (
        "contextWindow",
        "usageTokens",
        "trailingTokens",
        "tokens",
        "reserveTokens",
        "threshold",
        "remainingTokens",
    ):
        assert type(context[key]) is int, key
    assert type(context["percent"]) is float
    assert type(context["autoCompactionEnabled"]) is bool
    assert type(context["nearLimit"]) is bool

    cost = state["cost"]
    assert set(cost) == {"input", "output", "cacheRead", "cacheWrite", "total"}
    assert all(type(value) is float for value in cost.values())

    tools = state["tools"]
    assert set(tools) == {"count", "names", "queueLength"}
    assert type(tools["count"]) is int
    assert type(tools["queueLength"]) is int
    assert isinstance(tools["names"], list)
    assert all(type(name) is str for name in tools["names"])


def test_get_state_fields_are_type_stable_and_accumulate() -> None:
    rpc = start()
    try:
        rpc.send({"id": "s1", "type": "get_state"})
        first = rpc.read()
        rpc.send({"id": "p", "type": "prompt", "message": "你好"})
        rpc.read_until(lambda record: record.get("type") == "agent_settled")
        rpc.send({"id": "s2", "type": "get_state"})
        second = rpc.read()
    finally:
        code = rpc.close()

    assert code == 0
    assert rpc.stderr == []
    assert first["id"] == "s1" and first["success"] is True
    assert second["id"] == "s2" and second["success"] is True
    assert_shape(first["data"])
    assert_shape(second["data"])

    before, after = first["data"], second["data"]
    assert before["context"]["contextWindow"] == 128000
    assert before["context"]["threshold"] == 128000 - 16384
    assert before["autoCompactionEnabled"] is True
    assert before["tools"]["count"] == 12
    assert before["usage"]["totalTokens"] == 0
    assert after["usage"]["totalTokens"] > 0
    assert after["context"]["tokens"] == (
        after["context"]["usageTokens"] + after["context"]["trailingTokens"]
    )

    ends = [
        record["message"]["usage"]
        for record in rpc.records
        if record.get("type") == "message_end"
        and record.get("message", {}).get("role") == "assistant"
    ]
    assert ends
    assert after["usage"]["totalTokens"] == sum(item["totalTokens"] for item in ends)
    assert after["usage"]["input"] == sum(item["input"] for item in ends)


def test_json_agent_settled_carries_the_cumulative_usage() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--mode",
            "json",
            "--model",
            "faux/faux-1",
            "--script",
            str(TWO_PROMPTS),
            "--no-session",
            "--no-context-files",
            "第一问",
            "第二问",
        ],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=180.0,
    )
    assert result.returncode == 0, result.stderr
    records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    settled = [record for record in records if record["type"] == "agent_settled"]
    ends = [
        record["message"]["usage"]
        for record in records
        if record.get("type") == "message_end"
        and record.get("message", {}).get("role") == "assistant"
    ]
    assert len(settled) == 2
    assert len(ends) == 2
    assert settled[0]["aborted"] is False
    assert settled[0]["usage"]["totalTokens"] == ends[0]["totalTokens"]
    assert settled[1]["usage"]["totalTokens"] == sum(item["totalTokens"] for item in ends)
    assert settled[1]["usage"]["input"] == sum(item["input"] for item in ends)
    assert settled[1]["usage"]["output"] == sum(item["output"] for item in ends)
