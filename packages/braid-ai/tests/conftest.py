"""braid-ai 测试的共享 fixture。"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture
def config_dir() -> Iterator[Path]:
    """一个临时目录，用完即删。

    用 ``tempfile`` 而不是 pytest 的 ``tmp_path``：后者要在固定的
    ``/private/var/folders/.../pytest-of-root`` 下建目录，在限制了文件系统
    写入范围的环境里会直接报错；``tempfile`` 走系统临时根，适用范围更广。
    测试只关心"有个空目录能写配置文件"，不关心它在哪。
    """
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)
