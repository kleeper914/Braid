"""记忆文件的 Markdown + YAML frontmatter 读写。

一条记忆一个文件，正文保持 Markdown。分隔线按 Markdown frontmatter 约定定位，
frontmatter 的 YAML 部分交给 PyYAML 解析。读取时逐字段校验，并核对文件所在范围
与文件里声明的范围一致，防止把一个范围的文件复制到另一个范围后继续生效。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import cast

import yaml

from braid_coding_agent.memory.model import (
    MemoryEntry,
    MemoryFormatError,
    MemoryKind,
    MemoryScope,
    MemorySource,
    MemoryValidationError,
)

__all__ = ["dump_memory", "load_memory"]

_DELIMITER = "---"


def dump_memory(entry: MemoryEntry) -> str:
    """把一条记忆渲染成可人工检查的 Markdown 文件。"""

    frontmatter: dict[str, object] = {
        "id": entry.id,
        "kind": entry.kind,
        "scope": entry.scope,
        "source": {
            "kind": entry.source.kind,
            "session_id": entry.source.session_id,
            "detail": entry.source.detail,
        },
        "created_at": _iso(entry.created_at),
        "updated_at": _iso(entry.updated_at),
        "importance": entry.importance,
        "confidence": entry.confidence,
        "tags": list(entry.tags),
    }
    body = yaml.safe_dump(
        frontmatter,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
        width=1_000,
    )
    return f"{_DELIMITER}\n{body}{_DELIMITER}\n\n{entry.content}\n"


def load_memory(
    text: str,
    *,
    scope: MemoryScope,
    expected_id: str,
    path: str,
) -> MemoryEntry:
    """解析一份记忆文件；任何格式问题都转成 :class:`MemoryFormatError`。"""

    if not text.strip():
        raise MemoryFormatError(f"{path}: 文件为空")
    lines = text.splitlines()
    if not lines or lines[0].strip() != _DELIMITER:
        raise MemoryFormatError(f"{path}: 缺少 frontmatter 起始分隔线")
    closing: int | None = None
    for index in range(1, len(lines)):
        if lines[index].strip() == _DELIMITER:
            closing = index
            break
    if closing is None:
        raise MemoryFormatError(f"{path}: frontmatter 没有结束分隔线")

    raw_frontmatter = "\n".join(lines[1:closing])
    try:
        loaded = cast("object", yaml.safe_load(raw_frontmatter))
    except yaml.YAMLError as exc:
        raise MemoryFormatError(f"{path}: frontmatter 不是合法 YAML（{exc}）") from None
    if not isinstance(loaded, dict):
        raise MemoryFormatError(f"{path}: frontmatter 必须是映射")
    data = cast("dict[str, object]", loaded)

    body = "\n".join(lines[closing + 1 :]).strip()
    try:
        entry = MemoryEntry(
            id=_required_str(data, "id"),
            content=body,
            kind=_required_kind(data, "kind"),
            scope=_required_scope(data, "scope"),
            source=_source(data.get("source")),
            created_at=_required_ms(data, "created_at"),
            updated_at=_required_ms(data, "updated_at"),
            importance=_required_float(data, "importance"),
            confidence=_required_float(data, "confidence"),
            tags=_tags(data.get("tags")),
        )
    except MemoryValidationError as exc:
        raise MemoryFormatError(f"{path}: {exc}") from None

    if entry.id != expected_id:
        raise MemoryFormatError(
            f"{path}: 文件名 id {expected_id!r} 与 frontmatter id {entry.id!r} 不一致"
        )
    if entry.scope != scope:
        raise MemoryFormatError(
            f"{path}: 文件位于 {scope} 范围，但 frontmatter 声明为 {entry.scope}"
        )
    return entry


def _required_str(data: dict[str, object], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise MemoryFormatError(f"字段 {key} 必须是字符串")
    return value


def _required_kind(data: dict[str, object], key: str) -> MemoryKind:
    value = _required_str(data, key)
    if value not in ("preference", "fact", "decision", "lesson", "workflow"):
        raise MemoryFormatError(f"字段 {key} 的取值 {value!r} 不受支持")
    return value


def _required_scope(data: dict[str, object], key: str) -> MemoryScope:
    value = _required_str(data, key)
    if value not in ("user", "project", "session"):
        raise MemoryFormatError(f"字段 {key} 的取值 {value!r} 不受支持")
    return cast("MemoryScope", value)


def _required_float(data: dict[str, object], key: str) -> float:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MemoryFormatError(f"字段 {key} 必须是数字")
    return float(value)


def _required_ms(data: dict[str, object], key: str) -> int:
    value = data.get(key)
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise MemoryFormatError(f"字段 {key} 不是合法时间: {value!r}") from exc
    else:
        raise MemoryFormatError(f"字段 {key} 必须是时间")
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    try:
        return int(moment.timestamp() * 1_000)
    except (OverflowError, OSError, ValueError) as exc:
        raise MemoryFormatError(f"字段 {key} 超出可表示的时间范围") from exc


def _source(value: object) -> MemorySource:
    if not isinstance(value, dict):
        raise MemoryFormatError("字段 source 必须是映射")
    data = cast("dict[str, object]", value)
    kind = _required_str(data, "kind")
    if kind not in ("user", "agent"):
        raise MemoryFormatError(f"字段 source.kind 的取值 {kind!r} 不受支持")
    session_id = data.get("session_id")
    if session_id is not None and not isinstance(session_id, str):
        raise MemoryFormatError("字段 source.session_id 必须是字符串或 null")
    detail = data.get("detail", "")
    if not isinstance(detail, str):
        raise MemoryFormatError("字段 source.detail 必须是字符串")
    return MemorySource(
        kind="agent" if kind == "agent" else "user",
        session_id=session_id,
        detail=detail,
    )


def _tags(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise MemoryFormatError("字段 tags 必须是字符串数组")
    tags: list[str] = []
    for item in cast("list[object]", value):
        if not isinstance(item, str):
            raise MemoryFormatError("字段 tags 必须是字符串数组")
        tags.append(item)
    return tuple(tags)


def _iso(ms: int) -> str:
    moment = datetime.fromtimestamp(ms / 1_000, tz=UTC)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")
