"""S29 真实端点实测：edit 在 GBK 文件上拒绝默认编辑、按 encoding 成功编辑。

```bash
uv run --env-file .env pytest tests/cli/test_edit_utf8_live.py -m network -q -s
```

整份实测的真实请求硬上限为 5 次（``--max-turns 3``、只给 ``edit`` 一个工具，
:data:`MAX_REAL_REQUESTS` 在两次进程之间累计）。两条用例各证明一件离线测试证明不了的事：

1. 真实模型调用 edit 编辑 GBK 文件时，工具结果是 is_error，磁盘字节完全不变，
   模型拿到的错误文本包含失败字节位置与 encoding 建议。
2. 真实模型按提示传入 encoding="gbk" 后编辑成功，写回仍是 GBK 字节，
   details.encoding 记录本次使用的编码。

``.env`` 注入 ``DEEPSEEK_API_KEY``。``--no-context-files`` 关闭项目规则，
``--no-retry`` 避免瞬时故障产生额外请求，``--max-tokens 256`` 压住输出预算。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]
API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL = "deepseek/deepseek-flash"
MAX_REAL_REQUESTS = 5
real_requests = {"n": 0}

GBK_TEXT = "状态：待办\n编号：A1\n"

REJECT_PROMPT = (
    "工作区里有 gbk.txt，这个文件使用 GBK 编码。必须调用一次 edit 工具，"
    '参数 path 为 gbk.txt，edits 为 [{"oldText": "A1", "newText": "A2"}]，'
    "不要传 encoding 参数，也不要改变文件编码。"
    "工具返回错误后，用一句话说明错误原因并立刻结束，不要重试其他写法。"
)

ENCODING_PROMPT = (
    "工作区里有 gbk2.txt，这个文件使用 GBK 编码。必须调用一次 edit 工具把其中的待办改成完成，"
    '参数 path 为 gbk2.txt，必须带上 "encoding": "gbk"，'
    'edits 为 [{"oldText": "待办", "newText": "完成"}]，不要改变文件编码。'
    "改完只回答改好了。"
)


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def require_key() -> str:
    key = os.environ.get(API_KEY_ENV)
    if not key:
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    return key


def records(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def of_type(items: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [item for item in items if item.get("type") == kind]


def edit_ends(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for item in of_type(items, "tool_execution_end") if item.get("toolName") == "edit"]


def result_text(result: Any) -> str:
    return "".join(
        str(block.get("text", "")) for block in result.get("content", []) if isinstance(block, dict)
    )


def assistant_messages(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """一条助手消息对应一次真实请求；user 与 toolResult 也有 message_end，不算请求。"""
    return [
        item
        for item in of_type(items, "message_end")
        if isinstance(item.get("message"), dict) and item["message"].get("role") == "assistant"
    ]


def usage_lines(items: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for item in assistant_messages(items):
        message = item["message"]
        usage = message.get("usage") or {}
        lines.append(
            f"input={usage.get('input')} output={usage.get('output')} "
            f"cacheRead={usage.get('cacheRead')} stopReason={message.get('stopReason')}"
        )
    return lines


def run_cli(prompt: str, project: Path) -> subprocess.CompletedProcess[str]:
    assert real_requests["n"] < MAX_REAL_REQUESTS, f"实测请求数已达上限 {MAX_REAL_REQUESTS}"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pi_coding_agent.cli",
            "--model",
            MODEL,
            "--max-tokens",
            "256",
            "--max-turns",
            "3",
            "--no-retry",
            "--no-session",
            "--no-context-files",
            "--tools",
            "edit",
            "--cwd",
            str(project),
            "--mode",
            "json",
            prompt,
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={**os.environ, "PI_CODING_AGENT_DIR": str(project / "agent-dir")},
        timeout=300.0,
    )
    real_requests["n"] += len(assistant_messages(records(result)))
    assert real_requests["n"] <= MAX_REAL_REQUESTS, (
        f"整份实测请求数 {real_requests['n']} 超过上限 {MAX_REAL_REQUESTS}"
    )
    return result


def test_real_model_cannot_silently_rewrite_a_gbk_file(workdir: Path) -> None:
    require_key()
    target = workdir / "gbk.txt"
    original = GBK_TEXT.encode("gbk")
    target.write_bytes(original)

    result = run_cli(REJECT_PROMPT, workdir)

    assert result.returncode == 0, result.stderr
    items = records(result)
    ends = edit_ends(items)
    assert ends, f"模型没有调用 edit；stdout={result.stdout[:800]}"
    assert any(item["isError"] for item in ends), ends
    error_text = " ".join(result_text(item["result"]) for item in ends)
    assert "not valid utf-8" in error_text
    assert "left unchanged" in error_text
    assert target.read_bytes() == original

    requests = len(assistant_messages(items))
    assert requests <= MAX_REAL_REQUESTS, f"实测请求数 {requests} 超过上限"
    print(
        f"\n[live] 拒绝路径：model={MODEL} key={API_KEY_ENV} "
        f"本进程 {requests} 次，整份累计 {real_requests['n']}/{MAX_REAL_REQUESTS} 次"
    )
    for line in usage_lines(items):
        print(f"[live]   {line}")
    print(f"[live]   工具错误：{error_text[:300]}")
    print(f"[live]   文件字节不变：{target.read_bytes() == original}（{len(original)} 字节）")


def test_real_model_edits_a_gbk_file_when_encoding_is_given(workdir: Path) -> None:
    require_key()
    target = workdir / "gbk2.txt"
    original = GBK_TEXT.encode("gbk")
    target.write_bytes(original)

    result = run_cli(ENCODING_PROMPT, workdir)

    assert result.returncode == 0, result.stderr
    items = records(result)
    ends = edit_ends(items)
    assert ends, f"模型没有调用 edit；stdout={result.stdout[:800]}"
    successes = [item for item in ends if not item["isError"]]
    assert successes, [result_text(item["result"]) for item in ends]
    assert all(item["result"]["details"].get("encoding") == "gbk" for item in successes)
    assert target.read_bytes() == "状态：完成\n编号：A1\n".encode("gbk")

    requests = len(assistant_messages(items))
    assert requests <= MAX_REAL_REQUESTS, f"实测请求数 {requests} 超过上限"
    print(
        f"\n[live] 成功路径：model={MODEL} key={API_KEY_ENV} "
        f"本进程 {requests} 次，整份累计 {real_requests['n']}/{MAX_REAL_REQUESTS} 次"
    )
    for line in usage_lines(items):
        print(f"[live]   {line}")
    print(f"[live]   edit 调用 {len(ends)} 次，成功 {len(successes)} 次，encoding=gbk")
    print(f"[live]   工具结果：{result_text(successes[-1]['result'])[:200]}")
    print(f"[live]   写回字节按 GBK 解码：{target.read_bytes().decode('gbk')!r}")
