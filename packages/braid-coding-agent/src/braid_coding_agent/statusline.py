"""状态栏字段：注册表、参数解析与纯文本拼接。

REPL 与 TUI 共用这一层。字段名、顺序与显示文本在这里定义，终端渲染只负责
宽度与颜色；同一个字段不会在两边叫两个名字。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

__all__ = [
    "DEFAULT_STATUS_FIELDS",
    "STATUS_FIELDS",
    "STATUS_FIELD_KEYS",
    "StatusField",
    "StatusLineValues",
    "format_token_count",
    "parse_status_fields",
    "render_status_line",
]


@dataclass(slots=True, frozen=True)
class StatusField:
    """状态栏的一个可选字段：键名与一句话说明。"""

    key: str
    summary: str


@dataclass(slots=True, frozen=True)
class StatusLineValues:
    """一次状态栏渲染需要的全部数值。缺省值让调用方只填自己有的字段。"""

    model: str
    context_percent: float
    cost: float = 0.0
    tool_count: int = 0
    permission: str = ""
    plan: str = ""
    background: int = 0
    used_tokens: int | None = None
    context_remaining: int | None = None
    context_window: int | None = None
    cache_hit: float | None = None


#: 默认显示顺序。前七项也是 ``/statusline`` 不带参数时展示的当前字段。
DEFAULT_STATUS_FIELDS: Final[tuple[str, ...]] = (
    "model",
    "context-used",
    "cost",
    "tools",
    "permission",
    "plan",
    "background",
)

#: 全部字段。默认字段排在最前，后面是可选的上下文细节。
STATUS_FIELDS: Final[tuple[StatusField, ...]] = (
    StatusField("model", "当前模型，provider/id"),
    StatusField("context-used", "上下文占用百分比"),
    StatusField("cost", "累计费用（美元）"),
    StatusField("tools", "可执行工具数量"),
    StatusField("permission", "权限模式"),
    StatusField("plan", "计划进度或规划模式"),
    StatusField("background", "后台子代理数量"),
    StatusField("context-remaining", "距离上下文窗口上限的剩余 token"),
    StatusField("context-window", "模型上下文窗口大小"),
    StatusField("used-tokens", "当前上下文已用 token"),
    StatusField("cache-hit", "输入侧缓存命中率"),
)

STATUS_FIELD_KEYS: Final[frozenset[str]] = frozenset(field.key for field in STATUS_FIELDS)

_SEPARATORS = re.compile(r"[,，、\s]+")


def parse_status_fields(text: str) -> tuple[str, ...]:
    """把用户输入解析成字段元组。

    逗号、中文逗号、顿号与空白都当分隔符。未知字段与重复字段直接报错：
    静默丢掉一个字段会让用户以为配置生效了。
    """
    names = tuple(name for name in _SEPARATORS.split(text.strip()) if name)
    if not names:
        raise ValueError("状态栏至少保留一个字段")
    unknown = [name for name in names if name not in STATUS_FIELD_KEYS]
    if unknown:
        raise ValueError(
            f"未知的状态栏字段：{'、'.join(unknown)}；"
            f"可用字段：{', '.join(field.key for field in STATUS_FIELDS)}"
        )
    duplicates = [name for name in dict.fromkeys(names) if names.count(name) > 1]
    if duplicates:
        raise ValueError(f"状态栏字段不能重复：{'、'.join(duplicates)}")
    return names


def format_token_count(value: int) -> str:
    """token 数的紧凑写法：一万二千三百写成 ``12.3k``。"""
    if abs(value) < 1_000:
        return str(value)
    if abs(value) < 1_000_000:
        return f"{value / 1_000:.1f}k"
    return f"{value / 1_000_000:.1f}M"


def render_status_line(
    values: StatusLineValues,
    fields: tuple[str, ...] | list[str],
    *,
    context_prefix: str = "",
) -> str:
    """按字段顺序拼出一行状态栏。

    :param context_prefix: 加在 ``context-used`` 前面的前缀。REPL 与 TUI 用
        ``"上下文 "`` 保留原有措辞，单独渲染这个字段时保持空串。
    """
    rendered = [
        text
        for key in fields
        if (text := _render_field(values, key, context_prefix=context_prefix))
    ]
    return " · ".join(rendered)


def _render_field(values: StatusLineValues, key: str, *, context_prefix: str) -> str:
    match key:
        case "model":
            return values.model
        case "context-used":
            return f"{context_prefix}{values.context_percent:.1f}%"
        case "cost":
            return f"${values.cost:.4f}"
        case "tools":
            return f"工具 {values.tool_count}"
        case "permission":
            return f"权限 {values.permission}" if values.permission else ""
        case "plan":
            return values.plan
        case "background":
            return f"后台 {values.background}" if values.background else ""
        case "used-tokens":
            if values.used_tokens is None:
                return ""
            return f"已用 {format_token_count(values.used_tokens)}"
        case "context-remaining":
            if values.context_remaining is None:
                return ""
            return f"剩余 {format_token_count(values.context_remaining)}"
        case "context-window":
            if values.context_window is None:
                return ""
            return f"窗口 {format_token_count(values.context_window)}"
        case "cache-hit":
            if values.cache_hit is None:
                return ""
            return f"缓存 {values.cache_hit:.1%}"
        case _:
            raise ValueError(f"未知的状态栏字段：{key}")
