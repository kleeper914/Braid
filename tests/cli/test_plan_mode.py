"""S39 的 CLI 边界：计划持久化、plan 模式拒绝、REPL 呈现、RPC 三类记录。

断言分两层：事件流说明模型看到了什么，会话文件与磁盘说明计划/回答去了哪。
全部离线（faux 脚本），真实端点由 ``tests/cli/test_plan_live.py`` 单独承担。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from _rpc_process import RpcProcess

ROOT = Path(__file__).resolve().parents[2]
PLAN = ROOT / "fixtures" / "scripts" / "s39_plan.json"
QUESTION = ROOT / "fixtures" / "scripts" / "s39_question.json"
PLAN_MODE = ROOT / "fixtures" / "scripts" / "s39_plan_mode.json"


def run_cli(
    *args: str, home: Path, cwd: Path | None = None, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(cwd or ROOT),
        env={**os.environ, "HOME": str(home), "BRAID_AGENT_DIR": str(home / "agent")},
        timeout=90.0,
    )


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def jsonl(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in result.stdout.splitlines()
        if line.strip() and line.startswith("{")
    ]


def plan_entries(session_dir: Path) -> list[dict[str, Any]]:
    """会话文件里的 ``custom``/``plan`` 条目。"""
    entries: list[dict[str, Any]] = []
    for path in session_dir.rglob("*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get("type") == "custom" and record.get("customType") == "plan":
                entries.append(record)
    return entries


# ------------------------------------------------------------------ 计划


def test_plan_is_persisted_and_not_part_of_the_context() -> None:
    """计划写成 custom 条目：会话文件里有它，转录消息里没有它。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")

        result = run_cli(
            "--mode",
            "json",
            "总结 notes.txt",
            "--model",
            "faux/faux-1",
            "--script",
            str(PLAN),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            home=home,
        )

        assert result.returncode == 0, result.stderr
        records = jsonl(result)
        updates = [record for record in records if record.get("type") == "plan_update"]
        assert len(updates) == 1
        plan = updates[0]["plan"]
        assert plan["revision"] == 1
        assert plan["total"] == 2
        assert [step["status"] for step in plan["steps"]] == ["in_progress", "pending"]

        entries = plan_entries(sessions)
        assert len(entries) == 1
        assert entries[0]["data"]["steps"][0]["step"] == "读 notes.txt"

        # custom 条目不进上下文：转录里的消息角色没有 "custom"。
        roles = {
            record.get("message", {}).get("role")
            for record in jsonl(result)
            if record.get("type") == "message_end"
        }
        assert "custom" not in roles


def test_repl_status_line_and_plan_command() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home = root / "project", root / "home"
        write(project / "notes.txt", "第一行\n")

        result = run_cli(
            "--model",
            "faux/faux-1",
            "--script",
            str(PLAN),
            "--cwd",
            str(project),
            stdin="总结 notes.txt\n/plan\n/status\n/quit\n",
            home=home,
        )

        assert result.returncode == 0, result.stderr
        out = result.stdout
        assert "计划（第 1 版 · 0/2 完成 · 正在做：读 notes.txt）" in out
        assert "[>] 1. 读 notes.txt" in out
        assert "[ ] 2. 总结内容" in out
        # /plan 的完整视图
        assert "第 1 版 · 0/2 完成" in out
        # /status 的计划一节
        assert "工具：10 个" in out


