"""记忆目录与项目身份。

项目身份不能直接等于当前工作目录：在仓库子目录里启动 Braid 时，仍然应当读到
仓库根的项目记忆。解析顺序是先从当前目录向上找最近的 ``.git``（目录或工作树的
``.git`` 文件），没有再找常见的项目清单文件，最后才退回当前目录。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from braid_coding_agent.memory.model import MemoryScope
from braid_coding_agent.settings import MemorySettings

__all__ = [
    "PROJECT_MARKERS",
    "MemoryOptions",
    "MemorySessionRef",
    "resolve_project_root",
]

PROJECT_MARKERS: tuple[str, ...] = (
    ".braid",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "composer.json",
    "Gemfile",
)


@dataclass(slots=True, frozen=True)
class MemoryOptions:
    """进程级记忆参数。会话级目录在装配每个会话时另行计算。"""

    enabled: bool
    agent_dir: Path
    project_root: Path
    project_dir: Path
    max_injected_chars: int = 6_000
    baseline_limit: int = 8
    retrieval_limit: int = 8
    baseline_importance: float = 0.75
    settings: MemorySettings | None = None


@dataclass(slots=True, frozen=True)
class MemorySessionRef:
    """父会话给子会话的记忆位置与可访问范围。"""

    session_id: str
    session_dir: Path
    scopes: tuple[MemoryScope, ...]
    agent_id: str = ""


def resolve_project_root(cwd: str | Path) -> Path:
    """从 ``cwd`` 向上解析项目根。

    最近的 ``.git`` 优先，保证仓库内任意子目录得到同一个项目身份；没有 Git 时按
    :data:`PROJECT_MARKERS` 找最近的清单文件；两者都没有时使用 ``cwd`` 本身。
    用户主目录的 ``.braid`` 是全局配置目录，不参与项目身份判断。
    """

    start = Path(cwd).expanduser().resolve()
    for directory in (start, *start.parents):
        if (directory / ".git").exists():
            return directory
    for directory in (start, *start.parents):
        if _has_project_marker(directory):
            return directory
    return start


def _has_project_marker(directory: Path) -> bool:
    home = Path.home().resolve()
    for marker in PROJECT_MARKERS:
        if marker == ".braid" and directory == home:
            continue
        if (directory / marker).exists():
            return True
    return False
