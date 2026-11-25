"""真实端点实测（DeepSeek）：`/plan` 进入规划模式、`submit_plan` 提交、批准后开始实施。

运行方式：

```bash
uv run --env-file .env pytest tests/cli/test_plan_command_live.py -m network -q -s
```

**请求预算：硬上限 18 次。** 两个用例共用 :func:`spend` 计数，超过立即断言失败。
实测两次合计 14 次（4 + 10），上限留出余量给模型探索步数波动。
两条路径各自把单次 run 的上界管住（`--max-turns 6 --no-retry --max-tokens 3000`）：
模型如果把探索拆得太散，会在回合上限处收到护栏提示，不影响断言。输出预算按"一份完整
Markdown 计划"给：1200 tokens 里含思考，实测会在写完计划之前被截断，工具调用因此
不成立。

离线用例钉住的是"约束成立"：模式切换、只读拦截、审批交互、计划落盘都有确定性断言。
这里回答离线回答不了的两个问题：

1. 真实模型拿到规划指引后，会不会**自己**调用 `submit_plan` 交出一份完整计划，
   并且在等待批准时真的不动文件；
2. 用户批准之后，下一轮是否会照着已批准的计划动手写文件。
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
MAX_RUNS = 18

runs = {"n": 0}


def spend(count: int) -> None:
    runs["n"] += count
    assert runs["n"] <= MAX_RUNS, f"实测请求数超过上限 {MAX_RUNS}，已中止"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def run_repl(root: Path, stdin: str, *, until_turns: int) -> subprocess.CompletedProcess[str]:
    """跑一次 REPL。``until_turns`` 是本次预算里预留的请求数。"""
    assert runs["n"] + until_turns <= MAX_RUNS, (
        f"剩余预算不够：已用 {runs['n']}，本次最多 {until_turns}，上限 {MAX_RUNS}"
    )
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--repl",
            "--model",
            MODEL,
            "--max-turns",
            "6",
            "--max-tokens",
            "3000",
            "--no-retry",
            "--cwd",
            str(root / "project"),
            "--session-dir",
            str(root / "sessions"),
        ],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env={
            **os.environ,
            "HOME": str(root / "home"),
            "BRAID_AGENT_DIR": str(root / "home" / "agent"),
        },
        timeout=300.0,
    )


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


def plan_mode_entries(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        record
        for record in records
        if record.get("type") == "custom" and record.get("customType") == "plan_mode"
    ]


def addenda(records: list[dict[str, Any]]) -> list[str]:
    """所有系统消息补丁里的 ``addendum`` 节文本。"""
    texts: list[str] = []
    for record in records:
        message = record.get("message", {})
        if message.get("role") != "system":
            continue
        text = (message.get("sections") or {}).get("addendum")
        if text:
            texts.append(text)
    return texts


def settle(case: Path, reserved: int) -> int:
    """按实际请求数记账，返回实际请求数。"""
    del reserved
    actual = assistant_count(session_records(case / "sessions"))
    spend(actual)
    return actual


def test_live_plan_mode_submits_a_plan_and_writes_nothing() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        write(project / "notes.txt", "贪吃蛇需要：移动、吃食物、计分、撞墙结束。\n")

        result = run_repl(
            root,
            stdin=(
                "/plan 只读当前目录下的 notes.txt（不要读其他文件、不要读上级目录），"
                "然后调用 submit_plan 提交一份贪吃蛇实现计划（含目标、至少三步、"
                "测试与验收、风险）。提交后停下等批准，不要写任何文件\n"
                "3\n/quit\n"
            ),
            until_turns=7,
        )
        assert result.returncode == 0, result.stderr

        records = session_records(root / "sessions")
        actual = settle(root, 7)

        # 模型自己走到 submit_plan：计划进了会话树，正文是完整 Markdown。
        entries = plan_mode_entries(records)
        assert entries, f"应当有 plan_mode 条目；输出：{result.stdout}"
        submitted = [entry for entry in entries if entry["data"]["revision"] >= 1]
        assert submitted, entries
        plan_text = submitted[-1]["data"]["plan"]
        assert len(plan_text) > 80, plan_text
        assert "步骤" in plan_text or "1." in plan_text

        # 规划指引真的注入了模型看到的系统提示词。
        joined = "\n".join(addenda(records))
        assert "规划模式" in joined
        assert "submit_plan" in joined

        # 只读：磁盘上除了预置的 notes.txt 不该多出任何文件。
        names = {path.name for path in project.iterdir() if path.is_file()}
        assert names == {"notes.txt"}, names

        # 审批选了"退出"：模式退出、计划不执行。
        last = entries[-1]["data"]
        assert last["active"] is False
        assert last["approved"] is False
        assert "已退出规划模式" in result.stdout

        print(
            f"\n[live] requests={actual} revisions={[e['data']['revision'] for e in entries]}\n"
            f"[live] plan_head={plan_text.splitlines()[0]!r}\n"
            f"[live] output_tail={result.stdout.strip()[-300:]!r}"
        )


def test_live_approved_plan_starts_implementation() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project = root / "project"
        write(project / "notes.txt", "报告需要写一句话。\n")

        result = run_repl(
            root,
            stdin=(
                "/plan 只读当前目录下的 notes.txt（不要读其他文件），然后调用 submit_plan "
                "提交一份写报告的计划（步骤：读 notes.txt、把内容写进 report.md）。"
                "提交后停下等批准，不要提前写文件\n"
                "1\n/quit\n"
            ),
            until_turns=7,
        )
        assert result.returncode == 0, result.stderr

        records = session_records(root / "sessions")
        actual = settle(root, 7)

        entries = plan_mode_entries(records)
        assert entries, f"应当有 plan_mode 条目；输出：{result.stdout}"
        last = entries[-1]["data"]
        assert last["approved"] is True, last
        assert last["active"] is False

        # 批准之后的系统提示词带完整计划。
        joined = "\n".join(addenda(records))
        assert "<approved_plan" in joined
        assert "report.md" in joined

        # 批准之后才开始写：文件存在且内容来自 notes.txt。
        report = project / "report.md"
        assert report.exists(), f"批准后应当产出 report.md；输出：{result.stdout}"
        assert "报告需要写一句话" in report.read_text(encoding="utf-8")
        assert "已批准第 1 版计划" in result.stdout

        print(
            f"\n[live] requests={actual} approved={last['approved']}\n"
            f"[live] report={report.read_text(encoding='utf-8').strip()!r}\n"
            f"[live] output_tail={result.stdout.strip()[-300:]!r}"
        )
