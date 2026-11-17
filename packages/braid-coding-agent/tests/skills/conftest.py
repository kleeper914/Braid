"""技能测试的共享夹具。

发现路径必须在真实目录树上验证：它检查的正是「从哪几个目录找、同名谁覆盖谁」，
假文件系统只能证明函数被调用。临时目录用 pytest 的 ``tmp_path`` 即可——本目录的
用例不涉及沙箱里被拦的 ``pytest-of-unknown`` 根目录问题（由外层 TMPDIR 控制）。
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))


@pytest.fixture
def workspace(tmp_path: Path) -> Iterator[Path]:
    project = tmp_path / "project"
    project.mkdir()
    yield project
