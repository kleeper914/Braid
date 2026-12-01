"""``[checkpoint]`` 配置的形状。

单独放在这里，让配置加载不必为了一个 dataclass 拉进影子仓库、Git 子进程与
会话条目模块。检查点实现从本模块导入这些类型。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

#: 单个文件进入快照的上限。超过它的文件只记一条跳过说明。
DEFAULT_MAX_FILE_BYTES: Final[int] = 2 * 1024 * 1024


@dataclass(slots=True, frozen=True)
class CheckpointSettings:
    """``[checkpoint]`` 表。"""

    enabled: bool = True
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    #: 追加到 ``snapshots/info/exclude`` 的模式，语义同 ``.gitignore``。
    exclude: tuple[str, ...] = ()


__all__ = ["DEFAULT_MAX_FILE_BYTES", "CheckpointSettings"]
