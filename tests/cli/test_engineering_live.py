"""真实端点实测：argparse 的位置参数顺序、工具结果清理在真实会话里落地。

```bash
uv run pytest tests/cli/test_engineering_live.py -m network -q -s
```

**请求预算：两个用例合计 3 次请求（硬上限 5）。** 第一条是"提示写在选项前面"的单发，
第二段是一次工具调用加一次收尾回答。

凭证与端点来自真实的 ``~/.braid/settings.json``（不改 ``HOME``、不注入模型环境变量）。

为什么这两条值得花真实请求：位置参数与选项交错是 argparse 迁移唯一可能悄悄改变
产品行为的地方；工具结果清理要证明"清理之后模型仍然给出结论"，离线用例只能证明
请求上下文里的文本被替换了，证明不了真实模型还看得懂。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import pytest

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]

#: 每个用例的模型请求硬上限。
MAX_REQUESTS = 5


def real_model_spec() -> str:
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


def clean_env() -> dict[str, str]:
    """去掉可能改写配置来源的变量，让请求只能走 settings.json 那一条。"""
    return {
        key: value
        for key, value in os.environ.items()
        if key not in {"BRAID_AGENT_DIR", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "BRAID_MODEL"}
    }


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "work").mkdir()
        yield root


def _records(path: Path) -> list[dict[str, object]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def test_prompt_may_precede_options_on_a_real_endpoint(workdir: Path) -> None:
    """``braid "任务" --model x``：位置参数在前、选项在后，真实端点照常回答。"""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "用一句话说明什么是上下文窗口",
            "--model",
            real_model_spec(),
            "--no-context-files",
            "--no-mcp",
            "--no-retry",
            "--max-tokens",
            "256",
            "--tools",
            "read",
            "--session-dir",
            str(workdir / "sessions"),
            "--cwd",
            str(workdir / "work"),
        ],
        input="",
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=clean_env(),
        timeout=240.0,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip(), "单发没有输出"
    files = sorted((workdir / "sessions").glob("*.jsonl"))
    assert len(files) == 1, files
    assistants = [
        record
        for record in _records(files[0])
        if record.get("type") == "message"
        and isinstance(record.get("message"), dict)
        and cast("dict[str, object]", record["message"]).get("role") == "assistant"
    ]
    assert 1 <= len(assistants) <= MAX_REQUESTS
    answer = [line for line in result.stdout.splitlines() if line.strip()][-1]
    print(f"\n[live] 单发回答：{answer[:120]}")


def test_tool_results_are_cleaned_on_a_real_session(workdir: Path) -> None:
    """一次真实工具调用之后，旧结果被换成一行摘要，会话文件里留下 context_edit。

    触发条件故意调到最低（``trigger_ratio = 0.0001``、``keep_recent = 0``、
    ``min_chars = 0``）：只要有一丁点上下文，第二次请求之前就会写一条
    ``context_edit``。正常配置下这些阈值是 0.6 / 保留 8 条 / 1000 字符，任何一条
    都不会允许"连最新结果都清掉"。所以这里断言的是**接线**：条目被写出来、
    替换文本进会话文件、原始条目仍在树上、模型照常结束这次 run。
    """
    target = workdir / "work" / "notes.txt"
    target.write_text("第一行：买菜\n第二行：写代码\n第三行：睡觉\n", encoding="utf-8")
    config = workdir / "tight.json"
    config.write_text(
        json.dumps(
            {
                "compaction": {
                    "enabled": True,
                    "reserve_tokens": 1000,
                    "keep_recent_tokens": 20000,
                    "tool_results": {
                        "enabled": True,
                        "keep_recent": 0,
                        "min_chars": 0,
                        "trigger_ratio": 0.0001,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    script = "\n".join(
        [
            "用 read 工具读一下 notes.txt，然后一句话说出里面有几件事",
            "/quit",
        ]
    )

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--repl",
            "--model",
            real_model_spec(),
            "--config",
            str(config),
            "--no-context-files",
            "--no-mcp",
            "--no-retry",
            "--max-tokens",
            "256",
            "--tools",
            "read",
            "--session-dir",
            str(workdir / "sessions"),
            "--cwd",
            str(workdir / "work"),
        ],
        input=script + "\n",
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=clean_env(),
        timeout=300.0,
    )

    assert result.returncode == 0, result.stderr
    files = sorted((workdir / "sessions").glob("*.jsonl"))
    assert len(files) == 1, files
    records = _records(files[0])
    edits = [record for record in records if record.get("type") == "context_edit"]
    assert edits, "真实会话里没有产生 context_edit 条目"

    target_id = str(edits[0]["targetId"])
    replaced = [record for record in records if record.get("id") == target_id]
    assert replaced and replaced[0].get("type") == "message"
    message = cast("dict[str, object]", replaced[0]["message"])
    assert message.get("role") == "toolResult"

    # 清理写进会话文件的是替换文本，原始条目仍在树上。
    replacement = cast("dict[str, object]", edits[0]["replacement"])
    content = cast("list[dict[str, object]]", replacement["content"])
    assert str(content[0]["text"]).startswith("[工具结果已清理：read")

    responses = [
        cast("dict[str, object]", record["message"])
        for record in records
        if record.get("type") == "message"
        and isinstance(record.get("message"), dict)
        and cast("dict[str, object]", record["message"]).get("role") == "assistant"
    ]
    assert 1 <= len(responses) <= MAX_REQUESTS
    # 清理之后模型仍然把这次 run 说完：助手回答里有文本，不是空消息。
    texts = [
        str(block.get("text", ""))
        for response in responses
        for block in cast("list[dict[str, object]]", response.get("content") or [])
        if block.get("type") == "text"
    ]
    assert any(text.strip() for text in texts), responses
    print(f"\n[live] 请求数（助手消息）：{len(responses)}")
    print(f"[live] 清理条目：{len(edits)} 条，替换文本：{content[0]['text']}")
    print(f"[live] 回答：{''.join(texts).strip()[:120]}")
