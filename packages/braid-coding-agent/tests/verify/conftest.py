"""验证与格式化测试的共享夹具。

临时目录用 ``tempfile`` 而不是 ``tmp_path``：pytest 的临时根在本机沙箱里可能不可写
（与 ``tests/tools/conftest.py`` 同一理由）。
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture
def workdir() -> Iterator[Path]:
    """一个空的可写目录，测试结束时删除。"""
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)
