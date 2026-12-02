"""产品装配自动重试：CLI 进程级端到端（faux 离线）。

计划里的验收是"两次可重试错误 + 一次成功，事件序列含 ``auto_retry_start`` /
``auto_retry_end``，第三次成功时用户收到完整回答、退出码 0"。这里把整条链路
拆开验：默认装配、命令行开关、配置优先级、text/JSON/REPL/RPC 四种入口共用策略。

所有进程都把 ``BRAID_AGENT_DIR`` 指到临时目录，``--cwd`` 指到项目外的临时工作区，
避免真实用户配置与工作区里的 ``AGENTS.md`` 混进断言。重试等待靠项目配置的
``base_delay_ms = 1`` 压到毫秒；只有"证明默认 2 秒"那条用例真的等一次 2 秒。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from _rpc_process import RpcProcess, assistant_messages, text_of

ROOT = Path(__file__).resolve().parents[2]
RETRY = ROOT / "fixtures" / "scripts" / "retry_then_success.json"
TWICE = ROOT / "fixtures" / "scripts" / "retry_twice.json"

FAST_CONFIG: dict[str, object] = {"retry": {"base_delay_ms": 1}}
FINAL_TEXT = "第三次终于好了。"


def project(tmp_path: Path, config: dict[str, object] | None = FAST_CONFIG) -> Path:
    target = tmp_path / "project"
    target.mkdir(parents=True, exist_ok=True)
    if config is not None:
        path = target / ".braid" / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config), encoding="utf-8")
    return target


def global_config(tmp_path: Path, config: dict[str, object]) -> Path:
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "settings.json").write_text(json.dumps(config), encoding="utf-8")
    return agent_dir


def run_cli(
    *args: str,
    tmp_path: Path,
    agent_dir: Path | None = None,
    script: Path = RETRY,
    stdin: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "BRAID_AGENT_DIR": str(agent_dir or tmp_path / "isolated-agent")}
    workspace = tmp_path / "project"
    workspace.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--model",
            "faux/faux-1",
            "--script",
            str(script),
            "--no-session",
            "--no-context-files",
            "--cwd",
            str(workspace),
            *args,
        ],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=env,
        timeout=90.0,
    )


def jsonl(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def events(records: list[dict[str, Any]], event_type: str) -> list[dict[str, Any]]:
    return [record for record in records if record.get("type") == event_type]


def final_text(records: list[dict[str, Any]]) -> str:
    assistants = [
        record["message"]
        for record in events(records, "message_end")
        if record["message"]["role"] == "assistant"
    ]
    return text_of(assistants[-1])


# ---------------------------------------------------------------- 默认装配


def test_default_wiring_retries_twice_and_succeeds(tmp_path: Path) -> None:
    project(tmp_path)
    result = run_cli("--mode", "json", "在吗", tmp_path=tmp_path)

    records = jsonl(result)
    starts = events(records, "auto_retry_start")
    assert result.returncode == 0, result.stderr
    assert [
        (item["attempt"], item["maxAttempts"], item["delayMs"], item["errorMessage"])
        for item in starts
    ] == [
        (1, 3, 1, "503 Service Unavailable"),
        (2, 3, 2, "502 Bad Gateway"),
    ]
    assert events(records, "auto_retry_end") == [
        {"type": "auto_retry_end", "success": True, "attempt": 2}
    ]
    assert [item["willRetry"] for item in events(records, "agent_end")] == [True, True, False]
    assert final_text(records) == FINAL_TEXT
    assert events(records, "agent_settled")[-1]["aborted"] is False


def test_default_base_delay_is_two_seconds(tmp_path: Path) -> None:
    project(tmp_path, config=None)
    result = run_cli("--mode", "json", "在吗", "--max-retries", "1", tmp_path=tmp_path)

    records = jsonl(result)
    starts = events(records, "auto_retry_start")
    assert [(item["delayMs"], item["maxAttempts"]) for item in starts] == [(2000, 1)]
    assert events(records, "auto_retry_end") == [
        {
            "type": "auto_retry_end",
            "success": False,
            "attempt": 1,
            "finalError": "502 Bad Gateway",
        }
    ]
    assert [item["willRetry"] for item in events(records, "agent_end")] == [True, False]


def test_text_mode_prints_the_final_answer_and_exits_zero(tmp_path: Path) -> None:
    project(tmp_path)
    result = run_cli("-p", "在吗", tmp_path=tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{FINAL_TEXT}\n"
    assert "503" not in result.stderr


# ------------------------------------------------------------------ 命令行


def test_no_retry_fails_fast(tmp_path: Path) -> None:
    project(tmp_path)
    result = run_cli("-p", "在吗", "--no-retry", tmp_path=tmp_path)

    assert result.returncode == 1
    assert result.stdout == ""
    assert "503 Service Unavailable" in result.stderr


def test_max_retries_zero_fails_fast(tmp_path: Path) -> None:
    project(tmp_path)
    result = run_cli("--mode", "json", "在吗", "--max-retries", "0", tmp_path=tmp_path)

    assert result.returncode == 0, result.stderr
    records = jsonl(result)
    assert events(records, "auto_retry_start") == []
    assert [item["willRetry"] for item in events(records, "agent_end")] == [False]


def test_exhausted_budget_reports_the_final_error(tmp_path: Path) -> None:
    project(tmp_path)
    result = run_cli("-p", "在吗", "--max-retries", "1", tmp_path=tmp_path)

    assert result.returncode == 1
    assert result.stdout == ""
    assert "502 Bad Gateway" in result.stderr


def test_max_retries_must_be_a_non_negative_integer(tmp_path: Path) -> None:
    project(tmp_path)
    for value in ("abc", "-5", "1.5"):
        result = run_cli("-p", "在吗", "--max-retries", value, tmp_path=tmp_path)
        assert result.returncode == 1, value
        assert result.stdout == "", value
        assert "argument --max-retries: expected a non-negative integer" in result.stderr, value

    missing = run_cli("-p", "在吗", "--max-retries", tmp_path=tmp_path)
    assert missing.returncode == 1
    assert "argument --max-retries: expected one argument" in missing.stderr


def test_help_lists_the_retry_flags(tmp_path: Path) -> None:
    result = run_cli("--help", tmp_path=tmp_path)

    assert result.returncode == 0
    assert "--no-retry" in result.stdout
    assert "--max-retries N" in result.stdout


# -------------------------------------------------------------------- 配置


def test_project_config_controls_budget_and_delay(tmp_path: Path) -> None:
    project(tmp_path, config={"retry": {"max_retries": 1, "base_delay_ms": 5}})
    result = run_cli("--mode", "json", "在吗", tmp_path=tmp_path)

    records = jsonl(result)
    starts = events(records, "auto_retry_start")
    assert [(item["maxAttempts"], item["delayMs"]) for item in starts] == [(1, 5)]
    assert events(records, "auto_retry_end")[0]["success"] is False
    assert [item["willRetry"] for item in events(records, "agent_end")] == [True, False]


def test_cli_max_retries_overrides_the_project_config(tmp_path: Path) -> None:
    project(tmp_path, config={"retry": {"max_retries": 1, "base_delay_ms": 1}})
    result = run_cli("--mode", "json", "在吗", "--max-retries", "2", tmp_path=tmp_path)

    records = jsonl(result)
    assert [item["maxAttempts"] for item in events(records, "auto_retry_start")] == [2, 2]
    assert events(records, "auto_retry_end")[0]["success"] is True
    assert final_text(records) == FINAL_TEXT


def test_global_disabled_config_turns_retry_off(tmp_path: Path) -> None:
    project(tmp_path, config=None)
    agent_dir = global_config(tmp_path, {"retry": {"enabled": False}})
    result = run_cli("--mode", "json", "在吗", tmp_path=tmp_path, agent_dir=agent_dir)

    records = jsonl(result)
    assert events(records, "auto_retry_start") == []
    assert [item["willRetry"] for item in events(records, "agent_end")] == [False]


def test_project_enabled_field_overrides_global_and_keeps_other_fields(tmp_path: Path) -> None:
    agent_dir = global_config(
        tmp_path,
        {"retry": {"enabled": False, "max_retries": 2, "base_delay_ms": 1}},
    )
    project(tmp_path, config={"retry": {"enabled": True}})
    result = run_cli("--mode", "json", "在吗", tmp_path=tmp_path, agent_dir=agent_dir, script=TWICE)

    records = jsonl(result)
    starts = events(records, "auto_retry_start")
    assert [(item["maxAttempts"], item["delayMs"]) for item in starts] == [(2, 1), (2, 2)]
    assert final_text(records) == FINAL_TEXT


# ---------------------------------------------------------- REPL 与 RPC 共用


def test_repl_renders_retry_notices_and_the_final_answer(tmp_path: Path) -> None:
    project(tmp_path)
    result = run_cli("--repl", tmp_path=tmp_path, stdin="在吗\n/quit\n")

    assert result.returncode == 0, result.stderr
    assert "自动重试 1/3" in result.stdout
    assert "自动重试 2/3" in result.stdout
    assert "重试成功（第 2 次）" in result.stdout
    assert FINAL_TEXT in result.stdout


def test_rpc_prompt_and_new_session_share_the_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project(tmp_path)
    monkeypatch.setenv("BRAID_AGENT_DIR", str(tmp_path / "isolated-agent"))
    rpc = RpcProcess(
        "--model",
        "faux/faux-1",
        "--script",
        str(TWICE),
        "--no-session",
        "--no-context-files",
        "--cwd",
        str(tmp_path / "project"),
    )
    try:
        rpc.send({"id": "p1", "type": "prompt", "message": "在吗"})
        rpc.read_until(lambda record: record.get("type") == "agent_settled")
        first = list(rpc.records)
        assert len(events(first, "auto_retry_start")) == 2
        assert events(first, "auto_retry_end")[0]["success"] is True
        assert text_of(assistant_messages(first)[-1]) == FINAL_TEXT

        rpc.send({"id": "ns", "type": "new_session"})
        response = rpc.read_until(lambda record: record.get("id") == "ns")
        assert response["success"] is True
        before = len(rpc.records)

        rpc.send({"id": "p2", "type": "prompt", "message": "再问一次"})
        rpc.read_until(lambda record: record.get("type") == "agent_settled")
        second = rpc.records[before:]
        assert len(events(second, "auto_retry_start")) == 2
        assert events(second, "auto_retry_end")[0]["success"] is True
        assert text_of(assistant_messages(second)[-1]) == "新会话也重试成功了。"
    finally:
        code = rpc.close()

    assert code == 0
    assert rpc.stderr == []
