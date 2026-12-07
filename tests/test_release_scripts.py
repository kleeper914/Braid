"""发布辅助脚本的进程级契约。"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION_CHECK = ROOT / "scripts" / "check_release_version.py"
CHECKSUMS = ROOT / "scripts" / "generate_checksums.py"
PACKAGES = (
    "braid-ai",
    "braid-agent",
    "braid-coding-agent",
    "braid-durable",
    "braid-mcp",
    "braid-tui",
)


def run_script(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        timeout=30.0,
    )


def make_root(path: Path, version: str = "1.2.3") -> Path:
    for package in PACKAGES:
        directory = path / "packages" / package
        directory.mkdir(parents=True)
        (directory / "pyproject.toml").write_text(
            f'[project]\nname = "{package}"\nversion = "{version}"\n',
            encoding="utf-8",
        )
        module = path / "packages" / package / "src" / package.replace("-", "_")
        module.mkdir(parents=True)
        (module / "__init__.py").write_text(
            f'__version__: str = "{version}"\n',
            encoding="utf-8",
        )
    return path


def make_dist(path: Path, version: str = "1.2.3") -> Path:
    path.mkdir()
    for package in PACKAGES:
        stem = package.replace("-", "_")
        (path / f"{stem}-{version}-py3-none-any.whl").write_bytes(b"wheel")
        (path / f"{stem}-{version}.tar.gz").write_bytes(b"sdist")
    return path


def test_version_check_accepts_matching_tag_and_artifacts(tmp_path: Path) -> None:
    root = make_root(tmp_path / "repo")
    dist = make_dist(tmp_path / "dist")

    result = run_script(
        VERSION_CHECK,
        "--root",
        str(root),
        "--tag",
        "v1.2.3",
        "--dist",
        str(dist),
    )

    assert result.returncode == 0, result.stderr
    assert "版本一致：1.2.3" in result.stdout


def test_version_check_rejects_a_mismatched_tag(tmp_path: Path) -> None:
    root = make_root(tmp_path / "repo")

    result = run_script(VERSION_CHECK, "--root", str(root), "--tag", "v1.2.4")

    assert result.returncode == 1
    assert "Git 标签 v1.2.4 与包版本不一致" in result.stderr


def test_version_check_rejects_a_mismatched_module_version(tmp_path: Path) -> None:
    root = make_root(tmp_path / "repo")
    module = root / "packages" / "braid-ai" / "src" / "braid_ai" / "__init__.py"
    module.write_text('__version__ = "1.2.4"\n', encoding="utf-8")

    result = run_script(VERSION_CHECK, "--root", str(root))

    assert result.returncode == 1
    assert "模块 __version__ 与包版本不一致" in result.stderr


def test_checksums_cover_artifacts_and_extra_assets(tmp_path: Path) -> None:
    dist = make_dist(tmp_path / "dist")
    script = tmp_path / "install.sh"
    script.write_text("#!/bin/sh\n", encoding="utf-8")

    result = run_script(CHECKSUMS, str(dist), "--extra", str(script))

    assert result.returncode == 0, result.stderr
    lines = (dist / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 13
    assert lines[-1] == f"{hashlib.sha256(script.read_bytes()).hexdigest()}  install.sh"
