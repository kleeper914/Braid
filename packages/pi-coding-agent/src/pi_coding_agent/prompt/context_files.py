"""项目上下文文件：把仓库里的 ``AGENTS.md`` 找出来，交给系统提示词。

对应上游：``pi/packages/coding-agent/src/core/resource-loader.ts`` 的
``loadContextFileFromDir`` 与 ``loadProjectContextFiles``，以及
``docs/configuration.md`` 的 ``AGENTS.md`` 一节。

## 找哪几个名字，按什么顺序

一个目录里只取**一个**文件，候选名单按优先级排：

```text
AGENTS.override.md  >  AGENTS.md  >  AGENTS.MD  >  CLAUDE.md  >  CLAUDE.MD
```

大小写两套名字都要认，是因为 macOS 与 Linux 上同一份文件可能以不同大小写存在。

## 从哪里往上找

```text
~/.pi/agent/AGENTS.md          ← 全局，最先渲染（用户级偏好）
/repo/AGENTS.md                ← 仓库级
/repo/packages/app/AGENTS.md   ← 包级，最后渲染（最具体，优先级最高）
```

越靠近 ``cwd`` 的文件排在越后面。这个顺序不是随便定的：模型读提示词是顺序读的，
后面出现的内容更容易覆盖前面的判断，所以"最具体的规则放最后"。

## 与上游的差异：总长度上限

上游把找到的文件全部塞进提示词，一个几万字的 ``AGENTS.md`` 会把上下文预算吃光。
这里给了一个总字符上限，并在真正超限时**从优先级最低的一端**开始截断——离 ``cwd``
最近的规则最不可替代，先牺牲的是全局与仓库根的那一份。截断处留下显式标记，模型与
人都能看到"这里少了一段"，而不是悄悄丢掉。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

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


@dataclass(slots=True)
class ContextFile:
    """一份项目说明文件：绝对路径 + 已去掉 BOM 的正文。"""

    path: str
    content: str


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
    """收集本次会话应当注入的上下文文件。

    :param cwd: 工作目录。从它开始沿父目录链一直找到文件系统根。
    :param agent_dir: 全局配置目录（``~/.pi/agent``）。为 ``None`` 表示不读全局文件。
    :param max_total_chars: 合计字符上限；``0`` 表示不限制。
    :return: 按渲染顺序排列：全局 → 最外层 → … → ``cwd``。

    去重只按**路径**。两条路径指向同一个文件（符号链接）会各自出现一次；这不影响
    正确性，只多花一点预算，而解析真实路径要处理 ``..``、大小写、网络盘，代价更高。
    """
    resolved_cwd = Path(cwd).expanduser().resolve()
    files: list[ContextFile] = []
    seen: set[str] = set()

    if agent_dir is not None:
        global_file = load_context_file_from_dir(Path(agent_dir).expanduser().resolve())
        if global_file is not None:
            files.append(global_file)
            seen.add(global_file.path)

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
    return _apply_budget(files, max_total_chars)


def strip_bom(text: str) -> str:
    """去掉开头可能存在的 BOM。Windows 编辑器写入的 UTF-8 文件常带它。

    保留 BOM 会让提示词开头多一个不可见字符：模型偶尔会把它当成内容的一部分复述出来，
    而人看不出问题在哪。
    """
    return text[len(_BOM) :] if text.startswith(_BOM) else text


def _apply_budget(files: list[ContextFile], max_total_chars: int) -> list[ContextFile]:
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
        trimmed.append(
            ContextFile(
                path=item.path,
                content=f"{item.content[:allowed]}\n\n[... truncated {omitted} characters ...]",
            )
        )
    return trimmed


__all__ = [
    "CONTEXT_FILE_CANDIDATES",
    "DEFAULT_MAX_TOTAL_CHARS",
    "ContextFile",
    "load_context_file_from_dir",
    "load_project_context_files",
    "strip_bom",
]
