"""输出预算：``--max-tokens`` 真的走进了请求参数（进程级，faux）。

输出预算不出现在事件流里，所以断言必须绕一圈：faux 脚本的 ``echo_max_tokens`` 步骤
把收到的 ``SimpleStreamOptions.max_tokens`` 写进回答文本。于是"CLI 参数 → 装配 →
Provider 选项"整条链路在进程边界上可见。

四组断言：

1. 不给参数 → Provider 收到 ``None``，请求体取模型目录值（目录优先级由
   ``packages/braid-ai/tests/providers/test_openai_compat.py`` 的两条用例钉住）；
2. ``--max-tokens 128`` → Provider 收到 ``128``，覆盖目录值；
3. JSON 模式同样生效：参数属于会话装配，与输出模式无关；
4. 取值不是正整数、或者干脆没给值 → 退出码 1、stdout 为空、诊断在 stderr。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ECHO = ROOT / "fixtures" / "scripts" / "echo_max_tokens.json"

BASE_ARGS = ["--model", "faux/faux-1", "--script", str(ECHO), "--no-session"]


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=60.0,
    )


# ------------------------------------------------------------------ 预算接线


def test_default_budget_leaves_the_catalog_value_in_charge() -> None:
    """不给 ``--max-tokens`` 时不设上限：``None`` 交给 Provider 填目录值。"""
    result = run_cli("-p", "hello", *BASE_ARGS)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "max_tokens=None\n"


def test_explicit_budget_reaches_the_provider_options() -> None:
    result = run_cli("-p", "hello", *BASE_ARGS, "--max-tokens", "128")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "max_tokens=128\n"


def test_budget_applies_in_json_mode_too() -> None:
    """参数属于会话装配，不是 text 模式的分支：JSON 事件流里同一条回答。"""
    result = run_cli("--mode", "json", "hello", *BASE_ARGS, "--max-tokens", "7")
    assert result.returncode == 0, result.stderr
    assert '"text": "max_tokens=7"' in result.stdout


# -------------------------------------------------------------------- 参数面


def test_budget_must_be_a_positive_integer() -> None:
    for value in ("abc", "0", "-5", "1.5"):
        result = run_cli("-p", "hello", *BASE_ARGS, "--max-tokens", value)
        assert result.returncode == 1, value
        assert result.stdout == "", value
        assert "argument --max-tokens: expected a positive integer" in result.stderr, value


def test_budget_without_a_value_is_a_cli_error() -> None:
    result = run_cli("-p", "hello", *BASE_ARGS, "--max-tokens")
    assert result.returncode == 1
    assert result.stdout == ""
    assert "argument --max-tokens: expected one argument" in result.stderr


def test_help_lists_the_budget_flag() -> None:
    result = run_cli("--help")
    assert result.returncode == 0
    assert "--max-tokens N" in result.stdout
