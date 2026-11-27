"""真实端点实测：``--continue`` 续接与 ``/rewind`` 回退。

```bash
uv run pytest tests/cli/test_session_experience_live.py -m network -q -s
```

**请求预算：两个用例各两次请求，合计 4 次（硬上限 5）。**

凭证与端点来自真实的 ``~/.braid/settings.json``（不改 ``HOME``、不注入模型环境变量），
所以这条用例同时回答三件事：

1. 第二个进程真的接在第一个进程的会话文件上，而不是另开一份；
2. ``/rewind`` 在真实模型产生的转录上把分支拨回去，并且会话文件里留下可重放的一行；
3. 回退之后继续对话仍然能拿到回答（上下文没有停在半句话上）。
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

#: 每个用例的模型请求硬上限。超过即失败，宁可红也不要继续花钱。
MAX_REQUESTS = 5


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


def clean_env() -> dict[str, str]:
    """去掉可能改写配置来源的变量，让请求只能走 settings.json 那一条。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"BRAID_AGENT_DIR", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "BRAID_MODEL"}
    }
    return env


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "work").mkdir()
        yield root


def run_braid(workdir: Path, *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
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
            *args,
        ],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=clean_env(),
        timeout=180.0,
    )


def session_files(workdir: Path) -> list[Path]:
    return sorted((workdir / "sessions").glob("*.jsonl"))


def records(path: Path) -> list[dict[str, object]]:
    text = path.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def text_of(message: dict[str, object]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(block.get("text", "") for block in content if isinstance(block, dict))
    return ""


def assistant_texts(path: Path) -> list[str]:
    return [
        text_of(record["message"])  # type: ignore[arg-type]
        for record in records(path)
        if record.get("type") == "message"
        and isinstance(record.get("message"), dict)
        and record["message"].get("role") == "assistant"  # type: ignore[union-attr]
    ]


def user_texts(path: Path) -> list[str]:
    return [
        text_of(record["message"])  # type: ignore[arg-type]
        for record in records(path)
        if record.get("type") == "message"
        and isinstance(record.get("message"), dict)
        and record["message"].get("role") == "user"  # type: ignore[union-attr]
    ]


def test_continue_appends_to_the_previous_session_with_a_real_model(workdir: Path) -> None:
    model = real_model()
    first = run_braid(workdir, "-p", "记住数字 41，只回答「记住了」", "--model", model)
    assert first.returncode == 0, first.stderr
    files = session_files(workdir)
    assert len(files) == 1, f"第一次运行应当只产生一份会话，实际 {files}"

    second = run_braid(
        workdir,
        "--continue",
        "-p",
        "41 加 1 等于多少？只回答数字",
        "--model",
        model,
        "--mode",
        "json",
    )
    assert second.returncode == 0, second.stderr
    assert "续接会话" in second.stderr
    # 续接，不是新开。
    assert session_files(workdir) == files

    questions = user_texts(files[0])
    assert len(questions) == 2, questions
    assert "41 加 1" in questions[1]
    answers = assistant_texts(files[0])
    assert answers, "第二轮没有留下助手消息"
    print(f"\n[live] 续接会话：{files[0].name}")
    print(f"[live] 第二轮回答：{answers[-1].strip()[:80]}")
    # 两轮 = 2 次请求，硬上限 5。
    assert len(answers) + len(questions) <= MAX_REQUESTS
    assert "42" in answers[-1]


def test_rewind_drops_the_last_turn_and_keeps_the_session_usable(workdir: Path) -> None:
    model = real_model()
    script = "\n".join(
        [
            "记住数字 7，只回答「记住了」",
            "/rewind 1 --conversation",
            "8 加 1 等于多少？只回答数字",
            "/quit",
        ]
    )
    result = run_braid(workdir, "--repl", "--model", model, stdin=script + "\n")
    assert result.returncode == 0, result.stderr
    assert "已回退到第 1 轮提问之前" in result.stdout

    files = session_files(workdir)
    assert len(files) == 1
    entries = records(files[0])
    summaries = [entry for entry in entries if entry.get("type") == "branch_summary"]
    assert len(summaries) == 1, "回退必须在会话文件里留下一行摘要"
    summary = summaries[0]
    assert "回退" in str(summary.get("summary"))
    # 被放弃的那一轮仍在文件里（追加式），只是不在活动分支上。
    assert any("记住数字 7" in text for text in user_texts(files[0]))

    answers = assistant_texts(files[0])
    assert answers, "回退之后继续提问没有拿到回答"
    print(f"\n[live] 会话：{files[0].name}")
    print(f"[live] 回退摘要：{summary.get('summary')}")
    print(f"[live] 回退后回答：{answers[-1].strip()[:80]}")
    # 两次提问 = 2 次请求；文件里的消息条数不超过硬上限。
    assert len(answers) + len(user_texts(files[0])) <= MAX_REQUESTS
    assert "9" in answers[-1]
