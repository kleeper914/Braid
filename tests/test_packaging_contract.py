from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]

PACKAGES = (
    "braid-ai",
    "braid-agent",
    "braid-coding-agent",
    "braid-mcp",
    "braid-tui",
)

MODULE_NAMES = {
    "braid-ai": "braid_ai",
    "braid-agent": "braid_agent",
    "braid-coding-agent": "braid_coding_agent",
    "braid-mcp": "braid_mcp",
    "braid-tui": "braid_tui",
}

INTERNAL_DEPENDENCIES = {
    "braid-agent": ("braid-ai",),
    "braid-mcp": ("braid-ai",),
    "braid-coding-agent": ("braid-ai", "braid-agent", "braid-mcp"),
}

VERSION_PATTERN = re.compile(r'^__version__(?::\s*Final\[str\])?\s*=\s*"([^"]+)"', re.MULTILINE)


def _pyproject(package: str) -> dict[str, Any]:
    path = ROOT / "packages" / package / "pyproject.toml"
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _declared_version(package: str) -> str:
    version = _pyproject(package)["project"]["version"]
    assert isinstance(version, str), f"{package} 的 project.version 不是字符串"
    return version


def _module_version(package: str) -> str:
    module = MODULE_NAMES[package]
    path = ROOT / "packages" / package / "src" / module / "__init__.py"
    match = VERSION_PATTERN.search(path.read_text(encoding="utf-8"))
    assert match is not None, f"{package} 的 __init__.py 缺少 __version__ 定义"
    return match.group(1)


@pytest.mark.parametrize("package", PACKAGES)
def test_pyproject_version_matches_module_version(package: str) -> None:
    declared = _declared_version(package)
    actual = _module_version(package)
    assert declared == actual, f"{package}: pyproject 写 {declared}，__init__ 写 {actual}"


def test_all_packages_share_one_version() -> None:
    versions = {package: _declared_version(package) for package in PACKAGES}
    assert len(set(versions.values())) == 1, f"五个包版本不一致: {versions}"


def _internal_dependency_spec(package: str, dependency: str) -> str:
    dependencies = _pyproject(package)["project"]["dependencies"]
    assert isinstance(dependencies, list), f"{package} 的 dependencies 不是列表"
    for spec in dependencies:
        assert isinstance(spec, str)
        name = re.split(r"[<>=!~]", spec, maxsplit=1)[0]
        if name == dependency:
            return spec
    raise AssertionError(f"{package} 未声明对 {dependency} 的依赖")


@pytest.mark.parametrize(
    ("package", "dependency"),
    [
        (package, dependency)
        for package, dependencies in INTERNAL_DEPENDENCIES.items()
        for dependency in dependencies
    ],
)
def test_internal_dependency_has_version_range(package: str, dependency: str) -> None:
    spec = _internal_dependency_spec(package, dependency)
    assert spec == f"{dependency}>=0.1.0,<0.2", (
        f"{package} 对 {dependency} 的依赖缺少同版本区间约束: {spec}"
    )


@pytest.mark.parametrize("package", PACKAGES)
def test_package_declares_license_file(package: str) -> None:
    project = _pyproject(package)["project"]
    assert project.get("license") == "MIT", f"{package} 未声明 MIT 许可证"
    assert project.get("license-files") == ["LICENSE"], f"{package} 未声明 license-files"
    license_path = ROOT / "packages" / package / "LICENSE"
    assert license_path.is_file(), f"{package} 缺少 LICENSE 副本"


def test_root_declares_cli_entry_point() -> None:
    scripts = _pyproject("braid-coding-agent")["project"].get("scripts", {})
    assert scripts.get("braid") == "braid_coding_agent.cli:main"
