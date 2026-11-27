"""影子仓库快照、回合记录、撤销/重做与会话 diff。

测试用真实 git 子进程与真实文件系统：这些都是"看起来对但实际错"的高发区
（索引残留、符号链接、忽略文件、进程重启），只有真跑才作数。
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from braid_ai import FakeClock
from braid_coding_agent.checkpoint import CheckpointError, CheckpointSettings, CheckpointStore

T0 = 1_760_000_000_000


def git_out(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ("git", *args), cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


def project_repo(root: Path) -> Path:
    """一个正常的项目仓库：已提交一个文件，工作树干净。"""
    root.mkdir(parents=True, exist_ok=True)
    git_out("init", "-q", "-b", "main", ".", cwd=root)
    git_out("config", "user.email", "t@example.com", cwd=root)
    git_out("config", "user.name", "t", cwd=root)
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    git_out("add", "-A", cwd=root)
    git_out("commit", "-qm", "init", cwd=root)
    return root


def store_for(root: Path, sessions: Path, *, session_id: str = "s1") -> CheckpointStore:
    return CheckpointStore(
        cwd=str(root),
        session_dir=str(sessions),
        session_id=session_id,
        clock=FakeClock(now=T0, monotonic=0),
        settings=CheckpointSettings(),
    )


async def test_capture_is_content_addressed_and_stable(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    store = store_for(root, tmp_path / "sessions")
    first = await store.capture()
    second = await store.capture()
    assert first == second

    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    third = await store.capture()
    assert third != first

    # 再写回原内容：树哈希回到第一棵，说明按内容而不是按时间寻址。
    (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
    assert await store.capture() == first


async def test_objects_are_deduped_by_content(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    store = store_for(root, tmp_path / "sessions")
    repo = Path(store.repo_path)
    await store.capture()
    before = {path.name for path in (repo / "objects").glob("??/*") if path.is_file()}
    (root / "dup.txt").write_text("print('v1')\n", encoding="utf-8")
    await store.capture()
    after = {path.name for path in (repo / "objects").glob("??/*") if path.is_file()}
    # 新文件与 app.py 内容相同：只多出一个树对象，blob 复用。
    added = after - before
    assert len(added) <= 2


async def test_turn_records_changes_and_undo_restores_them(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    store = store_for(root, tmp_path / "sessions")
    original = (root / "app.py").read_text(encoding="utf-8")

    await store.begin_turn()
    (root / "app.py").write_text("print('broken')\n", encoding="utf-8")
    (root / "new.txt").write_text("new\n", encoding="utf-8")
    turn = await store.end_turn()

    assert turn is not None
    assert [change.path for change in turn.changes] == ["app.py", "new.txt"]
    assert turn.changes[0].status == "modified"
    assert turn.changes[1].status == "added"

    result = await store.undo()
    assert result.applied
    assert (root / "app.py").read_text(encoding="utf-8") == original
    assert not (root / "new.txt").exists()

    redone = await store.redo()
    assert redone.applied
    assert (root / "app.py").read_text(encoding="utf-8") == "print('broken')\n"
    assert (root / "new.txt").read_text(encoding="utf-8") == "new\n"


async def test_deleted_files_come_back_on_undo(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    store = store_for(root, tmp_path / "sessions")
    await store.begin_turn()
    os.remove(root / "app.py")
    await store.end_turn()
    assert not (root / "app.py").exists()
    await store.undo()
    assert (root / "app.py").read_text(encoding="utf-8") == "print('v1')\n"


async def test_turn_without_changes_is_not_undoable(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    store = store_for(root, tmp_path / "sessions")
    await store.begin_turn()
    await store.end_turn()
    result = await store.undo()
    assert not result.applied
    assert "没有可撤销" in result.message


async def test_undo_skips_turns_that_changed_nothing(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    store = store_for(root, tmp_path / "sessions")
    await store.begin_turn()
    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    await store.end_turn()
    await store.begin_turn()  # 只聊了一句话，没有改文件
    await store.end_turn()
    result = await store.undo()
    assert result.applied
    assert (root / "app.py").read_text(encoding="utf-8") == "print('v1')\n"


async def test_redo_stack_is_cleared_by_a_new_change(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    store = store_for(root, tmp_path / "sessions")
    await store.begin_turn()
    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    await store.end_turn()
    await store.undo()
    assert store.status().redoable == 1

    await store.begin_turn()
    (root / "other.txt").write_text("x\n", encoding="utf-8")
    await store.end_turn()
    assert store.status().redoable == 0
    assert not (await store.redo()).applied


async def test_undo_twice_walks_back_two_turns(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    store = store_for(root, tmp_path / "sessions")
    for index in (2, 3):
        await store.begin_turn()
        (root / "app.py").write_text(f"print('v{index}')\n", encoding="utf-8")
        await store.end_turn()
    await store.undo()
    await store.undo()
    assert (root / "app.py").read_text(encoding="utf-8") == "print('v1')\n"
    assert store.status().undoable == 0


async def test_file_snapshot_covers_gitignored_files(tmp_path: Path) -> None:
    """``.gitignore`` 里的文件不进树，所以由 write/edit 前的内容快照负责。"""
    root = project_repo(tmp_path / "repo")
    (root / ".gitignore").write_text("*.local\n", encoding="utf-8")
    (root / "secrets.local").write_text("before\n", encoding="utf-8")
    store = store_for(root, tmp_path / "sessions")

    await store.begin_turn()
    await store.record_file("secrets.local")
    (root / "secrets.local").write_text("after\n", encoding="utf-8")
    turn = await store.end_turn()

    assert turn is not None
    assert [(change.path, change.status) for change in turn.changes] == [
        ("secrets.local", "modified")
    ]
    await store.undo()
    assert (root / "secrets.local").read_text(encoding="utf-8") == "before\n"


async def test_file_snapshot_removes_a_created_ignored_file_on_undo(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    (root / ".gitignore").write_text("*.local\n", encoding="utf-8")
    store = store_for(root, tmp_path / "sessions")

    await store.begin_turn()
    await store.record_file("fresh.local")
    (root / "fresh.local").write_text("created\n", encoding="utf-8")
    turn = await store.end_turn()

    assert turn is not None
    assert turn.changes[0].status == "added"
    await store.undo()
    assert not (root / "fresh.local").exists()


async def test_symlinks_and_hardlinks_are_skipped_with_a_reason(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    (root / "target.txt").write_text("target\n", encoding="utf-8")
    os.symlink("target.txt", root / "link.txt")
    os.link(root / "target.txt", root / "hard.txt")
    store = store_for(root, tmp_path / "sessions")

    await store.capture()
    skipped = {item.path: item.reason for item in store.status().skipped}
    assert skipped["link.txt"] == "symlink"
    # 硬链接的两个名字指向同一个 inode，都跳过：写回其中一份会让另一个名字留在旧内容上。
    assert skipped["hard.txt"] == "hardlink"
    assert skipped["target.txt"] == "hardlink"
    tree = await store.capture()
    names = set(await store.list_tree(tree))
    assert "link.txt" not in names
    assert "target.txt" not in names
    assert "app.py" in names


async def test_snapshot_directory_inside_the_workspace_is_ignored(tmp_path: Path) -> None:
    """会话目录落在工作区里时，影子仓库不能把自己抓进快照。"""
    root = project_repo(tmp_path / "repo")
    store = store_for(root, root / ".sessions")
    first = await store.capture()
    second = await store.capture()
    assert first == second
    names = await store.list_tree(second)
    assert not [name for name in names if name.startswith(".sessions/")]
    assert "app.py" in names


async def test_restore_never_deletes_skipped_paths(tmp_path: Path) -> None:
    """``link.txt`` 不在任何快照里，但那不是删除它的理由。"""
    root = project_repo(tmp_path / "repo")
    os.symlink("app.py", root / "link.txt")
    store = store_for(root, tmp_path / "sessions")
    await store.begin_turn()
    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    await store.end_turn()

    await store.undo()
    assert os.path.islink(root / "link.txt")
    assert (root / "app.py").read_text(encoding="utf-8") == "print('v1')\n"


async def test_large_files_are_skipped(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    (root / "big.bin").write_bytes(b"0" * 4096)
    store = CheckpointStore(
        cwd=str(root),
        session_dir=str(tmp_path / "sessions"),
        session_id="s1",
        clock=FakeClock(now=T0, monotonic=0),
        settings=CheckpointSettings(max_file_bytes=1024),
    )
    await store.capture()
    reasons = {item.path: item.reason for item in store.status().skipped}
    assert reasons["big.bin"] == "too_large"


async def test_exclude_patterns_keep_files_out_of_the_snapshot(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    (root / "debug.log").write_text("noise\n", encoding="utf-8")
    store = CheckpointStore(
        cwd=str(root),
        session_dir=str(tmp_path / "sessions"),
        session_id="s1",
        clock=FakeClock(now=T0, monotonic=0),
        settings=CheckpointSettings(exclude=("*.log",)),
    )
    tree = await store.capture()
    assert "debug.log" not in await store.list_tree(tree)
    assert "app.py" in await store.list_tree(tree)


async def test_session_diff_matches_git_diff_name_list(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    store = store_for(root, tmp_path / "sessions")
    await store.begin_turn()
    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    (root / "added.py").write_text("x = 1\n", encoding="utf-8")
    await store.end_turn()

    diff = await store.diff()
    assert [change.path for change in diff.changes] == ["added.py", "app.py"]
    assert "print('v2')" in diff.patch
    # 与 git 的结论一致：工作树相对 HEAD 的改动就是这些文件（含未跟踪的新文件）。
    changes = subprocess.run(
        ("git", "status", "--porcelain", "-uall"),
        cwd=str(root),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert sorted(change.path for change in diff.changes) == sorted(line[3:] for line in changes)
    assert "print('v2')" in git_out("diff", "--", "app.py", cwd=root)


async def test_diff_excludes_changes_that_predate_the_session(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    (root / "app.py").write_text("print('dirty at start')\n", encoding="utf-8")
    store = store_for(root, tmp_path / "sessions")
    await store.begin_turn()
    (root / "session.txt").write_text("session\n", encoding="utf-8")
    await store.end_turn()

    diff = await store.diff()
    # 会话开始前就脏的文件不算这次会话的改动，但它确实出现在 git diff 里。
    assert [change.path for change in diff.changes] == ["session.txt"]
    assert "app.py" in git_out("diff", "--name-only", cwd=root)


async def test_history_survives_a_new_store_on_the_same_session(tmp_path: Path) -> None:
    """恢复会话（新进程、新对象）之后检查点仍然可用。"""
    root = project_repo(tmp_path / "repo")
    sessions = tmp_path / "sessions"
    first = store_for(root, sessions)
    await first.begin_turn()
    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    await first.end_turn()

    second = store_for(root, sessions)
    assert second.status().turns == 0  # 还没读盘
    await second.ensure_ready()
    assert second.status().undoable == 1

    result = await second.undo()
    assert result.applied
    assert (root / "app.py").read_text(encoding="utf-8") == "print('v1')\n"


async def test_interrupted_turn_is_still_undoable(tmp_path: Path) -> None:
    """进程在回合中途死掉：日志里有 begin 没有 end，下次打开要能收尾。"""
    root = project_repo(tmp_path / "repo")
    sessions = tmp_path / "sessions"
    first = store_for(root, sessions)
    await first.begin_turn()
    (root / "app.py").write_text("print('half done')\n", encoding="utf-8")

    second = store_for(root, sessions)
    await second.ensure_ready()
    status = second.status()
    assert status.undoable == 1
    assert status.broken == 1
    result = await second.undo()
    assert result.applied
    assert (root / "app.py").read_text(encoding="utf-8") == "print('v1')\n"


async def test_two_sessions_on_one_workspace_do_not_share_records(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    sessions = tmp_path / "sessions"
    a = store_for(root, sessions, session_id="session-a")
    b = store_for(root, sessions, session_id="session-b")
    assert a.repo_path != b.repo_path

    await a.begin_turn()
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    await a.end_turn()
    await b.begin_turn()
    (root / "b.txt").write_text("b\n", encoding="utf-8")
    await b.end_turn()

    await a.ensure_ready()
    await b.ensure_ready()
    assert a.status().undoable == 1
    assert b.status().undoable == 1
    # 每个会话只记自己回合里的改动：A 看不到 B 的 b.txt。
    assert [change.path for change in a.turns[0].changes] == ["a.txt"]
    assert [change.path for change in b.turns[0].changes] == ["b.txt"]

    # A 的撤销只回退 A 的那一回合：b.txt 由 B 创建，不在 A 的快照里。
    await a.undo()
    assert not (root / "a.txt").exists()
    assert (root / "b.txt").exists()
    assert b.status().undoable == 1


async def test_files_outside_the_workspace_are_still_recorded(tmp_path: Path) -> None:
    """权限引擎批准过的跨目录编辑，检查点也要能撤销。"""
    root = project_repo(tmp_path / "repo")
    outside = tmp_path / "outside.txt"
    outside.write_text("before\n", encoding="utf-8")
    store = store_for(root, tmp_path / "sessions")

    await store.begin_turn()
    await store.record_file("../outside.txt")
    outside.write_text("after\n", encoding="utf-8")
    turn = await store.end_turn()

    assert turn is not None
    assert [(change.path, change.status) for change in turn.changes] == [(str(outside), "modified")]
    await store.undo()
    assert outside.read_text(encoding="utf-8") == "before\n"


async def test_turn_log_is_jsonl_and_append_only(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    store = store_for(root, tmp_path / "sessions")
    await store.begin_turn()
    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    await store.end_turn()
    await store.undo()

    lines = Path(store.log_path).read_text(encoding="utf-8").splitlines()
    records = [json.loads(line) for line in lines]
    assert records[0]["type"] == "checkpoint"
    kinds = [record["type"] for record in records]
    assert kinds == ["checkpoint", "baseline", "turn", "turn_end", "undo"]


async def test_begin_turn_twice_is_rejected(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    store = store_for(root, tmp_path / "sessions")
    await store.begin_turn()
    with pytest.raises(RuntimeError):
        await store.begin_turn()


async def test_restore_leaves_ignored_and_untracked_paths_alone(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    (root / ".gitignore").write_text("*.cache\n", encoding="utf-8")
    store = store_for(root, tmp_path / "sessions")
    await store.begin_turn()
    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    await store.end_turn()

    (root / "keep.cache").write_text("keep\n", encoding="utf-8")
    await store.undo()
    assert (root / "keep.cache").read_text(encoding="utf-8") == "keep\n"
    assert (root / "app.py").read_text(encoding="utf-8") == "print('v1')\n"


# ------------------------------------------------------------------ 回退


async def test_bind_message_survives_a_restart(tmp_path: Path) -> None:
    """用户消息条目与回合的绑定要留在日志里：跨进程回退全靠它。"""
    root = project_repo(tmp_path / "repo")
    sessions = tmp_path / "sessions"
    first = store_for(root, sessions)
    await first.begin_turn()
    await first.bind_message("e0000001")
    await first.end_turn()

    second = store_for(root, sessions)
    await second.ensure_ready()
    turn = second.turn_for_message("e0000001")
    assert turn is not None
    assert turn.sequence == 1
    assert second.turn_for_message("e9999999") is None


async def test_bind_message_only_takes_the_first_user_message(tmp_path: Path) -> None:
    """同一个回合里的 steering 消息不该覆盖起点。"""
    store = store_for(project_repo(tmp_path / "repo"), tmp_path / "sessions")
    await store.begin_turn()
    await store.bind_message("e0000001")
    await store.bind_message("e0000002")
    await store.end_turn()

    assert store.turn_for_message("e0000001") is not None
    assert store.turn_for_message("e0000002") is None


async def test_changes_to_reports_the_whole_workspace_delta(tmp_path: Path) -> None:
    root = project_repo(tmp_path / "repo")
    store = store_for(root, tmp_path / "sessions")
    start = await store.capture()

    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    (root / "added.txt").write_text("new\n", encoding="utf-8")
    changes = await store.changes_to(start)
    by_path = {change.path: change for change in changes}
    assert by_path["app.py"].status == "modified"
    # 状态描述的是"恢复动作"：这棵树上没有 added.txt，恢复会把它删掉。
    assert by_path["added.txt"].status == "deleted"
    # 已经在那棵树上时没有改动。
    assert await store.changes_to(await store.capture()) == ()


async def test_restore_to_rewinds_the_whole_tree(tmp_path: Path) -> None:
    """整树恢复：改过的还原、新建的删掉、删掉的回来。"""
    root = project_repo(tmp_path / "repo")
    store = store_for(root, tmp_path / "sessions")
    start = await store.capture()

    (root / "app.py").unlink()
    (root / "added.txt").write_text("new\n", encoding="utf-8")

    changes = await store.restore_to(start)
    by_path = {change.path: change for change in changes}
    assert by_path["app.py"].status == "added"
    assert by_path["added.txt"].status == "deleted"
    assert (root / "app.py").read_text(encoding="utf-8") == "print('v1')\n"
    assert not (root / "added.txt").exists()
    # 恢复之后工作区就是那棵树，再抓一次必须命中同一棵树。
    assert await store.capture() == start


async def test_truncate_from_drops_later_turns_for_good(tmp_path: Path) -> None:
    """回退之后被丢弃的回合不能继续留在撤销栈里，重启也不能复活。"""
    root = project_repo(tmp_path / "repo")
    sessions = tmp_path / "sessions"
    store = store_for(root, sessions)
    await store.begin_turn()
    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    await store.end_turn()
    await store.begin_turn()
    (root / "app.py").write_text("print('v3')\n", encoding="utf-8")
    second = await store.end_turn()
    assert second is not None
    assert store.status().undoable == 2

    await store.truncate_from(second.sequence)
    assert store.status().turns == 1
    assert store.status().undoable == 1
    assert store.turn_for_message("nothing") is None

    result = await store.undo()
    assert result.applied
    assert result.turn is not None
    assert result.turn.sequence == 1
    assert (root / "app.py").read_text(encoding="utf-8") == "print('v1')\n"

    reopened = store_for(root, sessions)
    await reopened.ensure_ready()
    assert reopened.status().undoable == 0


async def test_truncate_from_is_rejected_while_a_turn_is_open(tmp_path: Path) -> None:
    store = store_for(project_repo(tmp_path / "repo"), tmp_path / "sessions")
    await store.begin_turn()
    with pytest.raises(CheckpointError):
        await store.truncate_from(1)


async def test_session_directory_inside_the_workspace_never_enters_the_snapshot(
    tmp_path: Path,
) -> None:
    """``--session-dir ./.sessions`` 时，会话文件不能进快照。

    进去的后果不是"多一个文件"：整树恢复会把它当成"目标快照之后新增的文件"删掉，
    用户回退一次就丢掉自己的会话，而且那份文件此刻正被自己锁着。
    """
    root = project_repo(tmp_path / "repo")
    sessions = root / ".sessions"
    store = store_for(root, sessions)
    start = await store.capture()

    sessions.mkdir(parents=True, exist_ok=True)
    (sessions / "2026-01-01T00-00-00-000Z_abc.jsonl").write_text("{}\n", encoding="utf-8")
    (sessions / "2026-01-01T00-00-00-000Z_abc.jsonl.lock").write_text("", encoding="utf-8")
    current = await store.capture()

    # 会话文件不影响树：抓两次得到同一棵树，恢复也就不会删它。
    assert current == start
    assert not [path for path in await store.list_tree(current) if ".sessions" in path]

    (root / "app.py").write_text("print('v2')\n", encoding="utf-8")
    await store.restore_to(start)
    assert (sessions / "2026-01-01T00-00-00-000Z_abc.jsonl").exists()
    assert (root / "app.py").read_text(encoding="utf-8") == "print('v1')\n"
