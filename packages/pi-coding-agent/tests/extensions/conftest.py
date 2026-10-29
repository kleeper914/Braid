"""扩展测试的本地夹具。

共享装配（``harness.py``）不放这里，而是单独一个模块：测试要 ``import harness``
直接拿到 ``Harness`` 与几个造扩展的小函数，而 ``conftest`` 里的名字不该被测试模块
按名字导入（跨目录同名会撞）。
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
