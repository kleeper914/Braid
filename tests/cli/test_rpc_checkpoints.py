"""S38：RPC 的 ``undo`` / ``redo`` / ``get_diff``。

与 REPL 用例测的是同一套能力，但通道不同：这里的结果是协议数据，客户端要靠
``applied`` / ``files`` / ``undoDepth`` 自己画界面。所以断言落在**字段**上，
顺带用真实文件系统确认"协议说恢复了"与"磁盘真的恢复了"是同一件事。
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from _rpc_process import ROOT, RpcProcess

WRITE_SCRIPT = ROOT / "fixtures" / "scripts" / "s38_write.json"


def repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for command in (
        ("git", "init", "-q", "-b", "main", "."),
        ("git", "config", "user.email", "t@example.com"),
        ("git", "config", "user.name", "t"),
    ):
        subprocess.run(command, cwd=str(path), check=True, capture_output=True)
    (path / "app.py").write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(("git", "add", "-A"), cwd=str(path), check=True, capture_output=True)
    subprocess.run(("git", "commit", "-qm", "init"), cwd=str(path), check=True, capture_output=True)
    return path


def start(work: Path, sessions: Path) -> RpcProcess:
    return RpcProcess(
        "--model",
        "faux/faux-1",
        "--script",
        str(WRITE_SCRIPT),
        "--cwd",
        str(work),
        "--session-dir",
        str(sessions),
        "--no-context-files",
    )


def test_undo_redo_and_diff_over_rpc() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        work = repo(root / "repo")
        rpc = start(work, root / "sessions")
        try:
            rpc.send({"id": "p", "type": "prompt", "message": "写个文件"})
            rpc.read_until(lambda record: record.get("type") == "agent_settled")
            assert (work / "notes.txt").exists()

            rpc.send({"id": "s", "type": "get_state"})
            state = rpc.read_until(lambda record: record.get("id") == "s")
            assert state["data"]["checkpoint"]["turns"] == 1
            assert state["data"]["checkpoint"]["undoable"] == 1

            rpc.send({"id": "d", "type": "get_diff"})
            diff = rpc.read_until(lambda record: record.get("id") == "d")
            assert diff["success"] is True
            files = diff["data"]["files"]
            assert [item["path"] for item in files] == ["notes.txt"]
            assert files[0]["status"] == "added"
            assert "line one" in diff["data"]["patch"]

            rpc.send({"id": "u", "type": "undo"})
            undone = rpc.read_until(lambda record: record.get("id") == "u")
            assert undone["success"] is True
            assert undone["data"]["applied"] is True
            assert undone["data"]["turn"] == {"id": "t1", "sequence": 1}
            assert undone["data"]["undoDepth"] == 0
            assert undone["data"]["redoDepth"] == 1
            assert not (work / "notes.txt").exists()

            rpc.send({"id": "r", "type": "redo"})
            redone = rpc.read_until(lambda record: record.get("id") == "r")
            assert redone["data"]["applied"] is True
            assert redone["data"]["undoDepth"] == 1
            assert (work / "notes.txt").read_text(encoding="utf-8") == "line one\n"
        finally:
            assert rpc.close() == 0


def test_checkpoint_commands_report_when_disabled() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        work = repo(root / "repo")
        rpc = RpcProcess(
            "--model",
            "faux/faux-1",
            "--script",
            str(WRITE_SCRIPT),
            "--cwd",
            str(work),
            "--no-session",
            "--no-context-files",
        )
        try:
            rpc.send({"id": "u", "type": "undo"})
            response = rpc.read()
        finally:
            assert rpc.close() == 0
    assert response["success"] is False
    assert "disabled" in response["error"]


def test_undo_with_an_empty_stack_is_not_an_error() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        work = repo(root / "repo")
        rpc = start(work, root / "sessions")
        try:
            rpc.send({"id": "u", "type": "undo"})
            response = rpc.read()
        finally:
            assert rpc.close() == 0
    assert response["success"] is True
    assert response["data"]["applied"] is False
    assert "没有可撤销" in response["data"]["message"]
