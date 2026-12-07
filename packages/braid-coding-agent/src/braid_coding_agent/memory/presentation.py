"""记忆的文本呈现与命令参数解析。

行式 REPL 与全屏 TUI 共用这里的格式，避免两处对同一条记忆给出不同的类别名或
范围名。解析函数只处理纯文本，不读写磁盘。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import cast

from braid_coding_agent.memory.model import (
    MEMORY_KINDS,
    STORED_MEMORY_SCOPES,
    MemoryEntry,
    MemoryKind,
    MemoryScope,
    MemoryValidationError,
)
from braid_coding_agent.memory.store import MemoryScopeStatus

__all__ = [
    "KIND_LABELS",
    "SCOPE_LABELS",
    "format_detail_lines",
    "format_entry_line",
    "format_scope_line",
    "parse_add_args",
    "parse_float",
    "parse_tags",
    "shorten",
]

KIND_LABELS: dict[MemoryKind, str] = {
    "preference": "偏好",
    "fact": "事实",
    "decision": "决策",
    "lesson": "经验",
    "workflow": "流程",
}

SCOPE_LABELS: dict[MemoryScope, str] = {
    "none": "禁用",
    "user": "用户",
    "project": "项目",
    "session": "会话",
}

_FLAG_PATTERN = re.compile(r"(?:^|\s)--(?P<name>[a-z-]+)(?:\s+|=)(?P<value>[^\s]+)")


def format_entry_line(entry: MemoryEntry, *, score: float | None = None) -> str:
    """一行列表项：id、范围/类别、正文首行与可选分数。"""
    prefix = f"{entry.id} [{SCOPE_LABELS[entry.scope]}/{KIND_LABELS[entry.kind]}]"
    if score is not None:
        prefix += f" {score:.2f}"
    return f"{prefix} {shorten(entry.first_line, 90)}"


def format_detail_lines(entry: MemoryEntry, *, path: str | None = None) -> list[str]:
    """详情行。正文单独放，其余字段按固定顺序排列。"""
    source = "用户提供" if entry.source.kind == "user" else "Agent 推断"
    lines = [
        f"id：{entry.id}",
        f"范围：{SCOPE_LABELS[entry.scope]}（{entry.scope}）",
        f"类别：{KIND_LABELS[entry.kind]}（{entry.kind}）",
        f"来源：{source}"
        + (f" · 会话 {entry.source.session_id}" if entry.source.session_id else "")
        + (f" · {entry.source.detail}" if entry.source.detail else ""),
        f"重要性：{entry.importance:.2f} · 置信度：{entry.confidence:.2f}",
        f"标签：{', '.join(entry.tags) if entry.tags else '无'}",
        f"创建：{_time(entry.created_at)} · 更新：{_time(entry.updated_at)}",
    ]
    if path is not None:
        lines.append(f"文件：{path}")
    lines.append("")
    lines.extend(entry.content.splitlines())
    return lines


def format_scope_line(status: MemoryScopeStatus) -> str:
    """一个范围的路径、条数与写入能力。"""
    permission = "可写" if status.writable else "只读"
    label = SCOPE_LABELS[status.scope]
    return f"{label}（{status.scope}）· {status.count} 条 · {permission} · {status.path}"


def parse_tags(text: str) -> tuple[str, ...]:
    """逗号、顿号或空白分隔的标签。"""
    parts = [part for part in re.split(r"[,，、\s]+", text.strip()) if part]
    return tuple(parts)


def parse_float(text: str, *, name: str) -> float:
    try:
        return float(text)
    except ValueError as exc:
        raise MemoryValidationError(f"{name}必须是数字") from exc


def shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def parse_add_args(args: str) -> tuple[MemoryScope, MemoryKind, str, tuple[str, ...], float]:
    """解析非交互的 ``/memory add``。

    形式是 ``[范围] [类别] <内容>``，可在末尾附加 ``--tags a,b`` 与
    ``--importance 0.8``。没有写范围或类别时分别使用 ``project`` 与 ``fact``。
    """

    text = args.strip()
    flags: dict[str, str] = {}
    for match in _FLAG_PATTERN.finditer(text):
        flags[match.group("name")] = match.group("value")
    text = _FLAG_PATTERN.sub("", text).strip()
    tokens = text.split(maxsplit=2)
    scope: MemoryScope = "project"
    kind: MemoryKind = "fact"
    if tokens and tokens[0] in STORED_MEMORY_SCOPES:
        scope = cast("MemoryScope", tokens.pop(0))
    if tokens and tokens[0] in MEMORY_KINDS:
        kind = cast("MemoryKind", tokens.pop(0))
    content = " ".join(tokens).strip()
    if not content:
        raise MemoryValidationError("记忆内容不能为空")
    tags = parse_tags(flags.get("tags", ""))
    importance = parse_float(flags["importance"], name="重要性") if "importance" in flags else 0.6
    return scope, kind, content, tags, importance


def _time(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1_000).strftime("%Y-%m-%d %H:%M:%S")
