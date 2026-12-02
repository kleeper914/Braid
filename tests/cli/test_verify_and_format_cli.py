"""CLI 端到端：``verify`` 与 ``format`` 在真实进程里跑通，配置来自文件。

库层用例已经证明工具本身的行为；这里证明的是**产品装配**：``verify`` /
``format.commands`` 里写了命令之后，工具真的出现在会话里、按配置执行、
结果进入事件流，文件也被真的改写。用 faux provider，因此离线、可重复。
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

ROOT = Path(__file__).resolve().parents[2]
VERIFY_SCRIPT = ROOT / "fixtures" / "scripts" / "s43_verify.json"
FORMAT_SCRIPT = ROOT / "fixtures" / "scripts" / "s43_format.json"

TRIM_SCRIPT = (
    "import pathlib, sys; p = pathlib.Path(sys.argv[1]); "
    "p.write_text(p.read_text().rstrip() + chr(10))"
)


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def run_cli(cwd: Path, config: Path, script: Path, prompt: str) -> subprocess.CompletedProcess[str]:
    home = cwd / "home"
    home.mkdir(exist_ok=True)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--mode",
            "json",
            prompt,
            "--model",
            "faux/faux-1",
            "--script",
            str(script),
            "--config",
            str(config),
            "--cwd",
            str(cwd),
            "--no-context-files",
            "--no-session",
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={
            **os.environ,
            "HOME": str(home),
            "BRAID_AGENT_DIR": str(home / ".braid"),
        },
        timeout=120.0,
    )


def records(result: subprocess.CompletedProcess[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def write_config(path: Path, document: dict[str, object]) -> Path:
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def test_verify_runs_the_configured_commands_in_a_real_process(workdir: Path) -> None:
    (workdir / "notes.txt").write_text("hi\n", encoding="utf-8")
    config = write_config(
        workdir / "settings.json",
        {
            "verify": {
                "commands": [
                    {"name": "lint", "command": "test -f notes.txt"},
                    {"name": "tests", "command": "exit 7"},
                ]
            }
        },
    )
    result = run_cli(workdir, config, VERIFY_SCRIPT, "跑一遍验证")
    assert result.returncode == 0, result.stderr
    events = records(result)
    start = next(item for item in events if item["type"] == "tool_execution_start")
    end = next(item for item in events if item["type"] == "tool_execution_end")
    assert start["toolName"] == "verify"
    assert end["isError"] is True
    text = json.dumps(events, ensure_ascii=False)
    assert "verify: 1/2 passed" in text
    assert "[1/2] lint" in text
    assert "tests — exit 7 → failed (exit 7)" in text
    assert "failure streak: 1/3" in text


def test_format_rewrites_the_file_through_the_cli(workdir: Path) -> None:
    target = workdir / "notes.txt"
    target.write_text("hello   \n\n", encoding="utf-8")
    config = write_config(
        workdir / "settings.json",
        {"format": {"commands": {".txt": [sys.executable, "-c", TRIM_SCRIPT, "{path}"]}}},
    )
    result = run_cli(workdir, config, FORMAT_SCRIPT, "格式化 notes.txt")
    assert result.returncode == 0, result.stderr
    events = records(result)
    end = next(item for item in events if item["type"] == "tool_execution_end")
    assert end["isError"] is False
    assert "changed" in json.dumps(events, ensure_ascii=False)
    assert target.read_text(encoding="utf-8") == "hello\n"


def test_tools_are_absent_when_nothing_is_configured(workdir: Path) -> None:
    """没有 ``verify`` / ``format.commands`` 时不装这两个工具。

    脚本仍然硬调 ``verify``，于是结果必须是"工具不存在"，而不是一份验证报告：
    模型看不到一个没有命令可跑的空工具。
    """
    config = write_config(workdir / "settings.json", {"default_thinking": "off"})
    result = run_cli(workdir, config, VERIFY_SCRIPT, "跑一遍验证")
    assert result.returncode == 0, result.stderr
    events = records(result)
    end = next(item for item in events if item["type"] == "tool_execution_end")
    assert end["isError"] is True
    assert "Tool verify not found" in json.dumps(events, ensure_ascii=False)
    assert "verify: " not in json.dumps(events, ensure_ascii=False)
