"""项目上下文文件：把仓库里的 ``AGENTS.md`` 与配置里的额外指令找出来。

## 找哪几个名字，按什么顺序

一个目录里只取**一个**文件，候选名单按优先级排：

```text
AGENTS.override.md  >  AGENTS.md  >  AGENTS.MD  >  CLAUDE.md  >  CLAUDE.MD
```

大小写两套名字都要认，是因为 macOS 与 Linux 上同一份文件可能以不同大小写存在。

## 从哪里往上找

```text
~/.braid/AGENTS.md              ← 全局，最先渲染（用户级偏好）
/repo/AGENTS.md                ← 仓库级
/repo/packages/app/AGENTS.md   ← 包级
```

越靠近 ``cwd`` 的文件排在越后面。模型读提示词是顺序读的，后面出现的内容更容易
覆盖前面的判断，所以最具体的规则放最后。

## 额外指令

配置里的 ``instructions`` 是显式清单：相对路径、绝对路径与 glob 都认，命中结果按
路径排序并去重，排在自动发现的 ``AGENTS.md`` 之后。字面路径不存在、文件不是 UTF-8
一律报错——自动发现的文件是可选输入，显式写下的清单不是。

## 总长度上限

自动发现的文件与额外指令共用 32k 字符预算，并在真正超限时**从优先级最低的一端**
开始截断：离 ``cwd`` 最近的规则最不可替代，先牺牲的是全局与仓库根的那一份。截断处
留下显式标记，模型与人都能看到"这里少了一段"。
"""

from __future__ import annotations

import glob
import os
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

#: 一个目录里按优先级排列的候选文件名。命中第一个就停。
CONTEXT_FILE_CANDIDATES: tuple[str, ...] = (
    "AGENTS.override.md",
    "AGENTS.md",
    "AGENTS.MD",
    "CLAUDE.md",
    "CLAUDE.MD",
)

#: 全部上下文文件合计的字符上限。约等于 8k token，够放下多层 ``AGENTS.md``，
#: 又不至于把上下文窗口吃空。
DEFAULT_MAX_TOTAL_CHARS = 32_000

_BOM = "\ufeff"


class InstructionFileError(ValueError):
    """配置里显式指定的额外指令文件不可用。装配阶段直接失败。"""


@dataclass(slots=True)
class ContextFile:
    """一份项目说明文件：绝对路径 + 正文 + 呈现所需的统计信息。"""

    path: str
    content: str
    #: 截断之前的原文字符数。``None`` 表示与 ``content`` 等长。
    original_chars: int | None = None
    truncated: bool = False
    kind: Literal["global", "project", "instructions"] = "project"


def load_context_file_from_dir(directory: str | os.PathLike[str]) -> ContextFile | None:
    """在**单个目录**里找一份上下文文件。找不到返回 ``None``。

    目录不存在、候选名是目录而非文件、读取失败，全部当作"这个目录没有"。
    上下文文件是可选输入，缺了它提示词照样能用，为它抛异常只会让 ``cwd`` 写错
    这种小问题变成整个进程起不来。
    """
    base = Path(directory)
    for filename in CONTEXT_FILE_CANDIDATES:
        candidate = base / filename
        try:
            if not candidate.is_file():
                continue
            return ContextFile(path=str(candidate), content=strip_bom(candidate.read_text("utf-8")))
        except OSError:
            continue
    return None


def load_project_context_files(
    cwd: str | os.PathLike[str],
    *,
    agent_dir: str | os.PathLike[str] | None = None,
    max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
) -> list[ContextFile]:
    """收集自动发现的项目说明文件。

    :param cwd: 工作目录。从它开始沿父目录链一直找到文件系统根。
    :param agent_dir: 全局配置目录（``~/.braid/agent``）。全局 ``AGENTS.md`` 放在它的
        父目录（``~/.braid/AGENTS.md``），与项目配置根 ``.braid`` 对称。为 ``None``
        表示不读全局文件。
    :param max_total_chars: 合计字符上限；``0`` 表示不限制。
    :return: 按渲染顺序排列：全局 → 最外层 → … → ``cwd``。

    去重只按**路径**。两条路径指向同一个文件（符号链接）会各自出现一次；这不影响
    正确性，只多花一点预算，而解析真实路径要处理 ``..``、大小写、网络盘，代价更高。
    """
    resolved_cwd = Path(cwd).expanduser().resolve()
    files: list[ContextFile] = []
    seen: set[str] = set()

    if agent_dir is not None:
        # 全局 AGENTS.md 放在配置根的父目录 ~/.braid，与项目级 <project>/.braid 对称。
        # agent_dir 本身（~/.braid/agent）留给会话、凭证与子代理定义。
        global_dir = Path(agent_dir).expanduser().resolve().parent
        global_file = load_context_file_from_dir(global_dir)
        if global_file is not None:
            marked = replace(global_file, kind="global")
            files.append(marked)
            seen.add(marked.path)

    ancestors: list[ContextFile] = []
    current = resolved_cwd
    while True:
        found = load_context_file_from_dir(current)
        if found is not None and found.path not in seen:
            ancestors.insert(0, found)  # 由内向外找，插到前面就变成由外向内
            seen.add(found.path)
        parent = current.parent
        if parent == current:
            break
        current = parent

    files.extend(ancestors)
    return apply_budget(files, max_total_chars)


