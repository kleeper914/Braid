"""S33 追溯信息检查：上游基线与知识图谱都不允许悄悄过期。

```bash
uv run pytest tests/test_provenance.py -q
```

四条断言各管一件事：

1. `source-baseline.md` 记录的参考 commit 是完整的 40 位 SHA。
2. 同一份文件记录的 `packages` 子树哈希格式正确（复核要上游仓库，见该文件 §3）。
3. §2 的指纹表与本地 `pi/packages` 逐包一致；`pi/` 不在版本控制里，快照缺失时跳过。
4. `graphify-out/graph.json` 不比任何源码文件旧；图谱没在本机构建过时跳过。

第 3、4 条会在"改了代码却没同步文档或索引"的时候变红，这正是它们存在的理由。
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASELINE = PROJECT_ROOT / "docs" / "learning" / "source-baseline.md"
SNAPSHOT = PROJECT_ROOT / "pi" / "packages"
GRAPH = PROJECT_ROOT / "graphify-out" / "graph.json"

COMMIT_ROW = re.compile(r"^\| 参考 commit \| `([0-9a-f]{40})` \|$", re.MULTILINE)
TREE_ROW = re.compile(r"^\| `packages` 子树哈希 \| `([0-9a-f]{40})` \|$", re.MULTILINE)
FINGERPRINT_ROW = re.compile(r"^\| (\w[\w-]*) \| ([\d,]+) \| ([\d,]+) \|$", re.MULTILINE)
TOTAL_ROW = re.compile(
    r"^\| \*\*合计\*\* \| \*\*([\d,]+)\*\* \| \*\*([\d,]+)\*\* \|$",
    re.MULTILINE,
)

#: 知识图谱扫描源码时跳过的目录，与 graphify 的 `scan_code_files` 保持一致。
SKIP_DIR_NAMES = {
    "node_modules",
    "graphify-out",
    "__pycache__",
    "dist",
    "build",
    "target",
    "site-packages",
}

#: 本仓库会出现的源码后缀：Python 后端、`pi/` 下的 TypeScript、少量 shell 脚本。
CODE_SUFFIXES = {".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".sh", ".bash"}


@pytest.fixture()
def snapshot() -> Path:
    if not SNAPSHOT.is_dir():
        pytest.skip("本地没有 pi/packages：上游快照不在版本控制里")
    return SNAPSHOT


def read_baseline() -> str:
    return BASELINE.read_text(encoding="utf-8")


def count_of(text: str) -> int:
    return int(text.replace(",", ""))


def measure_sources(package: Path) -> tuple[int, int]:
    """按基线文件里的复核命令统计 `*/src/*.ts`：文件数与换行数。"""
    sources = sorted(
        path for path in package.rglob("*.ts") if "src" in path.relative_to(package).parts[:-1]
    )
    lines = sum(path.read_bytes().count(b"\n") for path in sources)
    return len(sources), lines


def iter_code_files(root: Path) -> Iterator[Path]:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name for name in dirnames if name not in SKIP_DIR_NAMES and not name.startswith(".")
        ]
        for name in filenames:
            if name.startswith("."):
                continue
            path = Path(dirpath) / name
            if path.suffix.lower() in CODE_SUFFIXES:
                yield path


def test_baseline_records_a_complete_commit_sha() -> None:
    matches = COMMIT_ROW.findall(read_baseline())
    assert matches, "source-baseline.md 的『参考 commit』一栏不是 40 位小写十六进制"
    assert len(set(matches)) == 1, f"参考 commit 出现了多个取值：{matches}"


def test_baseline_records_a_complete_tree_hash() -> None:
    matches = TREE_ROW.findall(read_baseline())
    assert matches, "source-baseline.md 的『packages 子树哈希』一栏不是 40 位小写十六进制"
    assert len(set(matches)) == 1, f"packages 子树哈希出现了多个取值：{matches}"


def test_fingerprint_table_matches_snapshot(snapshot: Path) -> None:
    text = read_baseline()
    recorded = {
        name: (count_of(files), count_of(lines))
        for name, files, lines in FINGERPRINT_ROW.findall(text)
    }
    assert recorded, "source-baseline.md 里没有指纹表"

    packages = sorted(path for path in snapshot.iterdir() if path.is_dir())
    actual = {path.name: measure_sources(path) for path in packages}
    assert recorded == actual, (
        "指纹表与本地快照不一致，先按 source-baseline.md §2 的复核命令重算再更新表格；"
        f"记录 {recorded}，实际 {actual}"
    )

    totals = TOTAL_ROW.findall(text)
    assert len(totals) == 1, "指纹表缺『合计』行，或者写了不止一行"
    expected = (count_of(totals[0][0]), count_of(totals[0][1]))
    computed = (
        sum(files for files, _ in actual.values()),
        sum(lines for _, lines in actual.values()),
    )
    assert expected == computed, f"合计行记录 {expected}，逐包相加得到 {computed}"


def test_graph_index_is_not_older_than_sources() -> None:
    if not GRAPH.is_file():
        pytest.skip("没有 graphify-out/graph.json：图谱未在本机构建，该目录不在版本控制里")

    graph_mtime = GRAPH.stat().st_mtime
    stale = [path for path in iter_code_files(PROJECT_ROOT) if path.stat().st_mtime > graph_mtime]
    if stale:
        newest = max(stale, key=lambda path: path.stat().st_mtime)
        pytest.fail(
            f"{len(stale)} 个源码文件比图谱新，其中最新的是 "
            f"{newest.relative_to(PROJECT_ROOT)}；先运行 `graphify update .`"
            "（报 EEXIST 时改用 `graphify extract . --code-only`），再重跑本文件",
            pytrace=False,
        )
