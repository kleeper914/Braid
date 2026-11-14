"""额外指令文件：相对路径、绝对路径、glob、排序去重与失败关闭。

``instructions`` 是人在配置里显式写下的清单，与自动发现的 ``AGENTS.md`` 不同：
路径写错、文件不是 UTF-8 都要在装配阶段报错，让模型带着半份规则去跑更贵。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from braid_coding_agent.prompt.context_files import (
    InstructionFileError,
    load_instruction_files,
)


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_relative_pattern_is_resolved_against_cwd(tmp_path: Path) -> None:
    write(tmp_path / "docs" / "guide.md", "文档规则")

    files = load_instruction_files(tmp_path, ["docs/guide.md"])

    assert [item.content for item in files] == ["文档规则"]
    assert files[0].path == str((tmp_path / "docs" / "guide.md").resolve())
    assert files[0].kind == "instructions"


def test_absolute_pattern_is_accepted(tmp_path: Path) -> None:
    target = write(tmp_path / "CONTRIBUTING.md", "贡献规则")

    files = load_instruction_files(tmp_path, [str(target)])

    assert [item.content for item in files] == ["贡献规则"]


def test_home_expansion_is_supported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    write(home / "rules.md", "个人规则")
    monkeypatch.setenv("HOME", str(home))

    files = load_instruction_files(tmp_path, ["~/rules.md"])

    assert [item.content for item in files] == ["个人规则"]


def test_glob_hits_are_sorted_by_path_and_deduplicated(tmp_path: Path) -> None:
    write(tmp_path / "packages" / "b" / "AGENTS.md", "B 包")
    write(tmp_path / "packages" / "a" / "AGENTS.md", "A 包")

    files = load_instruction_files(
        tmp_path,
        ["packages/*/AGENTS.md", "packages/a/AGENTS.md", "packages/*/AGENTS.md"],
    )

    assert [item.content for item in files] == ["A 包", "B 包"]
    assert [item.path for item in files] == [
        str((tmp_path / "packages" / "a" / "AGENTS.md").resolve()),
        str((tmp_path / "packages" / "b" / "AGENTS.md").resolve()),
    ]


def test_glob_without_matches_yields_no_files(tmp_path: Path) -> None:
    assert load_instruction_files(tmp_path, ["packages/*/RULES.md"]) == []


def test_literal_missing_file_fails_at_load_time(tmp_path: Path) -> None:
    with pytest.raises(InstructionFileError, match="不存在"):
        load_instruction_files(tmp_path, ["CONTRIBUTING.md"])


def test_non_utf8_file_fails_at_load_time(tmp_path: Path) -> None:
    target = tmp_path / "broken.md"
    target.write_bytes(b"\xff\xfe\x00bad")

    with pytest.raises(InstructionFileError, match="无法读取"):
        load_instruction_files(tmp_path, [str(target)])


def test_literal_directory_is_rejected(tmp_path: Path) -> None:
    """显式写进配置的路径指向目录时报错：静默跳过等于少读一份规则。"""
    (tmp_path / "docs").mkdir()
    write(tmp_path / "docs" / "guide.md", "文档规则")

    with pytest.raises(InstructionFileError, match="不是文件"):
        load_instruction_files(tmp_path, ["docs"])


def test_bom_is_stripped_and_kind_is_marked(tmp_path: Path) -> None:
    write(tmp_path / "rules.md", "\ufeff规则")

    files = load_instruction_files(tmp_path, ["rules.md"])

    assert files[0].content == "规则"
    assert files[0].kind == "instructions"
    assert files[0].truncated is False
