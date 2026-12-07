"""冒烟测试：workspace 六个成员包能被导入，且暴露非空版本号。

这个测试的价值不在于"断言字符串非空"，而在于证明三件事同时成立：
  1. uv workspace 把六个成员都装进了同一个 .venv（可编辑安装生效）；
  2. 允许的依赖方向（braid_ai <- braid_agent <- braid_coding_agent）在运行时确实可解析；
  3. 包名到模块名的映射（braid-ai -> braid_ai）没有写错。
"""

from __future__ import annotations

from types import ModuleType

import pytest

import braid_agent
import braid_ai
import braid_coding_agent
import braid_durable
import braid_mcp
import braid_tui

WORKSPACE_PACKAGES: list[ModuleType] = [
    braid_ai,
    braid_agent,
    braid_coding_agent,
    braid_durable,
    braid_mcp,
    braid_tui,
]


def _read_version(module: ModuleType) -> object:
    """用 getattr 读取 __version__，避免依赖具体的模块属性声明。"""
    return getattr(module, "__version__", None)


@pytest.mark.parametrize("module", WORKSPACE_PACKAGES, ids=lambda m: m.__name__)
def test_workspace_package_exposes_version(module: ModuleType) -> None:
    version = _read_version(module)
    assert isinstance(version, str), f"{module.__name__} 缺少字符串形式的 __version__"
    assert version, f"{module.__name__}.__version__ 不能为空"