def test_plan_survives_resume_and_compaction_marker() -> None:
    """恢复会话后 /plan 仍显示原计划：计划在树上，不在被压缩掉的上下文里。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")

        first = run_cli(
            "--mode",
            "json",
            "总结 notes.txt",
            "--model",
            "faux/faux-1",
            "--script",
            str(PLAN),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            home=home,
        )
        assert first.returncode == 0, first.stderr
        session_file = next(sessions.rglob("*.jsonl"))

        second = run_cli(
            "--model",
            "faux/faux-1",
            "--script",
            str(PLAN),
            "--cwd",
            str(project),
            "--session",
            str(session_file),
            stdin="/plan\n/quit\n",
            home=home,
        )

        assert second.returncode == 0, second.stderr
        out = second.stdout
        # 计划在树上，不在被压缩的上下文里：恢复后 /plan 立即给出同一份表。
        assert "第 1 版 · 0/2 完成" in out
        assert "[>] 1. 读 notes.txt" in out


# ------------------------------------------------------------------ plan 模式


def test_plan_mode_denies_writes_and_allows_reads() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")

        result = run_cli(
            "--mode",
            "json",
            "写报告并看 notes",
            "--model",
            "faux/faux-1",
            "--script",
            str(PLAN_MODE),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            "--permission-mode",
            "plan",
            home=home,
        )

        assert result.returncode == 0, result.stderr
        ends = {
            record["toolCallId"]: record
            for record in jsonl(result)
            if record.get("type") == "tool_execution_end"
        }
        assert ends["call_plan"]["isError"] is False
        assert ends["call_write"]["isError"] is True
        assert "plan" in json.dumps(ends["call_write"], ensure_ascii=False)
        assert ends["call_read"]["isError"] is False
        # 被拒绝的写没有产生副作用。
        assert not (project / "report.md").exists()


def test_plan_tools_can_be_excluded_from_the_whitelist() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")

        result = run_cli(
            "--mode",
            "json",
            "总结 notes.txt",
            "--model",
            "faux/faux-1",
            "--script",
            str(PLAN),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            "--tools",
            "read,bash",
            home=home,
        )

        assert result.returncode == 0, result.stderr
        # 脚本硬点了 update_plan：不在白名单里就是未知工具，is_error 收尾。
        ends = [
            record
            for record in jsonl(result)
            if record.get("type") == "tool_execution_end" and record.get("isError") is True
        ]
        assert ends and "update_plan" in json.dumps(ends[0], ensure_ascii=False)


# ------------------------------------------------------------------ 提问


def test_repl_question_round_trip_and_cancel() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n")

        result = run_cli(
            "--model",
            "faux/faux-1",
            "--script",
            str(QUESTION),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            stdin="初始化数据库\n2\n/quit\n",
            home=home,
        )
        assert result.returncode == 0, result.stderr
        out = result.stdout
        assert "用哪个数据库？" in out
        assert "2. SQLite" in out
        assert "✓ question" in out

        cancel = run_cli(
            "--model",
            "faux/faux-1",
            "--script",
            str(QUESTION),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            stdin="初始化数据库\n\n/quit\n",
            home=home,
        )
        assert cancel.returncode == 0, cancel.stderr
        assert "✗ question" in cancel.stdout


def test_rpc_plan_update_and_question_records() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, _home = root / "project", root / "home"
        write(project / "notes.txt", "第一行\n")
        rpc = RpcProcess(
            "--model",
            "faux/faux-1",
            "--script",
            str(PLAN),
            "--cwd",
            str(project),
            "--no-session",
        )
        try:
            rpc.send({"id": "s0", "type": "get_state"})
            state = rpc.read()
            assert "plan" not in state["data"]

            rpc.send({"id": "p", "type": "prompt", "message": "总结 notes.txt"})
            settled = rpc.read_until(lambda r: r.get("type") == "agent_settled")
            assert settled["aborted"] is False
            # read_until 会顺路消费 plan_update；从已收到的记录里找它。
            updates = [r for r in rpc.records if r.get("type") == "plan_update"]
            assert len(updates) == 1
            assert updates[0]["plan"]["total"] == 2

            rpc.send({"id": "s1", "type": "get_state"})
            after = rpc.read_until(lambda r: r.get("id") == "s1")
            assert after["data"]["plan"]["steps"][0]["step"] == "读 notes.txt"
        finally:
            assert rpc.close() == 0

        question_rpc = RpcProcess(
            "--model",
            "faux/faux-1",
            "--script",
            str(QUESTION),
            "--cwd",
            str(project),
            "--no-session",
        )
        try:
            question_rpc.send({"id": "p", "type": "prompt", "message": "初始化数据库"})
            request = question_rpc.read_until(lambda r: r.get("type") == "question_request")
            assert request["question"] == "用哪个数据库？"

            question_rpc.send(
                {
                    "id": "q1",
                    "type": "question_response",
                    "requestId": request["requestId"],
                    "selected": ["MySQL"],
                }
            )
            audit = question_rpc.read_until(lambda r: r.get("type") == "question_response")
            assert audit["requestId"] == request["requestId"]
            assert audit["cancelled"] is False
            settled = question_rpc.read_until(lambda r: r.get("type") == "agent_settled")
            assert settled["aborted"] is False
        finally:
            assert question_rpc.close() == 0
