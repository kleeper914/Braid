"""沙箱测试的共享夹具。

临时目录用 ``tempfile`` 而不用 ``tmp_path``：与工具测试同样的理由——``tmp_path``
固定落在系统临时根下，在限制了写入范围的沙箱里会直接失败。
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture
def workspace() -> Iterator[Path]:
    """一个空的可写目录，测试结束时删除。"""
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)
