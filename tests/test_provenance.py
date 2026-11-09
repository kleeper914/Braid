"""图谱索引新鲜度检查：源码改动后必须重建 graphify 索引。

```bash
uv run pytest tests/test_provenance.py -q
```

`graphify-out/graph.json` 不比任何源码文件旧；图谱没有在本机构建过时跳过。
源码改了却忘记重建索引时，这条断言会变红。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GRAPH = PROJECT_ROOT / "graphify-out" / "graph.json"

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

#: 图谱会纳入索引的源码后缀。
CODE_SUFFIXES = {".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".sh", ".bash"}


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
