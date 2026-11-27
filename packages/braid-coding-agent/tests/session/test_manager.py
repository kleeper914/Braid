"""SessionManager 行为测试：持久化、坏行、分支、压缩、context_edit、fork/clone、迁移。

所有落盘测试用 ``tempfile`` 建临时目录（与 braid-ai 测试的 conftest 同一理由），
时钟用 ``FakeClock``、条目 id 用计数器工厂，保证完全确定。
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path

import pytest

from braid_ai.types import AssistantMessage, SystemMessage, TextContent, Usage, UserMessage
from braid_ai.utils.clock import FakeClock
from braid_coding_agent.session.entries import (
    BranchSummaryEntry,
    CompactionEntry,
    ContextReplacement,
    CustomMessage,
    LabelEntry,
    SessionFormatError,
    SessionMessageEntry,
    entry_to_wire,
    iso_from_ms,
)
from braid_coding_agent.session.manager import (
    SessionManager,
    assert_valid_session_id,
    default_session_dir,
    load_entries_from_file,
)

MS_0 = 1_767_225_600_000  # 2026-01-01T00:00:00.000Z


def counter_ids() -> Callable[[], str]:
    """递增的 8 位条目 id 工厂。"""
    state = {"n": 0}

    def factory() -> str:
        state["n"] += 1
        return f"e{state['n']:07d}"

    return factory


def make_manager(cwd: str = "/proj") -> SessionManager:
    return SessionManager.in_memory(cwd, clock=FakeClock(now=MS_0), entry_id_factory=counter_ids())


def user_msg(text: str, timestamp: int = 1) -> UserMessage:
    return UserMessage(timestamp=timestamp, content=text)


def assistant_msg(text: str, timestamp: int = 2) -> AssistantMessage:
    return AssistantMessage(
        timestamp=timestamp,
        content=[TextContent(text=text)],
        api="openai-completions",
        provider="deepseek",
        model="deepseek-chat",
        usage=Usage(input=10, output=5, total_tokens=15),
        stop_reason="stop",
    )


def append_exchange(manager: SessionManager, question: str, answer: str) -> tuple[str, str]:
    user_id = manager.append_message(user_msg(question))
    assistant_id = manager.append_message(assistant_msg(answer))
    return user_id, assistant_id


def roles_of(manager: SessionManager) -> list[str]:
    return [message.role for message in manager.build_context().messages]


# ------------------------------------------------------------------ 持久化


def test_file_created_only_once_a_user_message_exists() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        session_dir = os.path.join(tmp, "sessions")
        manager = SessionManager.create(
            "/proj", session_dir, clock=FakeClock(now=MS_0), entry_id_factory=counter_ids()
        )
        manager.append_message(SystemMessage(timestamp=0, content="sys"))
        manager.append_model_change("deepseek", "deepseek-chat")
        session_file = manager.get_session_file()
        assert session_file is not None
        # 纯设置条目不落盘：开了 pi 没说话就不留文件
        assert not os.path.exists(session_file)

        manager.append_message(user_msg("hello"))
        assert os.path.exists(session_file)
        # 首次落盘一次写全：头 + 系统 + 模型切换 + 用户消息
        lines = Path(session_file).read_text(encoding="utf-8").splitlines()
        assert len(lines) == 4

        manager.append_message(assistant_msg("hi"))
        lines = Path(session_file).read_text(encoding="utf-8").splitlines()
        assert len(lines) == 5  # 之后每次追加只写一行


def test_append_and_reload_round_trip() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        session_dir = os.path.join(tmp, "sessions")
        manager = SessionManager.create(
            "/proj", session_dir, clock=FakeClock(now=MS_0), entry_id_factory=counter_ids()
        )
        append_exchange(manager, "q1", "a1")
        append_exchange(manager, "q2", "a2")
        session_file = manager.get_session_file()
        assert session_file is not None
        # 同一个文件同一时刻只允许一个写入者：交接前先释放。
        manager.release_lock()

        resumed = SessionManager.open(session_file, entry_id_factory=counter_ids())
        assert roles_of(resumed) == ["user", "assistant", "user", "assistant"]
        assert resumed.get_entry_count() == 4
        assert resumed.leaf_id == manager.leaf_id
        assert [entry.id for entry in resumed.get_entries()] == [
            entry.id for entry in manager.get_entries()
        ]


def test_entry_timestamps_are_iso_with_milliseconds_and_message_ts_is_int() -> None:
    manager = make_manager()
    entry_id = manager.append_message(user_msg("hi"))
    entry = manager.get_entry(entry_id)
    assert isinstance(entry, SessionMessageEntry)
    assert entry.timestamp == iso_from_ms(MS_0)
    assert entry.timestamp.endswith(".000Z")
    assert isinstance(entry.message.timestamp, int)


# ------------------------------------------------------------------ 坏行


def test_truncated_tail_is_ignored_and_repaired() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "s.jsonl")
        manager = SessionManager.open(
            path, clock=FakeClock(now=MS_0), entry_id_factory=counter_ids()
        )
        append_exchange(manager, "q1", "a1")
        session_file = manager.get_session_file()
        assert session_file is not None
        original_lines = Path(session_file).read_text(encoding="utf-8").splitlines()
        assert len(original_lines) == 3

        # 模拟追加中途崩溃：截掉最后一行，粘上半截 JSON，不留换行符
        broken = "\n".join(original_lines[:-1]) + "\n" + original_lines[-1][:40]
        Path(session_file).write_text(broken, encoding="utf-8")

        manager.release_lock()
        resumed = SessionManager.open(session_file, entry_id_factory=counter_ids())
        assert resumed.get_entry_count() == 1  # 只丢坏尾行：剩头 + 用户消息
        assert Path(session_file).read_text(encoding="utf-8").endswith("\n")  # 补了换行


def test_terminated_bad_line_in_the_middle_raises() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "s.jsonl")
        manager = SessionManager.open(
            path, clock=FakeClock(now=MS_0), entry_id_factory=counter_ids()
        )
        append_exchange(manager, "q1", "a1")
        session_file = manager.get_session_file()
        assert session_file is not None
        lines = Path(session_file).read_text(encoding="utf-8").splitlines()
        lines.append('{"type":"message","id":"broken"')  # 有换行符结尾的坏行 = 真实损坏
        Path(session_file).write_text("\n".join(lines) + "\n", encoding="utf-8")
        # 锁在读文件之前取，所以先交接再重开，否则撞上的是锁错误。
        manager.release_lock()
        with pytest.raises(SessionFormatError):
            SessionManager.open(session_file, entry_id_factory=counter_ids())


def test_non_session_file_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "s.jsonl")
        Path(path).write_text('{"hello": "world"}\n', encoding="utf-8")
        with pytest.raises(SessionFormatError):
            SessionManager.open(path, entry_id_factory=counter_ids())


def test_empty_existing_file_is_initialized() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "s.jsonl")
        Path(path).write_text("", encoding="utf-8")
        manager = SessionManager.open(
            path, clock=FakeClock(now=MS_0), entry_id_factory=counter_ids()
        )
        header = manager.get_header()
        assert header is not None
        assert header.version == 3
        assert len(Path(path).read_text(encoding="utf-8").splitlines()) == 1


def test_headerless_load_returns_empty_raw_list() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "not-a-session.jsonl")
        Path(path).write_text('{"nope": true}\n', encoding="utf-8")
        assert load_entries_from_file(path) == []


# ------------------------------------------------------------------ 分支


def test_branching_keeps_old_branch_in_file() -> None:
    manager = make_manager()
    q1, a1 = append_exchange(manager, "q1", "a1")
    q2, a2 = append_exchange(manager, "q2", "a2")
    manager.move_to(a1)
    alt_user = manager.append_message(user_msg("q2 alt"))
    alt_assistant = manager.append_message(assistant_msg("a2 alt"))

    # 树：q1 的助手回答下长出了两个分支
    assert len(manager.get_children(a1)) == 2
    assert roles_of(manager) == ["user", "assistant", "user", "assistant"]
    last = manager.build_context().messages[-1]
    assert isinstance(last, AssistantMessage)
    assert last.content[0].text == "a2 alt"

    # 全部 6 个条目都在（含被放弃分支），原始条目未被修改
    all_ids = {entry.id for entry in manager.get_entries()}
    assert all_ids == {q1, a1, q2, a2, alt_user, alt_assistant}

    # 旧分支的上下文仍可投影：从 q2 回溯只有 q1 → a1 → q2
    manager.move_to(q2)
    assert roles_of(manager) == ["user", "assistant", "user"]


def test_move_to_unknown_entry_raises() -> None:
    manager = make_manager()
    with pytest.raises(ValueError):
        manager.move_to("nope0000")


def test_move_to_none_starts_another_root() -> None:
    manager = make_manager()
    append_exchange(manager, "q1", "a1")
    manager.move_to(None)
    new_root = manager.append_message(user_msg("fresh"))
    entry = manager.get_entry(new_root)
    assert entry is not None
    assert entry.parent_id is None


# ------------------------------------------------------------------ 回退


def test_rewind_appends_a_branch_summary_at_the_target() -> None:
    manager = make_manager()
    _q1, a1 = append_exchange(manager, "q1", "a1")
    append_exchange(manager, "q2", "a2")
    append_exchange(manager, "q3", "a3")

    entry_id = manager.rewind(a1, "放弃了第 2、3 轮")
    entry = manager.get_entry(entry_id)
    assert isinstance(entry, BranchSummaryEntry)
    assert entry.parent_id == a1
    # 被放弃路径的叶子记在 from_id 上：恢复与导出要能看出"从哪儿回来的"。
    assert entry.from_id is not None
    assert manager.leaf_id == entry_id

    # 上下文：q1 → a1 → 摘要，之后的问题接在摘要后面
    assert roles_of(manager) == ["user", "assistant", "branchSummary"]
    follow_up = manager.append_message(user_msg("换个说法"))
    assert manager.get_entry(follow_up) is not None
    assert roles_of(manager) == ["user", "assistant", "branchSummary", "user"]

    # 被放弃的条目一个都没少
    assert len(manager.get_entries()) == 6 + 1 + 1


def test_rewind_to_start_drops_everything_from_the_path() -> None:
    manager = make_manager()
    append_exchange(manager, "q1", "a1")
    entry_id = manager.rewind(None, "重新开始")
    entry = manager.get_branch()
    assert [item.id for item in entry] == [entry_id]
    assert entry[0].parent_id is None
    assert manager.build_context().messages[0].role == "branchSummary"


def test_rewind_rejects_a_target_outside_the_active_branch() -> None:
    manager = make_manager()
    _, a1 = append_exchange(manager, "q1", "a1")
    manager.move_to(a1)
    abandoned = manager.append_message(user_msg("另一条线"))
    manager.move_to(a1)
    append_exchange(manager, "q2", "a2")

    with pytest.raises(ValueError) as excinfo:
        manager.rewind(abandoned, "不该成功")
    assert "不在活动分支上" in str(excinfo.value)

    with pytest.raises(ValueError):
        manager.rewind("missing0", "不该成功")


def test_rewind_survives_a_reload() -> None:
    """重启后叶子由文件顺序恢复：摘要条目是最后写下的一行，路径自然从它继续。"""
    with tempfile.TemporaryDirectory() as tmp:
        session_dir = os.path.join(tmp, "sessions")
        manager = SessionManager.create(
            "/proj", session_dir, clock=FakeClock(now=MS_0), entry_id_factory=counter_ids()
        )
        q1, a1 = append_exchange(manager, "q1", "a1")
        append_exchange(manager, "q2", "a2")
        session_file = manager.get_session_file()
        assert session_file is not None
        manager.rewind(a1, "回退到第一轮之后")
        manager.append_message(user_msg("回头再问"))
        manager.release_lock()

        reopened = SessionManager.open(session_file)
        assert roles_of(reopened) == ["user", "assistant", "branchSummary", "user"]
        assert reopened.get_entry(q1) is not None
        reopened.release_lock()


# ------------------------------------------------------------------ 压缩


def test_compaction_replaces_old_messages_in_context() -> None:
    manager = make_manager()
    manager.append_message(SystemMessage(timestamp=0, content="You are helpful."))
    q1, _a1 = append_exchange(manager, "q1", "a1")
    q2, a2 = append_exchange(manager, "q2", "a2")
    compaction_id = manager.append_compaction(
        summary="第一轮的摘要", first_kept_entry_id=q2, tokens_before=100
    )
    append_exchange(manager, "q3", "a3")

    context = manager.build_context()
    assert [message.role for message in context.messages] == [
        "system",  # 压缩检查点
        "compactionSummary",
        "user",  # 保留区间从 q2 起
        "assistant",
        "user",  # 压缩之后的 q3
        "assistant",
    ]
    checkpoint = context.messages[0]
    assert isinstance(checkpoint, SystemMessage)
    assert checkpoint.content == "You are helpful."
    summary = context.messages[1]
    assert "第一轮的摘要" in summary.summary

    # 原始条目一个不少（压缩是投影，删除历史不存在）
    assert manager.get_entry_count() == 8
    assert manager.get_entry(q1) is not None
    assert manager.get_entry(a2) is not None
    assert manager.get_entry(compaction_id) is not None


def test_compaction_checkpoint_computed_from_projection() -> None:
    manager = make_manager()
    manager.append_message(SystemMessage(timestamp=0, content="base"))
    manager.append_message(SystemMessage(timestamp=1, content="", sections={"tools": "<tools/>"}))
    _q1, _a1 = append_exchange(manager, "q1", "a1")
    manager.append_compaction(summary="s", first_kept_entry_id="e0000001", tokens_before=10)
    context = manager.build_context()
    checkpoint = context.messages[0]
    assert isinstance(checkpoint, SystemMessage)
    assert checkpoint.content == "base"
    assert checkpoint.sections == {"tools": "<tools/>"}


def test_retain_none_compaction_keeps_only_summary_and_after() -> None:
    manager = make_manager()
    append_exchange(manager, "q1", "a1")
    manager.append_compaction(summary="全量摘要", first_kept_entry_id=None, tokens_before=50)
    append_exchange(manager, "q2", "a2")
    context = manager.build_context()
    assert [message.role for message in context.messages] == [
        "compactionSummary",
        "user",
        "assistant",
    ]


# ------------------------------------------------------------------ context_edit


def test_context_edit_omits_target_but_keeps_entry() -> None:
    manager = make_manager()
    append_exchange(manager, "q1", "a1")
    a1_id = manager.get_entries()[1].id
    manager.append_message(user_msg("q2"))
    manager.append_context_edit(a1_id, None)

    assert roles_of(manager) == ["user", "user"]
    assert manager.get_entry(a1_id) is not None  # 原始条目还在
    assert manager.get_entry_count() == 4


def test_context_edit_replaces_assistant_content_as_text_block() -> None:
    manager = make_manager()
    manager.append_message(user_msg("q1"))
    a1 = manager.append_message(assistant_msg("original"))
    manager.append_context_edit(a1, ContextReplacement(content="edited"))

    context = manager.build_context()
    assistant = context.messages[1]
    assert isinstance(assistant, AssistantMessage)
    assert [block.text for block in assistant.content] == ["edited"]
    assert assistant.model == "deepseek-chat"  # 角色与元数据保留，只换内容


def test_context_edit_rejects_off_branch_target() -> None:
    manager = make_manager()
    q1, a1 = append_exchange(manager, "q1", "a1")
    append_exchange(manager, "q2", "a2")
    manager.move_to(q1)  # 活动分支只剩 q1，a1 不在上面
    with pytest.raises(ValueError):
        manager.append_context_edit(a1, ContextReplacement(content="x"))


def test_context_edit_rejects_system_message_target() -> None:
    manager = make_manager()
    manager.append_message(SystemMessage(timestamp=0, content="sys"))
    sys_id = manager.get_entries()[0].id
    with pytest.raises(ValueError):
        manager.append_context_edit(sys_id, ContextReplacement(content="x"))


# ------------------------------------------------------------------ fork / clone


def test_fork_writes_new_file_with_parent_pointer() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        session_dir = os.path.join(tmp, "sessions")
        manager = SessionManager.create(
            "/proj", session_dir, clock=FakeClock(now=MS_0), entry_id_factory=counter_ids()
        )
        append_exchange(manager, "q1", "a1")
        append_exchange(manager, "q2", "a2")
        original_file = manager.get_session_file()
        assert original_file is not None

        forked = manager.fork("e0000002")  # a1
        forked_file = forked.get_session_file()
        assert forked_file is not None
        assert forked_file != original_file
        assert os.path.exists(forked_file)
        header = forked.get_header()
        assert header is not None
        assert header.parent_session == original_file
        # 新文件只有头 + q1 + a1
        assert [entry.id for entry in forked.get_entries()] == ["e0000001", "e0000002"]
        assert roles_of(forked) == ["user", "assistant"]
        # 原会话原样：文件行数不变，叶子不变
        assert len(Path(original_file).read_text(encoding="utf-8").splitlines()) == 5
        assert manager.leaf_id == "e0000004"
        assert manager.get_session_file() == original_file


def test_fork_in_memory_has_no_parent_pointer() -> None:
    manager = make_manager()
    append_exchange(manager, "q1", "a1")
    forked = manager.fork("e0000001")
    assert forked.is_persisted() is False
    assert forked.get_session_file() is None
    header = forked.get_header()
    assert header is not None
    assert header.parent_session is None


def test_clone_copies_active_branch_and_empty_clone_raises() -> None:
    manager = make_manager()
    append_exchange(manager, "q1", "a1")
    cloned = manager.clone()
    assert [entry.id for entry in cloned.get_entries()] == [
        entry.id for entry in manager.get_entries()
    ]

    empty = make_manager()
    with pytest.raises(ValueError):
        empty.clone()


def test_fork_rechains_label_entries() -> None:
    manager = make_manager()
    append_exchange(manager, "q1", "a1")
    q2, _a2 = append_exchange(manager, "q2", "a2")
    manager.append_label(q2, "checkpoint-1")
    forked = manager.fork("e0000004")  # a2
    # label 被摘出重挂链尾，仍指向同一目标
    assert forked.get_label(q2) == "checkpoint-1"
    ids = [entry.id for entry in forked.get_entries()]
    assert len(ids) == 5  # q1 a1 q2 a2 label
    label_entry = forked.get_entry(ids[-1])
    assert isinstance(label_entry, LabelEntry)
    assert label_entry.target_id == q2


# ------------------------------------------------------------------ label


def test_labels_set_clear_and_survive_reload() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "s.jsonl")
        manager = SessionManager.open(
            path, clock=FakeClock(now=MS_0), entry_id_factory=counter_ids()
        )
        q1, _a1 = append_exchange(manager, "q1", "a1")
        manager.append_label(q1, "checkpoint")
        assert manager.get_label(q1) == "checkpoint"

        manager.release_lock()
        resumed = SessionManager.open(path, entry_id_factory=counter_ids())
        assert resumed.get_label(q1) == "checkpoint"

        resumed.append_label(q1, None)
        assert resumed.get_label(q1) is None


# ------------------------------------------------------------------ 树


def test_get_tree_children_sorted_by_timestamp() -> None:
    manager = make_manager()
    q1, a1 = append_exchange(manager, "q1", "a1")
    branch_late = manager.append_message(user_msg("branch late"))
    manager.move_to(q1)
    branch_early = manager.append_message(user_msg("branch early"))

    tree = manager.get_tree()
    assert len(tree) == 1  # 单根 q1
    root = tree[0]
    # q1 的孩子按时间戳升序：a1 在前，branch early 在后
    assert [child.entry.id for child in root.children] == [a1, branch_early]
    # a1 的孩子是被放弃的 branch late
    assert [child.entry.id for child in root.children[0].children] == [branch_late]


# ------------------------------------------------------------------ 迁移


def write_lines(path: str, entries: list[dict]) -> None:
    Path(path).write_text(
        "\n".join(json.dumps(entry, ensure_ascii=False) for entry in entries) + "\n",
        encoding="utf-8",
    )


def test_v1_file_is_migrated_to_v3_in_memory_and_on_disk() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "v1.jsonl")
        write_lines(
            path,
            [
                {
                    "type": "session",
                    "id": "old-sess",
                    "timestamp": "2025-01-01T00:00:00.000Z",
                    "cwd": "/proj",
                },
                {
                    "type": "message",
                    "timestamp": "2025-01-01T00:00:01.000Z",
                    "message": {"role": "user", "content": "hi", "timestamp": 1},
                },
                {
                    "type": "compaction",
                    "timestamp": "2025-01-01T00:00:02.000Z",
                    "summary": "old compaction",
                    "firstKeptEntryIndex": 1,
                    "tokensBefore": 10,
                },
            ],
        )
        manager = SessionManager.open(path, entry_id_factory=counter_ids())
        header = manager.get_header()
        assert header is not None
        assert header.version == 3
        entries = manager.get_entries()
        assert entries[0].parent_id is None
        assert entries[1].parent_id == entries[0].id
        compaction_entry = entries[1]
        assert isinstance(compaction_entry, CompactionEntry)
        assert compaction_entry.first_kept_entry_id == entries[0].id  # 由 firstKeptEntryIndex 换算
        # 磁盘文件被升级重写
        upgraded = [
            json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()
        ]
        assert upgraded[0]["version"] == 3
        assert all("id" in entry for entry in upgraded[1:])


def test_v2_hook_message_role_is_renamed_to_custom() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "v2.jsonl")
        write_lines(
            path,
            [
                {
                    "type": "session",
                    "version": 2,
                    "id": "v2-sess",
                    "timestamp": "2025-01-01T00:00:00.000Z",
                    "cwd": "/proj",
                },
                {
                    "type": "message",
                    "id": "aaaaaaaa",
                    "parentId": None,
                    "timestamp": "2025-01-01T00:00:01.000Z",
                    "message": {"role": "hookMessage", "content": "from a hook", "timestamp": 1},
                },
            ],
        )
        manager = SessionManager.open(path, entry_id_factory=counter_ids())
        entry = manager.get_entries()[0]
        assert isinstance(entry, SessionMessageEntry)
        assert isinstance(entry.message, CustomMessage)
        assert entry.message.content == "from a hook"


# ------------------------------------------------------------------ in_memory


def test_in_memory_adopts_typed_entries_verbatim() -> None:
    source = make_manager()
    append_exchange(source, "q1", "a1")
    entries = source.get_entries()
    restored = SessionManager.in_memory("/proj", entries=entries, entry_id_factory=counter_ids())
    assert restored.get_entries() == entries
    appended = restored.append_message(user_msg("continued"))
    parent = restored.get_entry(appended)
    assert parent is not None
    assert parent.parent_id == entries[-1].id  # 从已加载的叶子继续追加


def test_in_memory_never_mints_a_colliding_id() -> None:
    source = make_manager()
    for index in range(30):
        source.append_message(user_msg(f"m{index}"))
    restored = SessionManager.in_memory(
        "/proj", entries=source.get_entries(), entry_id_factory=lambda: "aaaaaaaa"
    )
    appended = restored.append_message(user_msg("continued"))
    assert appended not in {entry.id for entry in source.get_entries()}


def test_in_memory_with_headerless_entries_builds_a_header() -> None:
    body = [
        {
            "type": "message",
            "id": "aaaaaaaa",
            "parentId": None,
            "timestamp": "2026-01-01T00:00:01.000Z",
            "message": {"role": "user", "content": "hi", "timestamp": 1},
        },
    ]
    restored = SessionManager.in_memory("/proj", session_id="imported", entries=body)
    header = restored.get_header()
    assert header is not None
    assert header.id == "imported"
    assert header.cwd == "/proj"
    assert restored.get_session_id() == "imported"


def test_in_memory_stays_off_the_filesystem() -> None:
    manager = make_manager()
    manager.append_message(user_msg("hello"))
    assert manager.get_session_file() is None
    assert manager.is_persisted() is False


def test_in_memory_takes_identity_from_header_among_entries() -> None:
    source = make_manager()
    append_exchange(source, "q1", "a1")
    body = [entry_to_wire(entry) for entry in source.get_entries()]
    header = {
        "type": "session",
        "version": 3,
        "id": "stored",
        "timestamp": "2026-01-01T00:00:00.000Z",
        "cwd": "/stored",
    }
    restored = SessionManager.in_memory("/proj", session_id="ignored", entries=[header, *body])
    assert restored.get_session_id() == "stored"
    restored_header = restored.get_header()
    assert restored_header is not None
    assert restored_header.cwd == "/stored"


# ------------------------------------------------------------------ 其它


def test_session_name_round_trip_and_clear() -> None:
    manager = make_manager()
    manager.append_session_info("重构会话")
    assert manager.get_session_name() == "重构会话"
    manager.append_session_info("  ")
    assert manager.get_session_name() is None


def test_custom_message_entry_joins_context() -> None:
    manager = make_manager()
    manager.append_message(user_msg("q1"))
    manager.append_custom_message("my-ext", "injected context", display=True)
    context = manager.build_context()
    last = context.messages[-1]
    assert isinstance(last, CustomMessage)
    assert last.custom_type == "my-ext"


def test_usage_entry_does_not_join_context() -> None:
    manager = make_manager()
    manager.append_message(user_msg("q1"))
    manager.append_usage(
        "cache_warm", "deepseek", "deepseek-chat", Usage(input=0, output=0, total_tokens=99)
    )
    assert roles_of(manager) == ["user"]
    assert manager.get_entry_count() == 2


def test_unknown_entry_type_loaded_from_file_keeps_tree_intact() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "s.jsonl")
        manager = SessionManager.open(
            path, clock=FakeClock(now=MS_0), entry_id_factory=counter_ids()
        )
        append_exchange(manager, "q1", "a1")
        session_file = manager.get_session_file()
        assert session_file is not None
        lines = Path(session_file).read_text(encoding="utf-8").splitlines()
        future_entry = {
            "type": "futureFeature",
            "id": "f1f2f3f4",
            "parentId": "e0000002",
            "timestamp": "2026-01-01T00:00:09.000Z",
            "payload": {"x": 1},
        }
        Path(session_file).write_text(
            "\n".join([*lines, json.dumps(future_entry)]) + "\n", encoding="utf-8"
        )

        manager.release_lock()
        resumed = SessionManager.open(session_file, entry_id_factory=counter_ids())
        assert resumed.get_entry_count() == 3
        assert resumed.leaf_id == "f1f2f3f4"
        assert roles_of(resumed) == ["user", "assistant"]
        appended = resumed.append_message(user_msg("after future entry"))
        parent = resumed.get_entry(appended)
        assert parent is not None
        assert parent.parent_id == "f1f2f3f4"  # 未知条目仍是合法挂载点


def test_default_session_dir_encodes_cwd() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        agent_dir = os.path.join(tmp, "agent")
        session_dir = default_session_dir("/Users/some one/my:proj", agent_dir)
        assert os.path.basename(session_dir) == "--Users-some one-my-proj--"
        assert os.path.isdir(session_dir)


def test_session_id_validation() -> None:
    assert_valid_session_id("abc-123_XY.9")
    with pytest.raises(ValueError):
        assert_valid_session_id("has space")
    with pytest.raises(ValueError):
        assert_valid_session_id("")
    with pytest.raises(ValueError):
        assert_valid_session_id("-starts-with-dash")


def test_append_summary_roles_as_messages_is_rejected() -> None:
    from braid_coding_agent.session.entries import BranchSummaryMessage, CompactionSummaryMessage

    manager = make_manager()
    with pytest.raises(ValueError):
        manager.append_message(CompactionSummaryMessage(summary="s", tokens_before=1, timestamp=0))
    with pytest.raises(ValueError):
        manager.append_message(BranchSummaryMessage(summary="s", from_id="x", timestamp=0))
