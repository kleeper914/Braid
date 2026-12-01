"""项目信息缓存：根目录识别、指纹失效与损坏条目容错。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import cast

import pytest

from braid_ai.types import JsonValue
from braid_coding_agent.startup.project import ProjectCache, ProjectInfo, project_fingerprint


def test_scan_finds_project_root_and_kind(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    package = project / "pkg"
    package.mkdir(parents=True)
    (project / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")

    info = _scan(tmp_path, package)

    assert info.root == str(project.resolve())
    assert info.kind == "python"
    assert info.cwd == str(package.resolve())


def test_cache_hit_survives_until_fingerprint_changes(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    marker = project / "package.json"
    marker.write_text("{}", encoding="utf-8")
    cache = ProjectCache(tmp_path / "agent")

    first = _scan(tmp_path, project, cache=cache)
    assert cache.load(str(project.resolve())) == first

    # 修改时间与大小都变化，指纹随之失效。
    marker.write_text('{"name": "demo"}', encoding="utf-8")
    os.utime(marker, ns=(marker.stat().st_atime_ns, marker.stat().st_mtime_ns + 1_000_000))
    assert cache.load(str(project.resolve())) is None


def test_scan_returns_cached_info_without_rewriting_the_cache(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    (project / "Cargo.toml").write_text("[package]\nname = 'demo'\n", encoding="utf-8")
    cache = ProjectCache(tmp_path / "agent")

    first = _scan(tmp_path, project, cache=cache)
    cache_path = tmp_path / "agent" / "project_cache.json"
    before = cache_path.stat().st_mtime_ns

    second = _scan(tmp_path, project, cache=cache)

    assert second == first
    assert cache_path.stat().st_mtime_ns == before


def test_fingerprint_changes_when_a_parent_marker_changes(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    package = project / "pkg"
    package.mkdir(parents=True)
    marker = project / "pyproject.toml"
    marker.write_text("", encoding="utf-8")

    before = project_fingerprint(package)
    marker.write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    after = project_fingerprint(package)

    assert before != after
    assert "pyproject.toml" in after


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"cwd": 1, "root": "/tmp", "kind": "python"},
        {"cwd": "/tmp", "root": "/tmp", "kind": "python", "git_branch": 2},
    ],
)
def test_from_wire_rejects_malformed_payloads(payload: object) -> None:
    assert ProjectInfo.from_wire(cast("JsonValue", payload)) is None


def _scan(base: Path, cwd: Path, *, cache: ProjectCache | None = None) -> ProjectInfo:
    target = cache if cache is not None else ProjectCache(base / "agent")
    return asyncio.run(target.scan(str(cwd)))
