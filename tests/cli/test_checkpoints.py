"""S38：检查点、``/undo``、``/redo``、``/diff``、``/status`` 与 Git 命令。

全部离线（faux 脚本驱动模型），但都是**真进程**：只有真进程才能证明
"改文件 → 退出 → 换一个进程恢复会话 → 撤销"这条链在磁盘上成立。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WRITE_SCRIPT = ROOT / "fixtures" / "scripts" / "s38_write.json"
EDIT_SCRIPT = ROOT / "fixtures" / "scripts" / "s38_edit.json"


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ("git", *args), cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


def repo(path: Path) -> Path:
    """一个提交过 ``app.py`` 的仓库：检查点与 git 命令都从干净状态开始。"""
    path.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "-b", "main", ".", cwd=path)
    git("config", "user.email", "t@example.com", cwd=path)
    git("config", "user.name", "t", cwd=path)
    (path / "app.py").write_text("print('v1')\n", encoding="utf-8")
    git("add", "-A", cwd=path)
    git("commit", "-qm", "init", cwd=path)
    return path


def run_repl(
    *args: str,
    stdin: str = "",
    cwd: Path,
    timeout: float = 180.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--repl",
            "--model",
            "faux/faux-1",
            *args,
        ],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(cwd),
        env={**os.environ, "NO_COLOR": "1"},
        timeout=timeout,
    )


def session_file(directory: Path) -> Path:
    files = list(directory.glob("*.jsonl"))
    assert len(files) == 1, files
    return files[0]


def test_undo_and_redo_across_processes(tmp_path: Path) -> None:
    work = repo(tmp_path / "repo")
    sessions = tmp_path / "sessions"

    first = run_repl(
        "--script",
        str(WRITE_SCRIPT),
        "--session-dir",
        str(sessions),
        "--no-context-files",
        stdin="写个文件\n/quit\n",
        cwd=work,
    )
    assert first.returncode == 0, first.stderr
    assert (work / "notes.txt").read_text(encoding="utf-8") == "line one\n"
    saved = session_file(sessions)

    # 换一个进程恢复会话：快照目录按会话 id 命名，所以撤销历史还在。
    undo = run_repl(
        "--script",
        str(WRITE_SCRIPT),
        "--session",
        str(saved),
        "--no-context-files",
        stdin="/undo\n/quit\n",
        cwd=work,
    )
    assert undo.returncode == 0, undo.stderr
    assert "已撤销第 1 回合" in undo.stdout
    assert "+ notes.txt" in undo.stdout
    assert not (work / "notes.txt").exists()

    redo = run_repl(
        "--script",
        str(WRITE_SCRIPT),
        "--session",
        str(saved),
        "--no-context-files",
        stdin="/redo\n/quit\n",
        cwd=work,
    )
    assert redo.returncode == 0, redo.stderr
    assert "已重做第 1 回合" in redo.stdout
    assert (work / "notes.txt").read_text(encoding="utf-8") == "line one\n"


def test_undo_without_changes_is_a_quiet_no_op(tmp_path: Path) -> None:
    work = repo(tmp_path / "repo")
    result = run_repl(
        "--script",
        str(WRITE_SCRIPT),
        "--session-dir",
        str(tmp_path / "sessions"),
        "--no-context-files",
        stdin="/undo\n/redo\n/quit\n",
        cwd=work,
    )
    assert result.returncode == 0, result.stderr
    assert "没有可撤销" in result.stdout
    assert "没有可重做" in result.stdout


def test_diff_reports_the_session_changes(tmp_path: Path) -> None:
    work = repo(tmp_path / "repo")
    result = run_repl(
        "--script",
        str(EDIT_SCRIPT),
        "--session-dir",
        str(tmp_path / "sessions"),
        "--no-context-files",
        stdin="改一下 app.py\n/diff\n/quit\n",
        cwd=work,
    )
    assert result.returncode == 0, result.stderr
    assert "本次会话的文件改动：" in result.stdout
    assert "~ app.py" in result.stdout
    assert "-print('v1')" in result.stdout
    assert "+print('v2')" in result.stdout
    # 与 git 的结论一致：工作树里确实是这一处改动。
    assert "M app.py" in git("status", "--porcelain", cwd=work)


def test_diff_git_flag_falls_back_to_the_raw_diff(tmp_path: Path) -> None:
    work = repo(tmp_path / "repo")
    (work / "app.py").write_text("print('manual edit')\n", encoding="utf-8")
    result = run_repl(
        "--script",
        str(WRITE_SCRIPT),
        "--session-dir",
        str(tmp_path / "sessions"),
        "--no-context-files",
        stdin="/diff --git\n/quit\n",
        cwd=work,
    )
    assert result.returncode == 0, result.stderr
    assert "执行只读命令" in result.stdout
    assert "+print('manual edit')" in result.stdout


def test_status_shows_workspace_and_checkpoints(tmp_path: Path) -> None:
    work = repo(tmp_path / "repo")
    result = run_repl(
        "--script",
        str(EDIT_SCRIPT),
        "--session-dir",
        str(tmp_path / "sessions"),
        "--no-context-files",
        stdin="改一下\n/status\n/quit\n",
        cwd=work,
    )
    assert result.returncode == 0, result.stderr
    assert "工作区：" in result.stdout
    assert "main" in result.stdout
    assert "检查点：1 个回合 · 1 可撤销" in result.stdout


def test_status_in_a_plain_directory_says_not_a_repo(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    result = run_repl(
        "--script",
        str(WRITE_SCRIPT),
        "--session-dir",
        str(tmp_path / "sessions"),
        "--no-context-files",
        stdin="/status\n/commit\n/quit\n",
        cwd=plain,
    )
    assert result.returncode == 0, result.stderr
    assert "不是 Git 仓库" in result.stdout
    # 非仓库时 /commit 必须明说，并且告诉用户哪些能力还在。
    assert "文件检查点不受影响" in result.stdout


def test_commit_after_confirmation(tmp_path: Path) -> None:
    work = repo(tmp_path / "repo")
    (work / "app.py").write_text("print('v2')\n", encoding="utf-8")
    result = run_repl(
        "--script",
        str(WRITE_SCRIPT),
        "--session-dir",
        str(tmp_path / "sessions"),
        "--no-context-files",
        stdin="/commit 更新 app.py\ny\n/quit\n",
        cwd=work,
    )
    assert result.returncode == 0, result.stderr
    assert "提交消息：更新 app.py" in result.stdout
    assert "已提交" in result.stdout
    assert git("log", "-1", "--pretty=%s", cwd=work) == "更新 app.py"


def test_commit_declined_leaves_the_tree_untouched(tmp_path: Path) -> None:
    work = repo(tmp_path / "repo")
    (work / "app.py").write_text("print('v2')\n", encoding="utf-8")
    result = run_repl(
        "--script",
        str(WRITE_SCRIPT),
        "--session-dir",
        str(tmp_path / "sessions"),
        "--no-context-files",
        stdin="/commit\nn\n/quit\n",
        cwd=work,
    )
    assert result.returncode == 0, result.stderr
    assert "未提交" in result.stdout
    assert git("log", "-1", "--pretty=%s", cwd=work) == "init"
    assert "M app.py" in git("status", "--porcelain", cwd=work)


def test_git_branch_and_log(tmp_path: Path) -> None:
    work = repo(tmp_path / "repo")
    result = run_repl(
        "--script",
        str(WRITE_SCRIPT),
        "--session-dir",
        str(tmp_path / "sessions"),
        "--no-context-files",
        stdin=(
            "/git branch create feature/x\n/git branch list\n/git branch bogus\n/git log\n/quit\n"
        ),
        cwd=work,
    )
    assert result.returncode == 0, result.stderr
    assert "已创建分支 feature/x" in result.stdout
    assert "* main" in result.stdout
    assert "feature/x" in result.stdout
    assert "未知子命令 bogus" in result.stdout
    assert "init" in result.stdout


def test_worktree_add_and_remove(tmp_path: Path) -> None:
    work = repo(tmp_path / "repo")
    target = tmp_path / "wt"
    result = run_repl(
        "--script",
        str(WRITE_SCRIPT),
        "--session-dir",
        str(tmp_path / "sessions"),
        "--no-context-files",
        stdin=f"/worktree add {target} task/x\n/worktree list\n/worktree remove {target}\n/quit\n",
        cwd=work,
    )
    assert result.returncode == 0, result.stderr
    assert "已创建工作树" in result.stdout
    assert "task/x" in result.stdout
    assert "已删除工作树" in result.stdout
    assert not target.exists()


def test_checkpoints_can_be_disabled(tmp_path: Path) -> None:
    work = repo(tmp_path / "repo")
    result = run_repl(
        "--script",
        str(WRITE_SCRIPT),
        "--session-dir",
        str(tmp_path / "sessions"),
        "--no-context-files",
        "--no-checkpoint",
        stdin="写个文件\n/undo\n/quit\n",
        cwd=work,
    )
    assert result.returncode == 0, result.stderr
    assert "检查点未启用" in result.stdout
    # 文件照常写入：关掉的是"可以撤销"，不是写文件的能力。
    assert (work / "notes.txt").exists()
