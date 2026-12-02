"""S35 真实端点实测（DeepSeek）：分层规则、运行中刷新与 ``/init`` 草稿。

运行方式：

```bash
uv run --env-file .env pytest tests/cli/test_s35_live.py -m network -q -s
```

**请求预算：4 次，硬上限 5 次。** 计数集中在 :func:`spend`，所有真实请求都必须先
向它报数；超过上限直接断言失败，宁可测试红也不要继续花钱。

三次实测分别回答一个离线断言回答不了的问题：

1. 分层 ``AGENTS.md`` 与 ``instructions`` glob 同时进提示词后，模型是否照做；
2. 同一进程里改了规则文件，下一回合的模型是否看到新口令，落盘补丁是否只带一节；
3. 真实模型生成的 ``/init`` 草稿是否包含仓库里真实的验证命令，拒绝写入时
   ``AGENTS.md`` 是否保持不变。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from _rpc_process import RpcProcess, assistant_messages, text_of

pytestmark = pytest.mark.network

MODEL = "deepseek/deepseek-flash"
API_KEY_ENV = "DEEPSEEK_API_KEY"
MAX_RUNS = 5

OLD_MARKER = "S35-OLD-RULES-OK"
NEW_MARKER = "S35-NEW-RULES-OK"
INSTRUCTION_MARKER = "S35-EXTRA-INSTRUCTIONS-OK"

runs = {"n": 0}


def spend(count: int) -> None:
    runs["n"] += count
    assert runs["n"] <= MAX_RUNS, f"实测请求数超过上限 {MAX_RUNS}，已中止"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def run_cli(*args: str, cwd: Path, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
    spend(1)
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(cwd),
        timeout=300.0,
    )


def system_sections(session_file: Path) -> list[dict[str, str | None]]:
    records = [
        json.loads(line)
        for line in session_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return [
        record["message"]["sections"]
        for record in records
        if record["type"] == "message" and record["message"]["role"] == "system"
    ]


def old_rules(marker: str) -> str:
    return (
        "# 本项目的规定\n\n"
        f"- 每次回答的第一行必须单独写 {marker}，不要加任何前缀。\n"
        "- 之后的回答保持一句话。\n"
    )


def test_live_layered_rules_and_instructions_reach_the_model() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        write(project / "AGENTS.md", old_rules(OLD_MARKER))
        write(
            project / "docs" / "extra.md",
            f"- 回答的第二行必须单独写 {INSTRUCTION_MARKER}，不要加任何前缀。\n",
        )
        config = write(root / "rules.json", json.dumps({"instructions": ["docs/*.md"]}))

        result = run_cli(
            "-p",
            "用两行回答：第一行写第一条口令，第二行写第二条口令。",
            "--model",
            MODEL,
            "--max-tokens",
            "256",
            "--no-session",
            "--cwd",
            str(project),
            "--config",
            str(config),
            cwd=project,
        )

        assert result.returncode == 0, result.stderr
        assert OLD_MARKER in result.stdout, result.stdout
        assert INSTRUCTION_MARKER in result.stdout, result.stdout
        print(f"\n[live] runs={runs['n']} layered={result.stdout.strip()[:200]!r}")


def test_live_rule_change_is_visible_in_the_same_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        rules = write(project / "AGENTS.md", old_rules(OLD_MARKER))
        sessions = root / "sessions"
        monkeypatch.setenv("BRAID_AGENT_DIR", str(root / "agent"))
        spend(2)

        rpc = RpcProcess(
            "--model",
            MODEL,
            "--max-tokens",
            "256",
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            timeout=180.0,
        )
        try:
            rpc.send({"id": "1", "type": "prompt", "message": "写出规则里的口令。"})
            rpc.read_until(lambda record: record.get("type") == "agent_settled", timeout=180.0)
            first_answer = text_of(assistant_messages(rpc.records)[-1])

            rules.write_text(old_rules(NEW_MARKER), encoding="utf-8")

            rpc.send({"id": "2", "type": "prompt", "message": "写出规则里的口令。"})
            rpc.read_until(lambda record: record.get("type") == "agent_settled", timeout=180.0)
            second_answer = text_of(assistant_messages(rpc.records)[-1])
        finally:
            assert rpc.close() == 0

        assert OLD_MARKER in first_answer, first_answer
        assert NEW_MARKER in second_answer, second_answer
        assert OLD_MARKER not in second_answer, second_answer

        files = sorted(sessions.rglob("*.jsonl"))
        assert len(files) == 1, files
        sections = system_sections(files[0])
        assert len(sections) == 2, sections
        assert list(sections[1]) == ["project_context"], sections[1]
        assert NEW_MARKER in sections[1]["project_context"]
        print(
            f"\n[live] runs={runs['n']} first={first_answer.strip()[:120]!r} "
            f"second={second_answer.strip()[:120]!r} patch_keys={list(sections[1])}"
        )


def test_live_init_draft_contains_real_verification_commands() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        write(
            project / "Makefile",
            "verify:\n\tuv run ruff check .\n\tuv run pyright\n\tuv run pytest -q\n",
        )
        write(project / "pyproject.toml", '[project]\nname = "demo"\n')
        (project / "tests").mkdir()

        result = run_cli(
            "--repl",
            "--model",
            MODEL,
            "--no-session",
            "--cwd",
            str(project),
            stdin="/init\nn\n/quit\n",
            cwd=project,
        )

        assert result.returncode == 0, result.stderr
        assert "uv run pytest -q" in result.stdout, result.stdout
        assert "未写入" in result.stdout
        assert not (project / "AGENTS.md").exists()
        print(
            f"\n[live] runs={runs['n']} init_draft_lines="
            f"{result.stdout.count('uv run pytest -q')} total={runs['n']}"
        )
