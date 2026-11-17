"""项目上下文快照：合并顺序、共享预算、内容哈希与 ``/context`` 的呈现数据。

这些用例全部在真实目录树里改文件。哈希刷新的契约是"磁盘变了，下一次 prompt
之前能看出来"，用 mock 的 mtime 只能证明函数被调用过。
"""

from __future__ import annotations

from pathlib import Path

from braid_ai import FakeClock
from braid_coding_agent.prompt.context_files import DEFAULT_MAX_TOTAL_CHARS
from braid_coding_agent.prompt.project_context import ProjectContext

T0 = 1_760_000_000_000


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def context(
    cwd: Path,
    *,
    agent_dir: Path | None = None,
    instructions: tuple[str, ...] = (),
    project_files: bool = True,
    extra_instructions: bool = True,
    max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
) -> ProjectContext:
    return ProjectContext(
        cwd=str(cwd),
        agent_dir=str(agent_dir) if agent_dir is not None else None,
        instructions=instructions,
        project_files=project_files,
        extra_instructions=extra_instructions,
        max_total_chars=max_total_chars,
        clock=FakeClock(now=T0, monotonic=0),
    )


def test_order_is_global_then_outer_then_inner_then_instructions(tmp_path: Path) -> None:
    braid_home = tmp_path / "home" / ".braid"
    agent_dir = braid_home / "agent"
    repo = tmp_path / "repo"
    package = repo / "packages" / "app"
    write(braid_home / "AGENTS.md", "全局")
    write(repo / "AGENTS.md", "仓库")
    write(package / "AGENTS.md", "包")
    write(package / "CONTRIBUTING.md", "贡献")

    files = context(package, agent_dir=agent_dir, instructions=("CONTRIBUTING.md",)).files

    assert [item.content for item in files] == ["全局", "仓库", "包", "贡献"]
    assert [item.kind for item in files] == ["global", "project", "project", "instructions"]


def test_instruction_path_that_duplicates_an_agents_md_is_skipped(tmp_path: Path) -> None:
    write(tmp_path / "AGENTS.md", "项目规则")

    files = context(tmp_path, instructions=("AGENTS.md", "AGENTS.md")).files

    assert [item.content for item in files] == ["项目规则"]
    assert len(files) == 1


def test_budget_is_shared_by_all_sources(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    write(repo / "AGENTS.md", "R" * 100)
    write(repo / "CONTRIBUTING.md", "C" * 100)

    files = context(repo, instructions=("CONTRIBUTING.md",), max_total_chars=130).files

    assert [item.kind for item in files] == ["project", "instructions"]
    assert files[0].truncated is True
    assert files[0].original_chars == 100
    assert "truncated 70 characters" in files[0].content
    assert files[1].content == "C" * 100
    assert files[1].truncated is False


def test_refresh_detects_an_edited_file(tmp_path: Path) -> None:
    rules = write(tmp_path / "AGENTS.md", "旧规则")
    subject = context(tmp_path)
    assert subject.snapshot.changed_at_ms is None

    rules.write_text("新规则", encoding="utf-8")

    assert subject.refresh() is True
    assert [item.content for item in subject.files] == ["新规则"]
    assert subject.snapshot.changed_at_ms == T0
    assert subject.refresh() is False


def test_refresh_detects_a_newly_created_file(tmp_path: Path) -> None:
    subject = context(tmp_path)
    assert subject.files == ()

    write(tmp_path / "AGENTS.md", "刚写的规则")

    assert subject.refresh() is True
    assert [item.content for item in subject.files] == ["刚写的规则"]


def test_refresh_detects_a_deleted_file(tmp_path: Path) -> None:
    rules = write(tmp_path / "AGENTS.md", "将被删除的规则")
    subject = context(tmp_path)

    rules.unlink()

    assert subject.refresh() is True
    assert subject.files == ()


def test_edit_beyond_the_truncation_point_still_changes_the_digest(tmp_path: Path) -> None:
    """哈希按原文算：被预算裁掉的部分发生变化，也必须刷新。"""
    rules = write(tmp_path / "AGENTS.md", "A" * 100)
    subject = context(tmp_path, max_total_chars=20)

    rules.write_text("A" * 99 + "B", encoding="utf-8")

    assert subject.refresh() is True


def test_disabled_sources_do_not_read_disk(tmp_path: Path) -> None:
    write(tmp_path / "AGENTS.md", "项目规则")
    write(tmp_path / "extra.md", "额外规则")

    subject = context(
        tmp_path,
        instructions=("extra.md",),
        project_files=False,
        extra_instructions=False,
    )

    assert subject.files == ()
    assert subject.refresh() is False
    assert "关" in "\n".join(subject.status_lines())


def test_no_instructions_switch_keeps_project_files(tmp_path: Path) -> None:
    write(tmp_path / "AGENTS.md", "项目规则")
    write(tmp_path / "extra.md", "额外规则")

    subject = context(tmp_path, instructions=("extra.md",), extra_instructions=False)

    assert [item.content for item in subject.files] == ["项目规则"]


def test_status_lines_show_chars_truncation_and_change_time(tmp_path: Path) -> None:
    write(tmp_path / "AGENTS.md", "A" * 200)
    subject = context(tmp_path, max_total_chars=40)
    before = "\n".join(subject.status_lines())
    assert "未变化" in before

    (tmp_path / "AGENTS.md").write_text("B" * 200, encoding="utf-8")
    assert subject.refresh() is True

    after = subject.status_lines()
    joined = "\n".join(after)
    assert "1 个文件" in joined
    assert "字符" in joined
    assert "已截断" in joined
    assert "原文 200 字符" in joined
    assert "最近变化" in joined
    assert "未变化" not in joined
