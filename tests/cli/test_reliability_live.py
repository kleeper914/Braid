"""真实端点实测：工具执行超时在真实模型手里的完整链路。

```bash
uv run pytest tests/cli/test_reliability_live.py -m network -q -s
```

**请求预算：一次进程，最多 2 次请求（硬上限 5）。** 一次进程 = 一个工具调用回合
加一个基于结果的回答回合。

凭证与端点来自真实的 ``~/.braid/settings.json``（不注入环境变量、不改 ``HOME``），
所以这条用例同时回答两件事：

1. settings.json 里的模型真的能按 ``timeout`` 参数调用 ``bash``；
2. 一条被掐断的命令会以 ``is_error`` 工具结果回到模型，run 继续跑完并给出回答，
   而不是让会话挂在那里。

模型可能不传 ``timeout``。那样命令会一直跑到默认的 120 秒，这条用例必须红——
它检验的正是"模型给的时长真的被用上了"，红比"看起来通过"更有价值。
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

#: 模型请求硬上限。超过即失败，宁可红也不要继续花钱。
MAX_REQUESTS = 5

PROMPT = (
    "这是自动化验证。必须且只能调用一次 bash 工具，参数为 "
    '{"command": "sleep 30", "timeout": 2}。先不要解释，直接发起调用；'
    "拿到工具结果后用一句话复述其中的关键句，不要再调用任何工具。"
)

OK_PROMPT = (
    "这是自动化验证。必须且只能调用一次 bash 工具，参数为 "
    '{"command": "echo braid-ok", "timeout": 10}。先不要解释，直接发起调用；'
    "拿到工具结果后只回答它输出的那一行。"
)


def real_model() -> str:
    """真实 ``~/.braid/settings.json`` 里的模型，拼成 ``provider/id``。"""
    path = Path.home() / ".braid" / "settings.json"
    if not path.is_file():
        pytest.skip(f"没有 {path}，请先写入 base_url / apikey / model")
    document = json.loads(path.read_text(encoding="utf-8"))
    model = document.get("model")
    if not model:
        pytest.skip("settings.json 里没有 model")
    assert document.get("apikey"), "settings.json 里没有 apikey"
    return f"custom/{model}"


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def of_type(items: list[dict[str, object]], kind: str) -> list[dict[str, object]]:
    return [item for item in items if item["type"] == kind]


def test_a_real_model_hits_the_bash_timeout_and_the_run_continues(workdir: Path) -> None:
    model = real_model()
    items, stderr = run_json_model(model, PROMPT)
    ends = [item for item in of_type(items, "tool_execution_end") if item["toolName"] == "bash"]
    assert len(ends) == 1, f"应当只有一次 bash 调用，实际 {len(ends)}；stderr={stderr}"

    outcome = ends[0]
    tool_result = outcome["result"]
    assert isinstance(tool_result, dict)
    text = "".join(
        block["text"]
        for block in tool_result["content"]  # type: ignore[union-attr]
        if block.get("type") == "text"
    )
    assert outcome["isError"] is True, "超时的命令必须是错误结果"
    assert "Command timed out after 2 seconds" in text, text

    # run 没有被打断：模型拿到了失败结果，并在同一次运行里给出了回答。
    messages = of_type(items, "message_end")
    assert len(messages) >= 3, [item["message"]["role"] for item in messages]
    assert len(messages) <= MAX_REQUESTS
    print(f"\n[live] 模型 {model} · message_end={len(messages)}")
    print(f"[live] 工具结果：{text.strip()}")


def test_a_real_model_still_gets_a_normal_result(workdir: Path) -> None:
    """加了上限之后，正常调用照旧：成功结果不带错误标记，内容原样回到模型。"""
    model = real_model()
    items, stderr = run_json_model(model, OK_PROMPT)
    ends = [item for item in of_type(items, "tool_execution_end") if item["toolName"] == "bash"]
    assert len(ends) == 1, f"应当只有一次 bash 调用，实际 {len(ends)}；stderr={stderr}"

    outcome = ends[0]
    tool_result = outcome["result"]
    assert isinstance(tool_result, dict)
    text = "".join(
        block["text"]
        for block in tool_result["content"]  # type: ignore[union-attr]
        if block.get("type") == "text"
    )
    assert outcome["isError"] is False
    assert text.strip() == "braid-ok"

    messages = of_type(items, "message_end")
    assert len(messages) <= MAX_REQUESTS
    print(f"\n[live] 模型 {model} · message_end={len(messages)}")
    print(f"[live] 工具结果：{text.strip()}")


def run_json_model(model: str, prompt: str) -> tuple[list[dict[str, object]], str]:
    """跑一次 ``--mode json`` 的真实调用，返回事件记录与 stderr。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"BRAID_AGENT_DIR", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"}
    }
    env["BRAID_MODEL"] = ""

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--mode",
            "json",
            "--no-session",
            "--no-context-files",
            "--no-retry",
            "--max-tokens",
            "256",
            "--model",
            model,
            "--cwd",
            str(ROOT),
            "--tools",
            "bash",
            prompt,
        ],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=env,
        timeout=180.0,
    )
    assert result.returncode == 0, f"退出码 {result.returncode}\nstderr={result.stderr}"
    items = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    return items, result.stderr
