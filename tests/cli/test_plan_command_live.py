"""真实端点实测（DeepSeek）：REPL 的 `/plan <目标>` 进入规划模式、只读产出计划。

运行方式：

```bash
uv run --env-file .env pytest tests/cli/test_plan_command_live.py -m network -q -s
```

**请求预算：硬上限 5 次。** REPL 的输入-pin 是 `/plan …` + `/quit`，只有 `/plan` 那一次
回合发模型请求。脚本用 `--max-turns 4 --no-retry --max-tokens 250` 把单次 run 的上界
管住；目标文字明确要求"先调用 update_plan、再只读探索、最后等待确认"，让模型把预算
优先用在出计划上。跑完从会话 JSONL 里数 `assistant` 消息（一条 = 一次模型请求），
确认实际请求数不超过 5。计数集中在 :func:`spend`，超上限立即断言失败。

这个用例回答离线用例回答不了的问题：真实模型拿到 `/plan 给出规划` 后，会不会按注入的
指引**只读探索 + 调用 update_plan 出计划 + 停下来的**，以及 plan 模式有没有真的在
工具层拒绝写源码（磁盘上不该多出任何文件）。模式切换、恢复、提示词注入这些确定性
行为由离线用例（``test_plan_question.py``）逐条钉住。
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
MAX_RUNS = 5

runs = {"n": 0}


def spend(count: int) -> None:
    runs["n"] += count
    assert runs["n"] <= MAX_RUNS, f"实测请求数超过上限 {MAX_RUNS}，已中止"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def session_records(session_dir: Path) -> list[dict[str, Any]]:
    files = list(session_dir.rglob("*.jsonl"))
    assert files, "应当写出会话文件"
    return [
        json.loads(line)
        for line in max(files, key=lambda p: p.stat().st_size)
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]


def assistant_count(records: list[dict[str, Any]]) -> int:
    return sum(
        1
        for record in records
        if record.get("type") == "message" and record.get("message", {}).get("role") == "assistant"
    )


def plan_entries(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        record
        for record in records
        if record.get("type") == "custom" and record.get("customType") == "plan"
    ]


def addendum_text(records: list[dict[str, Any]]) -> str:
    for record in records:
        message = record.get("message", {})
        if message.get("role") != "system":
            continue
        text = message.get("sections", {}).get("addendum") or ""
        if "规划模式" in text:
            return text
    return ""


def test_live_plan_command_with_goal() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, sessions, home = root / "project", root / "sessions", root / "home"
        write(project / "notes.txt", "贪吃蛇需要：移动、吃食物、计分、撞墙结束。\n")

        # 预留最坏情况 4 次（max-turns 4），跑完按实际请求数校正。
        spend(4)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "braid_coding_agent.cli",
                "--repl",
                "--model",
                MODEL,
                "--max-turns",
                "4",
                "--max-tokens",
                "250",
                "--no-retry",
                "--cwd",
                str(project),
                "--session-dir",
                str(sessions),
            ],
            input=(
                "/plan 先调用 update_plan 给出一份贪吃蛇项目规划"
                "（至少三步：设计数据结构、实现移动与吃食物、运行验证），"
                "再读 notes.txt 补充细节，然后停下等确认，不要写任何文件\n/quit\n"
            ),
            capture_output=True,
            text=True,
            cwd=str(ROOT),
            env={
                **os.environ,
                "HOME": str(home),
                "BRAID_AGENT_DIR": str(home / "agent"),
            },
            timeout=300.0,
        )
        assert result.returncode == 0, result.stderr

        records = session_records(sessions)
        actual = assistant_count(records)
        spend(max(actual - 4, 0))

        # 验收 1：/plan 带目标不再报"不接受参数"，模型给出了计划。
        assert "不接受参数" not in result.stdout
        entries = plan_entries(records)
        assert entries, f"模型应当调用 update_plan 产出计划；输出：{result.stdout}"
        steps = entries[-1]["data"]["steps"]
        assert len(steps) >= 2, steps

        # 验收 2：规划指引真的注入到了模型看到的系统提示词里。
        assert "规划模式" in addendum_text(records)
        assert "update_plan" in addendum_text(records)

        # 验收 3：plan 模式只读——磁盘上除了预置的 notes.txt 不该多出文件。
        files_after = {path.name for path in project.iterdir() if path.is_file()}
        assert files_after == {"notes.txt"}, files_after
        assert (project / "notes.txt").read_text(encoding="utf-8").startswith("贪吃蛇需要：")

        # 验收 4：计划渲染到了界面，且随后 /quit 正常退出。
        assert "计划（第" in result.stdout or "[>]" in result.stdout
        assert "再见" in result.stdout

        print(
            f"\n[live] runs={runs['n']} requests={actual} steps={len(steps)}\n"
            f"[live] plan={[s['step'] for s in steps]}\n"
            f"[live] output_tail={result.stdout.strip()[-400:]!r}"
        )
