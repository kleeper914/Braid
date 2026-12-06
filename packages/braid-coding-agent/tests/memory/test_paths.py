"""项目身份：仓库子目录与不同项目之间的隔离。"""

from __future__ import annotations

from pathlib import Path

import pytest

from braid_coding_agent.memory import resolve_project_root


def test_git_root_wins_for_nested_directories(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    nested = root / "packages" / "app"
    nested.mkdir(parents=True)
    (root / ".git").mkdir()

    assert resolve_project_root(nested) == root


def test_manifest_marker_is_used_without_git(tmp_path: Path) -> None:
    root = tmp_path / "project"
    nested = root / "src" / "feature"
    nested.mkdir(parents=True)
    (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")

    assert resolve_project_root(nested) == root


def test_directories_without_markers_stay_separate(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()

    assert resolve_project_root(first) == first
    assert resolve_project_root(second) == second


def test_home_braid_directory_is_not_a_project_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    nested = home / "notes"
    nested.mkdir(parents=True)
    (home / ".braid").mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    assert resolve_project_root(nested) == nested
