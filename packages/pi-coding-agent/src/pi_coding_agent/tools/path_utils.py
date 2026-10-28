"""路径归一化：把模型写的路径变成可以交给文件系统的绝对路径。

对应上游 ``core/tools/path-utils.ts`` 与 ``utils/paths.ts`` 的 ``resolvePath``。
工具收到的路径来自模型，形状比人手输入的更野：``@src/a.py``（IDE 拖拽格式）、
``~/notes.md``（家目录）、以及从网页复制来的 **U+202F 窄不换行空格**（macOS 截图
文件名里就有）。这些都不该让工具失败——先归一化，再落到路径。

## 只做三件事

1. 把各种 Unicode 空格变体换成普通空格；
2. 去掉开头的 ``@``（``@file`` 引用语法）；
3. 展开开头的 ``~``，相对路径拼到 ``cwd`` 上，最后做一次 ``normpath``
   （消除 ``a/../b`` 与重复分隔符）。

**不解析符号链接**。解析会让"模型看到 a.py、写入却落到 b.py"这种替换变得无声无息；
真正需要真实路径的地方（:mod:`pi_coding_agent.tools.mutation_queue` 的锁键）单独处理。
"""

from __future__ import annotations

import os
import re
from typing import Final

#: Unicode 空格变体。U+00A0 不换行空格、U+2000–U+200A 各种宽度空格、
#: U+202F 窄不换行空格、U+205F 数学空格、U+3000 全角空格。
_UNICODE_SPACES: Final[re.Pattern[str]] = re.compile(r"[\u00a0\u2000-\u200a\u202f\u205f\u3000]")


def normalize_path(
    file_path: str,
    *,
    trim: bool = False,
    expand_tilde: bool = True,
    home_dir: str | None = None,
    strip_at_prefix: bool = False,
) -> str:
    """按上游的四个开关归一化一个路径字符串（无 I/O）。"""
    normalized = file_path.strip() if trim else file_path
    normalized = _UNICODE_SPACES.sub(" ", normalized)
    if strip_at_prefix and normalized.startswith("@"):
        normalized = normalized[1:]
    if expand_tilde:
        home = home_dir if home_dir is not None else os.path.expanduser("~")
        if normalized == "~":
            return home
        if normalized.startswith("~/") or normalized.startswith("~\\"):
            return os.path.join(home, normalized[2:])
    return normalized


def expand_path(file_path: str) -> str:
    """``read``/``edit`` 这类"用户给的路径"用的归一化：展开 ``~`` 与 ``@``。"""
    return normalize_path(file_path, strip_at_prefix=True)


def resolve_to_cwd(file_path: str, cwd: str) -> str:
    """相对路径按 ``cwd`` 解析，绝对路径保持绝对；结果一律 ``normpath`` 过。

    ``cwd`` 自己也归一化一次：调用方可能传入带 ``~`` 或尾部斜杠的目录。
    """
    normalized = expand_path(file_path)
    base = normalize_path(cwd, expand_tilde=True)
    if os.path.isabs(normalized):
        return os.path.normpath(normalized)
    return os.path.normpath(os.path.join(os.path.abspath(base), normalized))


def to_posix(path: str) -> str:
    """输出给模型的路径统一用 ``/``：Windows 的反斜杠在提示词里会被当成转义符。"""
    return path.replace(os.sep, "/") if os.sep != "/" else path


def relative_posix(path: str, root: str) -> str:
    """``path`` 相对 ``root`` 的 posix 写法；不在 ``root`` 下时返回原路径的 posix 形式。"""
    try:
        relative = os.path.relpath(path, root)
    except ValueError:
        # Windows 跨盘符时 relpath 抛 ValueError：没有"相对"可言。
        return to_posix(path)
    if relative == os.pardir or relative.startswith(os.pardir + os.sep):
        return to_posix(path)
    return to_posix(relative)


__all__ = [
    "expand_path",
    "normalize_path",
    "relative_posix",
    "resolve_to_cwd",
    "to_posix",
]
