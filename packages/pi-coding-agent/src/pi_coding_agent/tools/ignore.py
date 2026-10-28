"""遍历目录时的忽略规则：``.gitignore`` 语义 + 固定剪枝。

上游把这件事交给了外部命令：``grep`` 用 ``rg``、``find`` 用 ``fd``，两者默认遵守
``.gitignore``。Python 侧没有这两个二进制（也不该要求用户先装），于是需要自己遍历。
**``.gitignore`` 的匹配语义交给 ``pathspec``**：它是一个成熟格式，手写通配符翻译迟早
在 ``**``、否定模式与目录尾斜杠三处出错。

## 三层规则，从窄到宽

1. **固定剪枝目录**：``.git``（对象库不是源码）与 ``node_modules``（几十万个文件，
   没有一行是模型要改的）。无论 ``.gitignore`` 怎么写都不进。
2. **逐层 ``.gitignore``**：与 git 一致——深层的文件覆盖浅层的；否定模式（``!``）
   在同一个文件内生效；子目录的规则只作用于该子目录之下。
3. **符号链接目录不跟进**：链接可能指向自己，遍历会成环。链接**文件**照常返回。

## 为什么不用 ``os.walk``

``os.walk`` 无法表达"进入某目录前先加载它的 ``.gitignore``"这件事，而且它自带剪枝
只能靠调用方改 ``dirnames``（一个隐式的原地修改协议）。这里的遍历是显式递归，
进目录时 push 一层规则、出来时 pop，与 git 的判定范围完全对应。
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Final

import pathspec

from pi_coding_agent.tools.operations import FileOperations
from pi_coding_agent.tools.path_utils import relative_posix, to_posix

#: 永不进入的目录名。按名字判定：任何层级的 ``.git`` 都不该被搜索。
DEFAULT_PRUNED_DIRS: Final[frozenset[str]] = frozenset({".git", "node_modules"})

#: ``.gitignore`` 文件名。
_GITIGNORE: Final[str] = ".gitignore"

#: 空规则表：目录里没有 ``.gitignore`` 时占位，让规则栈深度与目录深度始终一致。
_EMPTY_SPEC: Final[pathspec.GitIgnoreSpec] = pathspec.GitIgnoreSpec.from_lines([])


@dataclass(slots=True)
class _Spec:
    """一份 ``.gitignore`` 以及它生效的目录。"""

    base: str
    spec: pathspec.GitIgnoreSpec

    def decision(self, path: str, *, is_dir: bool) -> bool | None:
        """``True`` 忽略 / ``False`` 显式保留 / ``None`` 这份文件没有表态。

        从最后一条模式往前找：git 的规则是"最后匹配的模式胜出"，而否定模式
        （``include=False``）正是靠这条规则把前面忽略掉的文件捞回来。
        """
        relative = os.path.relpath(path, self.base)
        if os.path.isabs(relative) or relative == os.pardir:
            return None
        if relative.startswith(os.pardir + os.sep):
            return None
        target = to_posix(relative)
        if is_dir and not target.endswith("/"):
            target += "/"
        for pattern in reversed(self.spec.patterns):
            if pattern.include is None:
                continue
            if pattern.match_file(target):
                return pattern.include
        return None


class IgnoreRules:
    """一个搜索根目录上的规则栈。每次搜索新建一个，不要跨搜索复用。"""

    __slots__ = ("_ops", "_pruned", "_specs")

    def __init__(
        self,
        root: str,
        ops: FileOperations,
        *,
        pruned_dirs: Iterable[str] = DEFAULT_PRUNED_DIRS,
    ) -> None:
        self._ops = ops
        self._specs: list[_Spec] = []
        self._pruned = frozenset(pruned_dirs)

    async def push(self, directory: str) -> None:
        """进入目录：加载它的 ``.gitignore``（没有就压一层空规则）。"""
        gitignore = os.path.join(directory, _GITIGNORE)
        if not await self._ops.exists(gitignore):
            self._specs.append(_Spec(base=directory, spec=_EMPTY_SPEC))
            return
        text = (await self._ops.read_bytes(gitignore)).decode("utf-8", errors="replace")
        self._specs.append(
            _Spec(base=directory, spec=pathspec.GitIgnoreSpec.from_lines(text.splitlines()))
        )

    def pop(self) -> None:
        """离开目录。压/弹必须成对，否则深层规则会污染兄弟目录。"""
        self._specs.pop()

    def ignored(self, path: str, *, is_dir: bool) -> bool:
        """``path`` 是否被忽略。深层规则先投票。"""
        if is_dir and os.path.basename(path) in self._pruned:
            return True
        for spec in reversed(self._specs):
            decision = spec.decision(path, is_dir=is_dir)
            if decision is not None:
                return decision
        return False


async def iter_files(
    ops: FileOperations,
    root: str,
    *,
    pruned_dirs: Iterable[str] = DEFAULT_PRUNED_DIRS,
) -> AsyncIterator[tuple[str, str]]:
    """深度优先遍历 ``root``，产出 ``(绝对路径, 相对 root 的 posix 路径)``。

    ``root`` 是文件时直接产出它自己（只搜一个文件的场景）。读不动的目录
    （权限、竞态删除）跳过：搜索工具的目标是"找到能读的匹配"，因为一个子目录
    没权限就整次搜索失败，用户拿不到任何结果。
    """
    absolute_root = os.path.abspath(root)
    if not await ops.is_dir(absolute_root):
        yield absolute_root, to_posix(os.path.basename(absolute_root))
        return
    rules = IgnoreRules(absolute_root, ops, pruned_dirs=pruned_dirs)
    async for item in _walk(ops, absolute_root, absolute_root, rules):
        yield item


async def _walk(
    ops: FileOperations,
    directory: str,
    root: str,
    rules: IgnoreRules,
) -> AsyncIterator[tuple[str, str]]:
    await rules.push(directory)
    try:
        try:
            names = await ops.readdir(directory)
        except OSError:
            return
        for name in sorted(names):
            path = os.path.join(directory, name)
            is_dir = await ops.is_dir(path)
            if rules.ignored(path, is_dir=is_dir):
                continue
            if is_dir:
                # 符号链接目录不跟进：链成环会让遍历永远跑不完。
                if await ops.is_symlink(path):
                    continue
                async for item in _walk(ops, path, root, rules):
                    yield item
            else:
                yield path, relative_posix(path, root)
    finally:
        rules.pop()


def matches_glob(relative_path: str, pattern: str) -> bool:
    """``grep``/``find`` 的 glob 过滤。

    含 ``/`` 的模式（``src/**/*.ts``）匹配整条相对路径；不含 ``/`` 的模式
    （``*.py``）只匹配文件名——与 ``rg --glob`` / ``fd --glob`` 的默认行为一致。

    路径模式按**段**匹配：``fnmatch`` 的 ``*`` 会跨过 ``/``，把整串交给它会错误命中
    ``src/deep/a.ts``。``**`` 是唯一能跨层的段，并且可以匹配零层
    （``src/**/*.ts`` 命中 ``src/a.ts``）。
    """
    if "/" not in pattern:
        return fnmatchcase(os.path.basename(relative_path), pattern)
    return _match_segments(pattern.split("/"), relative_path.split("/"))


def _match_segments(pattern: list[str], parts: list[str]) -> bool:
    """按目录段递归匹配。``**`` 吃零到多段，其余段用 ``fnmatch`` 逐段比。"""
    if not pattern:
        return not parts
    head = pattern[0]
    if head == "**":
        return any(_match_segments(pattern[1:], parts[index:]) for index in range(len(parts) + 1))
    if not parts or not fnmatchcase(parts[0], head):
        return False
    return _match_segments(pattern[1:], parts[1:])


__all__ = [
    "DEFAULT_PRUNED_DIRS",
    "IgnoreRules",
    "iter_files",
    "matches_glob",
]
