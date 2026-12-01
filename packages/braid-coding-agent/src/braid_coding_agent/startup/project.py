"""项目信息缓存：根目录、项目类型与 Git 分支/提交。

启动时扫描项目目录只是为状态栏与后续命令准备事实，不参与安全判定。缓存按项目
根目录的标记文件与 ``.git`` 状态失效；工作树内容变化不会触发重新扫描，分支切换
与提交会改变 ``HEAD``/``index`` 的修改时间，因此能识别出来。
"""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import dataclass
from pathlib import Path

from braid_ai.types import JsonValue
from braid_coding_agent.startup.cache import JsonCacheFile, file_fingerprint

__all__ = ["ProjectCache", "ProjectInfo", "project_fingerprint"]

#: 识别项目类型用的标记文件。顺序决定同一目录下多种标记同时存在时的首选类型。
_MARKERS: tuple[tuple[str, str], ...] = (
    ("pyproject.toml", "python"),
    ("Cargo.toml", "rust"),
    ("go.mod", "go"),
    ("package.json", "node"),
    ("pom.xml", "java"),
    ("build.gradle", "java"),
    ("Gemfile", "ruby"),
)

_GIT_TIMEOUT_SECONDS = 5.0


@dataclass(slots=True, frozen=True)
class ProjectInfo:
    """一次扫描得到的只读事实。"""

    cwd: str
    root: str
    kind: str
    git_branch: str | None = None
    git_commit: str | None = None

    def wire(self) -> dict[str, JsonValue]:
        return {
            "cwd": self.cwd,
            "root": self.root,
            "kind": self.kind,
            "git_branch": self.git_branch,
            "git_commit": self.git_commit,
        }

    @classmethod
    def from_wire(cls, raw: JsonValue) -> ProjectInfo | None:
        if not isinstance(raw, dict):
            return None
        values = [raw.get(key) for key in ("cwd", "root", "kind")]
        if not all(isinstance(value, str) for value in values):
            return None
        branch = raw.get("git_branch")
        commit = raw.get("git_commit")
        if branch is not None and not isinstance(branch, str):
            return None
        if commit is not None and not isinstance(commit, str):
            return None
        return cls(
            cwd=values[0],  # type: ignore[arg-type]
            root=values[1],  # type: ignore[arg-type]
            kind=values[2],  # type: ignore[arg-type]
            git_branch=branch,
            git_commit=commit,
        )


def project_fingerprint(cwd: str | Path) -> str:
    """项目状态指纹：向上每一层的标记文件、``.git/HEAD`` 与 ``.git/index``。"""
    current = Path(cwd).expanduser().resolve()
    parts: list[str] = [str(current)]
    for directory in (current, *current.parents):
        for name, _ in _MARKERS:
            path = directory / name
            if path.is_file():
                parts.append(f"{path}:{file_fingerprint(path)}")
        for name in ("HEAD", "index"):
            path = directory / ".git" / name
            if path.is_file():
                parts.append(f"{path}:{file_fingerprint(path)}")
    return "\n".join(parts)


class ProjectCache:
    """``<agent_dir>/project_cache.json`` 的读写与扫描入口。"""

    def __init__(self, agent_dir: Path) -> None:
        self._file = JsonCacheFile(Path(agent_dir) / "project_cache.json")

    def load(self, cwd: str) -> ProjectInfo | None:
        raw = self._file.load().get(cwd)
        if raw is None or raw.get("fingerprint") != project_fingerprint(cwd):
            return None
        return ProjectInfo.from_wire(raw.get("info"))

    async def scan(self, cwd: str) -> ProjectInfo:
        """扫描项目信息并写入缓存。Git 命令有独立超时，超时即取消子进程。"""
        cached = self.load(cwd)
        if cached is not None:
            return cached
        info = _scan_sync(cwd)
        if info.git_branch is None and shutil.which("git") is not None:
            branch, commit = await _read_git(cwd)
            info = ProjectInfo(
                cwd=info.cwd,
                root=info.root,
                kind=info.kind,
                git_branch=branch,
                git_commit=commit,
            )
        entries = self._file.load()
        entries[cwd] = {
            "fingerprint": project_fingerprint(cwd),
            "info": info.wire(),
        }
        self._file.save(entries)
        return info


def _scan_sync(cwd: str) -> ProjectInfo:
    root = Path(cwd).expanduser().resolve()
    kind = "unknown"
    for directory in (root, *root.parents):
        matched = next(
            ((name, kind_name) for name, kind_name in _MARKERS if (directory / name).is_file()),
            None,
        )
        if (directory / ".git").exists() or matched is not None:
            root = directory
            if matched is not None:
                kind = matched[1]
            break
    return ProjectInfo(cwd=str(Path(cwd).expanduser().resolve()), root=str(root), kind=kind)


async def _read_git(cwd: str) -> tuple[str | None, str | None]:
    branch = await _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")
    commit = await _git(cwd, "rev-parse", "HEAD")
    return branch, commit


async def _git(cwd: str, *args: str) -> str | None:
    process = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), _GIT_TIMEOUT_SECONDS)
    except TimeoutError as exc:
        process.kill()
        await process.wait()
        raise RuntimeError(f"git {' '.join(args)} 超过 {_GIT_TIMEOUT_SECONDS:g} 秒未完成") from exc
    if process.returncode != 0:
        return None
    return stdout.decode("utf-8", errors="replace").strip() or None
