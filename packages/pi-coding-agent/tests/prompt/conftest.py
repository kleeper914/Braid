"""提示词测试的共享夹具。

临时目录用 ``tempfile``：pytest 的 ``tmp_path`` 固定落在临时根下，在限制了写入范围的
沙箱里会直接失败（与 ``tests/tools/conftest.py`` 同一理由）。

上下文文件的测试必须在真实目录树上跑——它验证的正是"沿父目录链向上找"这一行为，
用假文件系统只能验证"函数被调用了"。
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
