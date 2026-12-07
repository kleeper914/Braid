"""检查发布标签、六个包的版本、模块版本与构建产物是否一致。"""

from __future__ import annotations

import argparse
import ast
import sys
import tomllib
from pathlib import Path

PACKAGES = (
    "braid-ai",
    "braid-agent",
    "braid-coding-agent",
    "braid-durable",
    "braid-mcp",
    "braid-tui",
)


def package_versions(root: Path) -> dict[str, str]:
    """读取六个成员包的 ``project.version``。"""
    versions: dict[str, str] = {}
    for package in PACKAGES:
        path = root / "packages" / package / "pyproject.toml"
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        version = data["project"]["version"]
        if not isinstance(version, str):
            raise ValueError(f"{path} 的 project.version 不是字符串")
        versions[package] = version
    return versions


def module_versions(root: Path) -> dict[str, str]:
    """读取六个成员包模块里的 ``__version__``。"""
    versions: dict[str, str] = {}
    for package in PACKAGES:
        module = package.replace("-", "_")
        path = root / "packages" / package / "src" / module / "__init__.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        version = _assigned_version(tree)
        if version is None:
            raise ValueError(f"{path} 中没有字符串常量 __version__")
        versions[package] = version
    return versions


def _assigned_version(tree: ast.Module) -> str | None:
    """从模块 AST 中取出 ``__version__`` 的字符串常量。"""
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
            value = node.value
        else:
            continue
        if value is None:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id == "__version__":
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    return value.value
                return None
    return None


def check_tag(tag: str, version: str) -> None:
    """要求发布标签严格等于 ``v<version>``。"""
    expected = f"v{version}"
    if tag != expected:
        raise ValueError(f"Git 标签 {tag} 与包版本不一致，期望 {expected}")


def check_dist(dist: Path, version: str) -> None:
    """要求六个包在 ``dist/`` 中各有一份当前版本的 wheel 与 sdist。"""
    for package in PACKAGES:
        stem = package.replace("-", "_")
        wheel_pattern = f"{stem}-{version}-*.whl"
        sdist = dist / f"{stem}-{version}.tar.gz"
        wheels = sorted(dist.glob(wheel_pattern))
        if len(wheels) != 1:
            raise ValueError(f"{dist} 中 {wheel_pattern} 应恰好有一份，实际 {len(wheels)} 份")
        if not sdist.is_file():
            raise ValueError(f"{dist} 中缺少 {sdist.name}")


def main(argv: list[str] | None = None) -> int:
    """执行版本检查，返回进程退出码。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--tag")
    parser.add_argument("--dist", type=Path)
    args = parser.parse_args(argv)

    versions = package_versions(args.root)
    unique = set(versions.values())
    if len(unique) != 1:
        print(f"六个包的版本不一致：{versions}", file=sys.stderr)
        return 1

    version = unique.pop()
    try:
        modules = module_versions(args.root)
        mismatched = {name: value for name, value in modules.items() if value != version}
        if mismatched:
            raise ValueError(f"模块 __version__ 与包版本不一致：{mismatched}")
        if args.tag:
            check_tag(args.tag, version)
        if args.dist is not None:
            check_dist(args.dist, version)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1

    print(f"版本一致：{version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
