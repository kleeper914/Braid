"""MCP 测试的共享夹具。

临时目录用 ``tempfile`` 而不是 pytest 的 ``tmp_path``：后者固定落在临时根下，
在限制了写入范围的沙箱里会直接失败（与 ``tests/compaction/conftest.py`` 同一理由）。
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture()
def workdir() -> Iterator[Path]:
    """一个空的可写目录，测试结束时删除。"""
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)
