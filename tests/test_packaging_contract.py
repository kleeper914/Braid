from __future__ import annotations

import re
import shutil
import subprocess
import tarfile
import tomllib
import zipfile
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
MAKEFILE = ROOT / "Makefile"

PACKAGES = (
    "braid-ai",
    "braid-agent",
    "braid-coding-agent",
    "braid-durable",
    "braid-mcp",
    "braid-tui",
)

MODULE_NAMES = {
    "braid-ai": "braid_ai",
    "braid-agent": "braid_agent",
    "braid-coding-agent": "braid_coding_agent",
    "braid-durable": "braid_durable",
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
    assert len(set(versions.values())) == 1, f"六个包版本不一致: {versions}"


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
    assert spec == f"{dependency}>=0.1.1,<0.2", (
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


def test_smoke_installs_locked_dependencies_without_offline_cache() -> None:
    text = MAKEFILE.read_text(encoding="utf-8")
    assert "uv export --frozen --no-dev --no-emit-workspace" in text
    assert "uv pip install --python .scratch/smoke-venv/bin/python --offline" not in text


#: 构建产物里不允许出现的路径片段：测试缓存、字节码、仓库里的临时目录与系统垃圾文件。
FORBIDDEN_FRAGMENTS = (
    "__pycache__",
    ".pyc",
    ".pytest_cache",
    ".DS_Store",
    ".scratch",
    "/tests/",
    "tests/",
    ".coverage",
)


@pytest.fixture(scope="module")
def artifacts(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """离线构建六个包，产物放临时目录。

    ``uv build`` 只读工作区与本地缓存，不访问索引；每次跑测试都重新构建，才能保证
    检查的是当前源码打出来的产物，而不是上一次留下的 ``dist/``。
    """
    uv = shutil.which("uv")
    assert uv is not None, "测试需要 uv 在 PATH 上（仓库的验证流程通过 uv 运行）"
    out = tmp_path_factory.mktemp("artifacts")
    completed = subprocess.run(
        [uv, "build", "--all", "--out-dir", str(out), "--offline"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=300.0,
    )
    assert completed.returncode == 0, completed.stderr
    return out


def test_build_produces_six_wheels_and_six_sdists(artifacts: Path) -> None:
    wheels = sorted(path.name for path in artifacts.glob("*.whl"))
    sdists = sorted(path.name for path in artifacts.glob("*.tar.gz"))
    assert len(wheels) == len(PACKAGES), wheels
    assert len(sdists) == len(PACKAGES), sdists


@pytest.mark.parametrize("package", PACKAGES)
def test_wheel_carries_no_caches_or_tests(package: str, artifacts: Path) -> None:
    module = MODULE_NAMES[package]
    wheel = next(artifacts.glob(f"{module}-*.whl"))

    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()

    offenders = [
        name for name in names if any(fragment in f"/{name}" for fragment in FORBIDDEN_FRAGMENTS)
    ]
    assert offenders == [], f"{wheel.name} 里混进了缓存或测试文件: {offenders}"
    assert any(name.endswith(".dist-info/licenses/LICENSE") for name in names), (
        f"{wheel.name} 没有带许可证"
    )


@pytest.mark.parametrize("package", PACKAGES)
def test_sdist_carries_no_caches_or_tests(package: str, artifacts: Path) -> None:
    module = MODULE_NAMES[package]
    sdist = next(artifacts.glob(f"{module}-*.tar.gz"))

    with tarfile.open(sdist) as archive:
        names = archive.getnames()

    offenders = [
        name for name in names if any(fragment in f"/{name}" for fragment in FORBIDDEN_FRAGMENTS)
    ]
    assert offenders == [], f"{sdist.name} 里混进了缓存或测试文件: {offenders}"
    assert any(name.endswith("/pyproject.toml") for name in names), (
        f"{sdist.name} 缺少 pyproject.toml"
    )
    assert any(name.endswith(f"src/{module}/__init__.py") for name in names), (
        f"{sdist.name} 缺少包源码"
    )


def test_cli_wheel_declares_the_runtime_dependencies(artifacts: Path) -> None:
    """``braid upgrade`` 依赖 ``packaging``；漏了它装机后第一次升级就会 ImportError。"""
    wheel = next(artifacts.glob("braid_coding_agent-*.whl"))

    with zipfile.ZipFile(wheel) as archive:
        metadata = next(name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
        text = archive.read(metadata).decode("utf-8")

    requirements = [line for line in text.splitlines() if line.startswith("Requires-Dist: ")]
    assert any(re.match(r"Requires-Dist: packaging[<>=]", line) for line in requirements), (
        requirements
    )