def load_instruction_files(
    cwd: str | os.PathLike[str], patterns: Sequence[str]
) -> list[ContextFile]:
    """读取配置里显式写下的额外指令文件，按绝对路径排序去重。

    :param cwd: 相对路径（含相对 glob）的解析基准。
    :param patterns: ``instructions`` 数组。带 ``*?[`` 的按 glob 展开，没有命中属于
        正常情况；不带通配符的字面路径必须存在，否则抛出 :class:`InstructionFileError`。
    :raises InstructionFileError: 字面路径不存在，或命中的文件读不出来。
    """
    base = Path(cwd).expanduser().resolve()
    matches: set[str] = set()
    for pattern in patterns:
        expanded = os.path.expanduser(pattern)
        absolute = os.path.isabs(expanded)
        if _has_magic(expanded):
            hits = (
                glob.glob(expanded, recursive=True)
                if absolute
                else glob.glob(expanded, root_dir=str(base), recursive=True)
            )
            for hit in hits:
                candidate = Path(hit) if absolute else base / hit
                if candidate.is_file():
                    matches.add(str(candidate.resolve()))
            continue
        candidate = Path(expanded) if absolute else base / expanded
        if not candidate.is_file():
            raise InstructionFileError(f"额外指令文件不存在或不是文件：{pattern}")
        matches.add(str(candidate.resolve()))

    files: list[ContextFile] = []
    for resolved in sorted(matches):
        try:
            text = Path(resolved).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise InstructionFileError(f"无法读取额外指令文件 {resolved}：{exc}") from exc
        files.append(ContextFile(path=resolved, content=strip_bom(text), kind="instructions"))
    return files


def _has_magic(pattern: str) -> bool:
    return any(character in pattern for character in "*?[")


def strip_bom(text: str) -> str:
    """去掉开头可能存在的 BOM。Windows 编辑器写入的 UTF-8 文件常带它。

    保留 BOM 会让提示词开头多一个不可见字符：模型偶尔会把它当成内容的一部分复述出来，
    而人看不出问题在哪。
    """
    return text[len(_BOM) :] if text.startswith(_BOM) else text


def apply_budget(files: list[ContextFile], max_total_chars: int) -> list[ContextFile]:
    """按总字符上限裁剪，从**优先级最低**的一端开始。

    预算从"离 ``cwd`` 最近"的那份开始分配，剩余额度依次给更外层的文件。因此被截断的
    总是全局或仓库根的那份，而项目内最具体的规则保持完整。
    """
    if max_total_chars <= 0:
        return files
    total = sum(len(item.content) for item in files)
    if total <= max_total_chars:
        return files

    allowances: dict[str, int] = {}
    remaining = max_total_chars
    for item in reversed(files):
        allowances[item.path] = min(len(item.content), remaining)
        remaining -= allowances[item.path]
        if remaining <= 0:
            break

    trimmed: list[ContextFile] = []
    for item in files:
        if not item.content:
            # 空文件不占预算，也没有可截断的内容；保留它，让提示词形状与磁盘一致。
            trimmed.append(item)
            continue
        allowed = allowances.get(item.path, 0)
        if allowed == 0:
            continue
        if allowed >= len(item.content):
            trimmed.append(item)
            continue
        omitted = len(item.content) - allowed
        original = item.original_chars if item.original_chars is not None else len(item.content)
        trimmed.append(
            ContextFile(
                path=item.path,
                content=f"{item.content[:allowed]}\n\n[... truncated {omitted} characters ...]",
                original_chars=original,
                truncated=True,
                kind=item.kind,
            )
        )
    return trimmed


__all__ = [
    "CONTEXT_FILE_CANDIDATES",
    "DEFAULT_MAX_TOTAL_CHARS",
    "ContextFile",
    "InstructionFileError",
    "apply_budget",
    "load_context_file_from_dir",
    "load_instruction_files",
    "load_project_context_files",
    "strip_bom",
]
