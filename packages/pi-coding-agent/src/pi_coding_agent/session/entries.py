"""会话条目：JSONL 会话文件里的一行，以及编码层自己的消息角色。

对应上游 ``pi/packages/coding-agent/src/core/session-manager.ts`` 的 entry 类型段
（1-197 行）与 ``core/messages.ts`` 的自定义消息段。分三块：

- **条目**（:data:`SessionEntry` 联合）：树节点，``id``/``parent_id``/``timestamp``
  是公共骨架，``type`` 判别具体条目。未知类型保成 :class:`UnknownEntry`——上游对
  条目类型零校验，新版本写出的条目在旧代码里仍是合法树节点，只是不贡献上下文。
- **编码层消息**（:class:`CustomMessage` 等）：只存在于 coding-agent 的转录角色，
  ``pi_ai`` 不认识它们；哪些能进模型由 S12 的 ``convert_to_llm`` 决定。
- **双向 wire 映射**：:func:`entry_to_wire` / :func:`entry_from_wire`。四种 LLM 角色
  的嵌套消息直接复用 :mod:`pi_ai.wire`，本模块只负责条目外壳。

时间纪律（S09 最容易踩的坑）：**条目**时间戳是 ISO 8601 UTC 字符串（带毫秒），
**消息内**时间戳是毫秒整数。:func:`iso_from_ms` / :func:`ms_from_iso` 是两个方向
的唯一出入口。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import ClassVar, Final, Literal

from pi_ai.types import (
    ImageContent,
    JsonValue,
    Message,
    SystemMessage,
    TextContent,
    Usage,
)
from pi_ai.wire import (
    WireError,
    content_to_wire,
    usage_from_wire,
    usage_to_wire,
    user_content_from_wire,
)
from pi_ai.wire import (
    message_from_wire as _llm_message_from_wire,
)
from pi_ai.wire import (
    message_to_wire as _llm_message_to_wire,
)

#: 当前会话文件版本。v1 线性 → v2 树 → v3 hookMessage 更名 custom。
CURRENT_SESSION_VERSION: Final[int] = 3


class SessionFormatError(ValueError):
    """会话文件内容不符合格式。

    与 :class:`pi_ai.wire.WireError` 的分工：WireError 管"消息形状"，
    SessionFormatError 管"文件结构"——坏行、缺头、条目缺 id、message 条目里
    出现投影角色等。
    """


# ------------------------------------------------------------------ 时间换算

_EPOCH: Final[datetime] = datetime(1970, 1, 1, tzinfo=UTC)


def iso_from_ms(ms: int) -> str:
    """毫秒整数 → ISO 8601 UTC（带毫秒、``Z`` 结尾），与 ``Date.toISOString()`` 同形。

    用 ``timedelta`` 做整数加法，绕开浮点秒换算的舍入误差。
    """
    moment = _EPOCH + timedelta(milliseconds=ms)
    return (
        f"{moment.year:04d}-{moment.month:02d}-{moment.day:02d}"
        f"T{moment.hour:02d}:{moment.minute:02d}:{moment.second:02d}"
        f".{moment.microsecond // 1000:03d}Z"
    )


def ms_from_iso(value: str) -> int:
    """ISO 8601 → 毫秒整数。naive 值按 UTC 处理。"""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise SessionFormatError(f"非法的条目时间戳: {value!r}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    delta = moment - _EPOCH
    return delta.days * 86_400_000 + delta.seconds * 1000 + delta.microseconds // 1000


# ------------------------------------------------------------- 编码层消息角色

#: ``str`` 或 ``TextContent | ImageContent`` 数组，user/custom 消息共用的内容形状。
type TextImageContent = str | list[TextContent | ImageContent]


@dataclass(slots=True, kw_only=True)
class CustomMessage:
    """扩展注入、参与模型上下文的消息（``role="custom"``）。

    对应上游 ``core/messages.ts`` 的 ``CustomMessage``。``content`` 是模型可见内容；
    ``display`` 只控制 UI 渲染；``details`` 只给扩展自己。从 wire 读入时
    ``customType`` 缺失按空串处理——v2 的 ``hookMessage`` 迁移后可能没有这个字段。
    """

    custom_type: str
    timestamp: int
    content: TextImageContent = ""
    display: bool = False
    details: JsonValue | None = None

    role: ClassVar[Literal["custom"]] = "custom"


@dataclass(slots=True, kw_only=True)
class BranchSummaryMessage:
    """分支摘要消息（``role="branchSummary"``）：离开一条分支时对被放弃路径的概括。"""

    summary: str
    from_id: str | None
    timestamp: int

    role: ClassVar[Literal["branchSummary"]] = "branchSummary"


@dataclass(slots=True, kw_only=True)
class CompactionSummaryMessage:
    """压缩摘要消息（``role="compactionSummary"``）：代替被压缩区间进入模型上下文。"""

    summary: str
    tokens_before: int
    timestamp: int

    role: ClassVar[Literal["compactionSummary"]] = "compactionSummary"


#: 能写进 ``message`` 条目的消息：四种 LLM 角色加 custom。
type StorableMessage = Message | CustomMessage

#: 投影（:func:`session_entry_to_context_messages`）能产出的消息。
type ProjectedMessage = Message | CustomMessage | BranchSummaryMessage | CompactionSummaryMessage


def agent_message_to_wire(message: StorableMessage) -> dict[str, JsonValue]:
    """转录消息 → wire。四种 LLM 角色交给 :mod:`pi_ai.wire`，custom 在这里处理。"""
    if isinstance(message, CustomMessage):
        wire: dict[str, JsonValue] = {
            "role": "custom",
            "customType": message.custom_type,
            "content": content_to_wire(message.content),
            "display": message.display,
            "timestamp": message.timestamp,
        }
        if message.details is not None:
            wire["details"] = message.details
        return wire
    return _llm_message_to_wire(message)


def agent_message_from_wire(data: Mapping[str, JsonValue]) -> StorableMessage:
    """wire → 转录消息。未知 role 抛 :class:`SessionFormatError`，静默跳过等于改上下文。"""
    if not isinstance(data, dict):
        raise SessionFormatError(f"message 必须是 JSON 对象，实际是 {type(data).__name__}")
    role = data.get("role")
    if role == "custom":
        raw_type = data.get("customType")
        raw_ts = data.get("timestamp")
        if raw_ts is None or isinstance(raw_ts, bool) or not isinstance(raw_ts, int):
            raise SessionFormatError(f"custom 消息缺少毫秒整数 timestamp: {raw_ts!r}")
        content = user_content_from_wire(data.get("content", ""), "custom.content")
        details = data.get("details")
        return CustomMessage(
            custom_type=raw_type if isinstance(raw_type, str) else "",
            timestamp=raw_ts,
            content=content,
            display=data.get("display") is True,
            details=details,
        )
    if role in ("branchSummary", "compactionSummary"):
        raise SessionFormatError(
            f"role={role!r} 是投影产生的消息，只能由对应条目生成，不能存进 message 条目"
        )
    try:
        return _llm_message_from_wire(data)
    except WireError as exc:
        raise SessionFormatError(f"message 条目无法读取: {exc}") from exc


# ---------------------------------------------------------------------- 条目


@dataclass(slots=True, kw_only=True)
class SessionHeader:
    """文件第一行：元数据，不在树上（没有 id/parentId）。"""

    id: str
    timestamp: str
    cwd: str
    #: v1 文件没有 version；其余固定为 :data:`CURRENT_SESSION_VERSION`。
    version: int | None = CURRENT_SESSION_VERSION
    parent_session: str | None = None
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    type: ClassVar[Literal["session"]] = "session"


@dataclass(slots=True, kw_only=True)
class SessionEntryBase:
    """除头之外所有条目的公共骨架。"""

    id: str
    parent_id: str | None
    timestamp: str
    #: 未来版本写入的未知字段，写回时原样合并（显式字段优先）。
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])


@dataclass(slots=True, kw_only=True)
class SessionMessageEntry(SessionEntryBase):
    """对话消息。``message`` 是 :data:`StorableMessage`。"""

    message: StorableMessage

    type: ClassVar[Literal["message"]] = "message"


@dataclass(slots=True, kw_only=True)
class ThinkingLevelChangeEntry(SessionEntryBase):
    """思考强度切换。"""

    thinking_level: str

    type: ClassVar[Literal["thinking_level_change"]] = "thinking_level_change"


@dataclass(slots=True, kw_only=True)
class ModelChangeEntry(SessionEntryBase):
    """模型切换。最新一条决定当前模型；助手消息会再覆盖它（见 projection）。"""

    provider: str
    model_id: str

    type: ClassVar[Literal["model_change"]] = "model_change"


@dataclass(slots=True, kw_only=True)
class UsageEntry(SessionEntryBase):
    """不进上下文的模型用量（如缓存预热），计入会话总量。"""

    kind: str
    provider: str
    model: str
    usage: Usage
    note: str | None = None

    type: ClassVar[Literal["usage"]] = "usage"


@dataclass(slots=True, kw_only=True)
class CompactionEntry(SessionEntryBase):
    """压缩条目：摘要 + 保留边界 + 当时的完整系统消息检查点。

    ``first_kept_entry_id`` 指向压缩后仍保留的第一条；保留none的压缩存自己的 id。
    """

    summary: str
    first_kept_entry_id: str
    tokens_before: int
    details: JsonValue | None = None
    usage: Usage | None = None
    from_hook: bool | None = None
    system_message: SystemMessage | None = None

    type: ClassVar[Literal["compaction"]] = "compaction"


@dataclass(slots=True, kw_only=True)
class BranchSummaryEntry(SessionEntryBase):
    """分支摘要条目。``parent_id`` 是新分支的起点，``from_id`` 是被放弃路径的叶子。"""

    from_id: str
    summary: str
    details: JsonValue | None = None
    usage: Usage | None = None
    from_hook: bool | None = None

    type: ClassVar[Literal["branch_summary"]] = "branch_summary"


@dataclass(slots=True, kw_only=True)
class CustomEntry(SessionEntryBase):
    """扩展状态条目。不进模型上下文。"""

    custom_type: str
    data: JsonValue | None = None

    type: ClassVar[Literal["custom"]] = "custom"


@dataclass(slots=True, kw_only=True)
class CustomMessageEntry(SessionEntryBase):
    """扩展注入消息条目。参与模型上下文（投影成 :class:`CustomMessage`）。"""

    custom_type: str
    content: TextImageContent = ""
    display: bool = False
    details: JsonValue | None = None

    type: ClassVar[Literal["custom_message"]] = "custom_message"


@dataclass(slots=True, kw_only=True)
class ContextReplacement:
    """context_edit 的替换内容。``content`` 只换内容，角色与元数据保留。"""

    content: TextImageContent


@dataclass(slots=True, kw_only=True)
class ContextEditEntry(SessionEntryBase):
    """对早前条目的追加式编辑：只改此后模型上下文里的样子，不动原始条目。

    ``replacement`` 为 ``None`` 表示从上下文里省略目标。
    """

    target_id: str
    replacement: ContextReplacement | None

    type: ClassVar[Literal["context_edit"]] = "context_edit"


@dataclass(slots=True, kw_only=True)
class LabelEntry(SessionEntryBase):
    """用户书签。``label`` 为 ``None`` 表示清除（wire 里省略该键，与上游一致）。"""

    target_id: str
    label: str | None = None

    type: ClassVar[Literal["label"]] = "label"


@dataclass(slots=True, kw_only=True)
class SessionInfoEntry(SessionEntryBase):
    """会话元数据（如显示名）。"""

    name: str | None = None

    type: ClassVar[Literal["session_info"]] = "session_info"


@dataclass(slots=True, kw_only=True)
class UnknownEntry(SessionEntryBase):
    """未知类型的条目。

    上游对条目类型零校验：未来版本写出的新条目在旧代码里仍是合法树节点，只是
    不贡献上下文。Python 必须显式建模才能保住树结构；``raw`` 保留原始 wire，
    写回时原样输出。``type`` 是实例字段——每个 UnknownEntry 的判别值不同。
    """

    type: str
    raw: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])


#: 树上的条目联合。
type SessionEntry = (
    SessionMessageEntry
    | ThinkingLevelChangeEntry
    | ModelChangeEntry
    | UsageEntry
    | CompactionEntry
    | BranchSummaryEntry
    | CustomEntry
    | CustomMessageEntry
    | ContextEditEntry
    | LabelEntry
    | SessionInfoEntry
    | UnknownEntry
)

#: 文件条目 = 头 + 树条目。
type FileEntry = SessionHeader | SessionEntry


#: 各条目类型的已知 wire 键。不在表里的键进 ``extra``，写回时合并。
_ENTRY_BASE_KEYS: Final[frozenset[str]] = frozenset({"type", "id", "parentId", "timestamp"})
_HEADER_KEYS: Final[frozenset[str]] = frozenset(
    {"type", "version", "id", "timestamp", "cwd", "parentSession"}
)
_KNOWN_ENTRY_KEYS: Final[dict[str, frozenset[str]]] = {
    "message": _ENTRY_BASE_KEYS | {"message"},
    "thinking_level_change": _ENTRY_BASE_KEYS | {"thinkingLevel"},
    "model_change": _ENTRY_BASE_KEYS | {"provider", "modelId"},
    "usage": _ENTRY_BASE_KEYS | {"kind", "provider", "model", "usage", "note"},
    "compaction": _ENTRY_BASE_KEYS
    | {
        "summary",
        "firstKeptEntryId",
        "tokensBefore",
        "details",
        "usage",
        "fromHook",
        "systemMessage",
    },
    "branch_summary": _ENTRY_BASE_KEYS | {"fromId", "summary", "details", "usage", "fromHook"},
    "custom": _ENTRY_BASE_KEYS | {"customType", "data"},
    "custom_message": _ENTRY_BASE_KEYS | {"customType", "content", "display", "details"},
    "context_edit": _ENTRY_BASE_KEYS | {"targetId", "replacement"},
    "label": _ENTRY_BASE_KEYS | {"targetId", "label"},
    "session_info": _ENTRY_BASE_KEYS | {"name"},
}


# ------------------------------------------------------------------ wire 映射


def entry_to_wire(entry: FileEntry) -> dict[str, JsonValue]:
    """条目 → wire JSON。``None`` 字段省略（``replacement`` 除外：null 是显式语义）。"""
    if isinstance(entry, SessionHeader):
        wire: dict[str, JsonValue] = {
            "type": "session",
            "id": entry.id,
            "timestamp": entry.timestamp,
            "cwd": entry.cwd,
        }
        if entry.version is not None:
            wire["version"] = entry.version
        if entry.parent_session is not None:
            wire["parentSession"] = entry.parent_session
        _merge_extra(wire, entry.extra)
        return wire
    if isinstance(entry, UnknownEntry):
        return dict(entry.raw)

    data: dict[str, JsonValue] = {
        "type": entry.type,
        "id": entry.id,
        "parentId": entry.parent_id,
        "timestamp": entry.timestamp,
    }
    match entry:
        case SessionMessageEntry():
            data["message"] = agent_message_to_wire(entry.message)
        case ThinkingLevelChangeEntry():
            data["thinkingLevel"] = entry.thinking_level
        case ModelChangeEntry():
            data["provider"] = entry.provider
            data["modelId"] = entry.model_id
        case UsageEntry():
            data["kind"] = entry.kind
            data["provider"] = entry.provider
            data["model"] = entry.model
            data["usage"] = usage_to_wire(entry.usage)
            if entry.note is not None:
                data["note"] = entry.note
        case CompactionEntry():
            data["summary"] = entry.summary
            data["firstKeptEntryId"] = entry.first_kept_entry_id
            data["tokensBefore"] = entry.tokens_before
            if entry.details is not None:
                data["details"] = entry.details
            if entry.usage is not None:
                data["usage"] = usage_to_wire(entry.usage)
            if entry.from_hook is not None:
                data["fromHook"] = entry.from_hook
            if entry.system_message is not None:
                data["systemMessage"] = _llm_message_to_wire(entry.system_message)
        case BranchSummaryEntry():
            data["fromId"] = entry.from_id
            data["summary"] = entry.summary
            if entry.details is not None:
                data["details"] = entry.details
            if entry.usage is not None:
                data["usage"] = usage_to_wire(entry.usage)
            if entry.from_hook is not None:
                data["fromHook"] = entry.from_hook
        case CustomEntry():
            data["customType"] = entry.custom_type
            if entry.data is not None:
                data["data"] = entry.data
        case CustomMessageEntry():
            data["customType"] = entry.custom_type
            data["content"] = content_to_wire(entry.content)
            data["display"] = entry.display
            if entry.details is not None:
                data["details"] = entry.details
        case ContextEditEntry():
            data["targetId"] = entry.target_id
            # 上游显式写 null 表示"省略目标"，与键缺失不同。
            data["replacement"] = (
                None
                if entry.replacement is None
                else {"content": content_to_wire(entry.replacement.content)}
            )
        case LabelEntry():
            data["targetId"] = entry.target_id
            if entry.label is not None:
                data["label"] = entry.label
        case SessionInfoEntry():
            if entry.name is not None:
                data["name"] = entry.name
    _merge_extra(data, entry.extra)
    return data


def entry_from_wire(data: Mapping[str, JsonValue]) -> FileEntry:
    """wire JSON → 条目。读严格：缺 id/时间戳、非法字段都抛 :class:`SessionFormatError`。"""
    if not isinstance(data, dict):
        raise SessionFormatError(f"条目必须是 JSON 对象，实际是 {type(data).__name__}")
    entry_type = data.get("type")
    if not isinstance(entry_type, str):
        raise SessionFormatError(f"条目缺少 type 字段: {data!r}")

    if entry_type == "session":
        return _header_from_wire(data)

    if entry_type not in _KNOWN_ENTRY_KEYS:
        # 未知条目类型：保留为树节点（与上游零校验一致），不贡献上下文。
        return UnknownEntry(
            id=_req_str(data, "id", entry_type),
            parent_id=_opt_parent(data, entry_type),
            timestamp=_req_str(data, "timestamp", entry_type),
            type=entry_type,
            raw=dict(data),
        )

    entry_id = _req_str(data, "id", entry_type)
    parent_id = _opt_parent(data, entry_type)
    timestamp = _req_str(data, "timestamp", entry_type)
    extra = {key: value for key, value in data.items() if key not in _KNOWN_ENTRY_KEYS[entry_type]}

    match entry_type:
        case "message":
            raw_message = data.get("message")
            if not isinstance(raw_message, dict):
                raise SessionFormatError("message 条目缺少 message 对象")
            return SessionMessageEntry(
                id=entry_id,
                parent_id=parent_id,
                timestamp=timestamp,
                extra=extra,
                message=agent_message_from_wire(raw_message),
            )
        case "thinking_level_change":
            return ThinkingLevelChangeEntry(
                id=entry_id,
                parent_id=parent_id,
                timestamp=timestamp,
                extra=extra,
                thinking_level=_req_str(data, "thinkingLevel", entry_type),
            )
        case "model_change":
            return ModelChangeEntry(
                id=entry_id,
                parent_id=parent_id,
                timestamp=timestamp,
                extra=extra,
                provider=_req_str(data, "provider", entry_type),
                model_id=_req_str(data, "modelId", entry_type),
            )
        case "usage":
            raw_note = data.get("note")
            return UsageEntry(
                id=entry_id,
                parent_id=parent_id,
                timestamp=timestamp,
                extra=extra,
                kind=_req_str(data, "kind", entry_type),
                provider=_req_str(data, "provider", entry_type),
                model=_req_str(data, "model", entry_type),
                usage=usage_from_wire(data["usage"]) if data.get("usage") is not None else Usage(),
                note=raw_note if isinstance(raw_note, str) else None,
            )
        case "compaction":
            raw_system = data.get("systemMessage")
            system_message: SystemMessage | None = None
            if isinstance(raw_system, dict):
                parsed_system = _llm_message_from_wire(raw_system)
                if not isinstance(parsed_system, SystemMessage):
                    raise SessionFormatError("compaction.systemMessage 必须是 system 角色消息")
                system_message = parsed_system
            raw_hook = data.get("fromHook")
            return CompactionEntry(
                id=entry_id,
                parent_id=parent_id,
                timestamp=timestamp,
                extra=extra,
                summary=_req_str(data, "summary", entry_type),
                first_kept_entry_id=_req_str(data, "firstKeptEntryId", entry_type),
                tokens_before=_req_int(data, "tokensBefore", entry_type),
                details=data.get("details"),
                usage=usage_from_wire(data["usage"]) if data.get("usage") is not None else None,
                from_hook=raw_hook if isinstance(raw_hook, bool) else None,
                system_message=system_message,
            )
        case "branch_summary":
            raw_from = data.get("fromId")
            raw_hook = data.get("fromHook")
            return BranchSummaryEntry(
                id=entry_id,
                parent_id=parent_id,
                timestamp=timestamp,
                extra=extra,
                from_id=raw_from if isinstance(raw_from, str) else "",
                summary=_req_str(data, "summary", entry_type),
                details=data.get("details"),
                usage=usage_from_wire(data["usage"]) if data.get("usage") is not None else None,
                from_hook=raw_hook if isinstance(raw_hook, bool) else None,
            )
        case "custom":
            return CustomEntry(
                id=entry_id,
                parent_id=parent_id,
                timestamp=timestamp,
                extra=extra,
                custom_type=_req_str(data, "customType", entry_type),
                data=data.get("data"),
            )
        case "custom_message":
            return CustomMessageEntry(
                id=entry_id,
                parent_id=parent_id,
                timestamp=timestamp,
                extra=extra,
                custom_type=_req_str(data, "customType", entry_type),
                content=user_content_from_wire(data.get("content", ""), "custom_message.content"),
                display=data.get("display") is True,
                details=data.get("details"),
            )
        case "context_edit":
            raw_replacement = data.get("replacement")
            replacement: ContextReplacement | None
            if raw_replacement is None:
                replacement = None
            elif isinstance(raw_replacement, dict):
                replacement = ContextReplacement(
                    content=user_content_from_wire(
                        raw_replacement.get("content"), "context_edit.replacement.content"
                    )
                )
            else:
                raise SessionFormatError("context_edit.replacement 必须是 null 或 {content}")
            return ContextEditEntry(
                id=entry_id,
                parent_id=parent_id,
                timestamp=timestamp,
                extra=extra,
                target_id=_req_str(data, "targetId", entry_type),
                replacement=replacement,
            )
        case "label":
            raw_label = data.get("label")
            return LabelEntry(
                id=entry_id,
                parent_id=parent_id,
                timestamp=timestamp,
                extra=extra,
                target_id=_req_str(data, "targetId", entry_type),
                label=raw_label if isinstance(raw_label, str) else None,
            )
        case "session_info":
            raw_name = data.get("name")
            return SessionInfoEntry(
                id=entry_id,
                parent_id=parent_id,
                timestamp=timestamp,
                extra=extra,
                name=raw_name if isinstance(raw_name, str) else None,
            )
        case _:
            raise SessionFormatError(f"不可到达的条目类型: {entry_type!r}")


def _header_from_wire(data: Mapping[str, JsonValue]) -> SessionHeader:
    session_id = data.get("id")
    if not isinstance(session_id, str) or not session_id:
        raise SessionFormatError(f"session 头缺少 id: {data!r}")
    timestamp = data.get("timestamp")
    if not isinstance(timestamp, str):
        raise SessionFormatError("session 头缺少 ISO timestamp")
    cwd = data.get("cwd", "")
    if not isinstance(cwd, str):
        raise SessionFormatError("session 头的 cwd 必须是字符串")
    raw_version = data.get("version")
    version: int | None
    if raw_version is None:
        version = None
    elif isinstance(raw_version, int) and not isinstance(raw_version, bool):
        version = raw_version
    else:
        raise SessionFormatError(f"session 头 version 非法: {raw_version!r}")
    parent = data.get("parentSession")
    return SessionHeader(
        id=session_id,
        timestamp=timestamp,
        cwd=cwd,
        version=version,
        parent_session=parent if isinstance(parent, str) else None,
        extra={key: value for key, value in data.items() if key not in _HEADER_KEYS},
    )


def _req_str(data: Mapping[str, JsonValue], key: str, entry_type: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise SessionFormatError(f"{entry_type}.{key} 必须是字符串，实际是 {value!r}")
    return value


def _req_int(data: Mapping[str, JsonValue], key: str, entry_type: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise SessionFormatError(f"{entry_type}.{key} 必须是整数，实际是 {value!r}")
    return value


def _opt_parent(data: Mapping[str, JsonValue], entry_type: str) -> str | None:
    value = data.get("parentId")
    if value is None:
        return None
    if not isinstance(value, str):
        raise SessionFormatError(f"{entry_type}.parentId 必须是字符串或 null，实际是 {value!r}")
    return value


def _merge_extra(wire: dict[str, JsonValue], extra: Mapping[str, JsonValue]) -> None:
    """合并未知字段。显式字段优先——即使 extra 里被塞了同名键也不覆盖。"""
    for key, value in extra.items():
        if key not in wire:
            wire[key] = value


# -------------------------------------------------------------------- 投影


def session_entry_to_context_messages(entry: SessionEntry) -> list[ProjectedMessage]:
    """单个条目 → 投影消息。

    未知条目与状态条目（custom/label/usage/context_edit/session_info）不贡献消息。
    上游对旧文件里 content 为 null 的消息做归一化；本模块的 wire 映射读入时已给
    缺省形状，这里不再处理 null。
    """
    match entry:
        case SessionMessageEntry():
            return [entry.message]
        case CustomMessageEntry():
            return [
                CustomMessage(
                    custom_type=entry.custom_type,
                    timestamp=ms_from_iso(entry.timestamp),
                    content=entry.content,
                    display=entry.display,
                    details=entry.details,
                )
            ]
        case BranchSummaryEntry():
            if not entry.summary:
                return []
            return [
                BranchSummaryMessage(
                    summary=entry.summary,
                    from_id=entry.from_id,
                    timestamp=ms_from_iso(entry.timestamp),
                )
            ]
        case CompactionEntry():
            summary = CompactionSummaryMessage(
                summary=entry.summary,
                tokens_before=entry.tokens_before,
                timestamp=ms_from_iso(entry.timestamp),
            )
            if entry.system_message is not None:
                return [entry.system_message, summary]
            return [summary]
        case _:
            return []


__all__ = [
    "CURRENT_SESSION_VERSION",
    "BranchSummaryEntry",
    "BranchSummaryMessage",
    "CompactionEntry",
    "CompactionSummaryMessage",
    "ContextEditEntry",
    "ContextReplacement",
    "CustomEntry",
    "CustomMessage",
    "CustomMessageEntry",
    "FileEntry",
    "LabelEntry",
    "ModelChangeEntry",
    "ProjectedMessage",
    "SessionEntry",
    "SessionEntryBase",
    "SessionFormatError",
    "SessionHeader",
    "SessionInfoEntry",
    "SessionMessageEntry",
    "StorableMessage",
    "TextImageContent",
    "ThinkingLevelChangeEntry",
    "UnknownEntry",
    "UsageEntry",
    "agent_message_from_wire",
    "agent_message_to_wire",
    "entry_from_wire",
    "entry_to_wire",
    "iso_from_ms",
    "ms_from_iso",
    "session_entry_to_context_messages",
]
