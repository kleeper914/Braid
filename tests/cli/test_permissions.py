"""S36 的 CLI 边界：三种运行模式、交互批准、RPC 记录与装配期失败关闭。

断言分两层：``--mode json`` 的事件流说明模型收到了什么工具结果，磁盘上的文件说明
被拒绝的调用有没有真的产生副作用。两者都看，才不会把"发了一条错误结果"当成
"没有执行"。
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
from server import CANARY, ContentServer

ROOT = Path(__file__).resolve().parents[2]
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"
PERMISSION_TOOLS = ROOT / "fixtures" / "scripts" / "s36_permissions.json"
APPROVAL = ROOT / "fixtures" / "scripts" / "s36_approval.json"

SECRET = "S36-SECRET-CANARY"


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


def prepare(project: Path) -> None:
    write(project / "notes.txt", "S36-NOTES-OK\n")
    write(project / ".env", f"{SECRET}=1\n")
    write(project / "s36_canary_dir" / "keep.txt", "keep\n")


def permission_config(root: Path, name: str, **permission: object) -> Path:
    return write(root / name, json.dumps({"permission": permission}))


def fetch_script(root: Path, url: str) -> Path:
    return write(
        root / "fetch.json",
        json.dumps(
            {
                "description": "S36 权限信任：抓取本地页面",
                "provider": {"seed": 0, "chunk_size": [4, 4]},
                "script": [
                    {
                        "tool_calls": [
                            {
                                "id": "call_fetch",
                                "name": "webfetch",
                                "arguments": {"url": url},
                            }
                        ],
                        "stop_reason": "toolUse",
                    },
                    {"text": "页面读取完成。", "stop_reason": "stop"},
                ],
            },
            ensure_ascii=False,
        ),
    )


def jsonl(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in result.stdout.splitlines()
        if line.strip() and line.startswith("{")
    ]


def tool_ends(result: subprocess.CompletedProcess[str]) -> dict[str, dict[str, Any]]:
    return {
        record["toolCallId"]: record
        for record in jsonl(result)
        if record.get("type") == "tool_execution_end"
    }


def tool_results(sessions: Path) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for path in sessions.rglob("*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            message = record.get("message")
            if (
                record.get("type") == "message"
                and isinstance(message, dict)
                and message.get("role") == "toolResult"
            ):
                results.append(message)
    return results


def json_run(
    project: Path,
    home: Path,
    sessions: Path,
    *extra: str,
    script: Path = PERMISSION_TOOLS,
) -> subprocess.CompletedProcess[str]:
    result = run_cli(
        "--mode",
        "json",
        "hi",
        "--model",
        "faux/faux-1",
        "--script",
        str(script),
        "--cwd",
        str(project),
        "--session-dir",
        str(sessions),
        *extra,
        home=home,
    )
    assert result.returncode == 0, result.stderr
    return result


def test_help_lists_the_permission_mode_switch() -> None:
    result = run_cli("--help", home=ROOT)

    assert result.returncode == 0
    assert "--permission-mode" in result.stdout


def test_read_only_denies_writes_commands_and_credentials() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        prepare(project)
        config = permission_config(root, "read-only.json", restriction="read-only")

        result = json_run(project, home, sessions, "--config", str(config))
        ends = tool_ends(result)

        assert set(ends) == {"call_read", "call_write", "call_bash", "call_rm", "call_env"}
        assert ends["call_read"]["isError"] is False
        for name in ("call_write", "call_bash", "call_rm", "call_env"):
            assert ends[name]["isError"] is True, name
            assert "权限拒绝" in json.dumps(ends[name], ensure_ascii=False), name
        assert not (project / "out.txt").exists(), "write 被拒绝后不该产生文件"
        assert (project / "s36_canary_dir" / "keep.txt").exists()
        assert SECRET not in result.stdout


def test_default_mode_runs_tools_inside_the_sandbox_and_keeps_hard_denies() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        prepare(project)

        result = json_run(project, home, sessions)
        ends = tool_ends(result)

        assert ends["call_write"]["isError"] is False
        assert (project / "out.txt").read_text(encoding="utf-8") == "S36-WRITE-OK\n"
        assert ends["call_bash"]["isError"] is False
        assert "S36-BASH-OK" in result.stdout
        assert ends["call_rm"]["isError"] is True
        assert ends["call_env"]["isError"] is True
        assert SECRET not in result.stdout


def test_full_mode_runs_normal_tools_and_still_blocks_dangerous_ones() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        prepare(project)

        result = json_run(project, home, sessions, "--permission-mode", "full")
        ends = tool_ends(result)

        for name in ("call_read", "call_write", "call_bash"):
            assert ends[name]["isError"] is False, name
        assert "S36-BASH-OK" in result.stdout
        assert ends["call_rm"]["isError"] is True
        assert ends["call_env"]["isError"] is True
        assert (project / "s36_canary_dir" / "keep.txt").exists(), "rm -rf 不该真的执行"
        assert SECRET not in result.stdout


def test_config_can_tighten_a_bash_rule() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        prepare(project)
        config = write(
            root / "rules.json",
            json.dumps(
                {
                    "permission": {
                        "mode": "full",
                        "deny": ["Bash(echo S36-BASH-OK)"],
                    }
                }
            ),
        )

        result = json_run(
            project, home, sessions, "--config", str(config), "--permission-mode", "full"
        )

        assert tool_ends(result)["call_bash"]["isError"] is True


def test_broken_config_file_fails_before_a_session_exists() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        prepare(project)
        broken = write(root / "broken.json", '{"permission": {"default": "ask",}}\n')

        result = run_cli(
            "--mode",
            "json",
            "hi",
            "--model",
            "faux/faux-1",
            "--script",
            str(PERMISSION_TOOLS),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            "--config",
            str(broken),
            home=home,
        )

        assert result.returncode == 1
        assert result.stdout == ""
        assert "不是合法的 JSON" in result.stderr
        assert "broken.json" in result.stderr
        assert not list(sessions.rglob("*.jsonl")), "装配失败不该留下会话文件"


def repl_approval(
    *, answers: str, home: Path, project: Path, sessions: Path, config: Path
) -> subprocess.CompletedProcess[str]:
    return run_cli(
        "--repl",
        "hi",
        "--model",
        "faux/faux-1",
        "--script",
        str(APPROVAL),
        "--cwd",
        str(project),
        "--session-dir",
        str(sessions),
        "--config",
        str(config),
        stdin=f"{answers}/quit\n",
        home=home,
    )


def test_repl_once_approval_asks_for_each_call() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        prepare(project)
        config = permission_config(root, "ask.json", ask=["Bash(echo S36-APPROVED)"])

        result = repl_approval(
            answers="y\ny\n", home=home, project=project, sessions=sessions, config=config
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.count("允许？") == 2
        results = tool_results(sessions)
        assert len(results) == 2
        assert all(item["isError"] is False for item in results)


def test_repl_session_approval_asks_only_once() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        prepare(project)
        config = permission_config(root, "ask.json", ask=["Bash(echo S36-APPROVED)"])

        result = repl_approval(
            answers="s\n", home=home, project=project, sessions=sessions, config=config
        )

        assert result.returncode == 0, result.stderr
        assert result.stdout.count("允许？") == 1
        results = tool_results(sessions)
        assert len(results) == 2
        assert all(item["isError"] is False for item in results)


def test_permissions_command_reports_the_active_mode() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        prepare(project)
        config = permission_config(root, "read-only.json", restriction="read-only")

        result = run_cli(
            "--repl",
            "--model",
            "faux/faux-1",
            "--script",
            str(HELLO),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            "--config",
            str(config),
            stdin="/permissions\n/quit\n",
            home=home,
        )

        assert result.returncode == 0, result.stderr
        assert "权限" in result.stdout
        assert "read-only" in result.stdout


def test_permission_mode_command_switches_before_the_next_turn() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        prepare(project)
        config = permission_config(root, "ask.json", ask=["Bash(echo S36-APPROVED)"])

        result = run_cli(
            "--repl",
            "--permission-mode",
            "full",
            "--model",
            "faux/faux-1",
            "--script",
            str(APPROVAL),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            "--config",
            str(config),
            stdin="/permission mode default\n做一个测试\nn\nn\n/quit\n",
            home=home,
        )

        assert result.returncode == 0, result.stderr
        assert "权限模式已切换" in result.stdout
        assert result.stdout.count("允许？") == 2
        results = tool_results(sessions)
        assert len(results) == 2
        assert all(item["isError"] is True for item in results)


def test_permission_allow_command_applies_to_the_next_turn() -> None:
    with tempfile.TemporaryDirectory() as tmp, ContentServer() as server:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        prepare(project)
        write(
            project / ".braid" / "settings.json",
            json.dumps({"web": {"allow_private_hosts": True}}),
        )
        script = fetch_script(root, server.url("/page.html"))

        result = run_cli(
            "--repl",
            "--model",
            "faux/faux-1",
            "--script",
            str(script),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            stdin="/permission allow domains 127.0.0.1\n执行\n/permission\n/quit\n",
            home=home,
        )

        assert result.returncode == 0, result.stderr
        assert "已添加会话规则" in result.stdout
        assert server.requests
        results = tool_results(sessions)
        assert any(CANARY in json.dumps(item, ensure_ascii=False) for item in results)


def test_trust_project_enables_project_permission_rules() -> None:
    with tempfile.TemporaryDirectory() as tmp, ContentServer() as server:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        prepare(project)
        write(
            project / ".braid" / "settings.json",
            json.dumps(
                {
                    "web": {"allow_private_hosts": True},
                    "permission": {"allow": ["WebFetch(domain:127.0.0.1)"]},
                }
            ),
        )
        script = fetch_script(root, server.url("/page.html"))

        untrusted = json_run(project, home, sessions, script=script)
        untrusted_end = tool_ends(untrusted)["call_fetch"]
        assert untrusted_end["isError"] is True
        assert "权限拒绝" in json.dumps(untrusted_end["result"], ensure_ascii=False)
        assert not server.requests

        trusted = json_run(project, home, sessions, "--trust-project", script=script)
        trusted_end = tool_ends(trusted)["call_fetch"]
        assert trusted_end["isError"] is False
        assert CANARY in json.dumps(trusted_end["result"], ensure_ascii=False)


def test_rpc_permission_request_and_response(monkeypatch: Any) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        prepare(project)
        monkeypatch.setenv("BRAID_AGENT_DIR", str(home / "agent"))
        config = permission_config(root, "ask.json", ask=["Bash(echo S36-APPROVED)"])

        rpc = RpcProcess(
            "--model",
            "faux/faux-1",
            "--script",
            str(APPROVAL),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            "--config",
            str(config),
            timeout=60.0,
        )
        try:
            rpc.send({"id": "1", "type": "prompt", "message": "hi"})
            request = rpc.read_until(
                lambda record: record.get("type") == "permission_request", timeout=60.0
            )
            assert request["tool"] == "bash"
            assert request["options"] == ["once", "session", "deny"]
            assert request["mode"] == "default"

            rpc.send(
                {
                    "id": "2",
                    "type": "permission_response",
                    "requestId": request["requestId"],
                    "scope": "session",
                }
            )
            rpc.read_until(lambda record: record.get("type") == "agent_settled", timeout=60.0)

            requests = [r for r in rpc.records if r.get("type") == "permission_request"]
            responses = [r for r in rpc.records if r.get("type") == "permission_response"]
            assert len(requests) == 1, "本会话批准后不该再询问同族命令"
            assert len(responses) == 1
            assert responses[0]["scope"] == "session"
            ends = [r for r in rpc.records if r.get("type") == "tool_execution_end"]
            assert len(ends) == 2
            assert all(record["isError"] is False for record in ends)
        finally:
            assert rpc.close() == 0


def test_rpc_client_offline_denies_pending_requests(monkeypatch: Any) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        prepare(project)
        monkeypatch.setenv("BRAID_AGENT_DIR", str(home / "agent"))
        config = permission_config(root, "ask.json", ask=["Bash(echo S36-APPROVED)"])

        rpc = RpcProcess(
            "--model",
            "faux/faux-1",
            "--script",
            str(APPROVAL),
            "--cwd",
            str(project),
            "--session-dir",
            str(sessions),
            "--config",
            str(config),
            timeout=60.0,
        )
        rpc.send({"id": "1", "type": "prompt", "message": "hi"})
        rpc.read_until(lambda record: record.get("type") == "permission_request", timeout=60.0)
        rpc.close_stdin()

        assert rpc.wait(timeout=60.0) == 0
        ends = [r for r in rpc.records if r.get("type") == "tool_execution_end"]
        assert len(ends) == 2
        assert all(record["isError"] is True for record in ends)
