"""``settings.json`` 的公共字段与 MCP 配置。

配置文件由 :mod:`braid_coding_agent.config` 统一读取；本模块只定义配置对象里
跨模块共享的 MCP 设置，避免 ``config``、``cli`` 与 ``mcp`` 之间互相导入。
服务器定义仍放在独立的 ``mcp.json``，这里只保存所有服务器共用的加载方式与预算。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from braid_ai.types import JsonValue

#: 文件名。位置是 ``agent_dir / SETTINGS_FILE_NAME``（默认 ``~/.braid/settings.json``）。
SETTINGS_FILE_NAME = "settings.json"

_MCP_KEYS = frozenset(
    {"loading", "tool_token_budget", "connect_timeout_s", "call_timeout_s", "cache"}
)


class SettingsError(ValueError):
    """``settings.json`` 的字段不合法。消息带字段路径，不带密钥值。"""


@dataclass(slots=True, frozen=True)
class McpSettings:
    """``settings.json`` 的 ``mcp`` 节：全局加载方式与预算。"""

    #: 默认把工具延迟加载。``eager`` 只适合工具很少且每次都要用的服务器。
    loading: Literal["lazy", "eager"] = "lazy"
    #: 延迟加载目录在系统提示词里的近似 Token 上限。0 表示不放目录。
    tool_token_budget: int = 4_000
    #: 建立连接与握手的上限。
    connect_timeout_s: float = 15.0
    #: 单次工具调用的默认上限；服务器条目里的 ``timeout`` 优先。
    call_timeout_s: float = 60.0
    #: 是否把发现结果写进 ``mcp_cache.json``，供 ``braid mcp get`` 与诊断使用。
    cache: bool = True


def parse_mcp_settings(
    value: JsonValue | None, *, where: str, base: McpSettings | None = None
) -> McpSettings:
    """解析 ``mcp`` 节，缺省字段沿用 ``base`` 里的值。"""
    if value is None:
        return base if base is not None else McpSettings()
    if not isinstance(value, dict):
        raise SettingsError(f"{where}: 必须是 JSON 对象")
    current = base if base is not None else McpSettings()
    unknown = sorted(set(value) - _MCP_KEYS)
    if unknown:
        raise SettingsError(
            f"{where}: 未知字段 {', '.join(unknown)}（可用: {', '.join(sorted(_MCP_KEYS))}）"
        )
    loading = value.get("loading", current.loading)
    if loading not in ("lazy", "eager"):
        raise SettingsError(f'{where}.loading: 只能是 "lazy" 或 "eager"')
    budget = value.get("tool_token_budget", current.tool_token_budget)
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
        raise SettingsError(f"{where}.tool_token_budget: 必须是非负整数")
    connect_timeout = value.get("connect_timeout_s", current.connect_timeout_s)
    if (
        isinstance(connect_timeout, bool)
        or not isinstance(connect_timeout, int | float)
        or connect_timeout <= 0
    ):
        raise SettingsError(f"{where}.connect_timeout_s: 必须是正数（秒）")
    call_timeout = value.get("call_timeout_s", current.call_timeout_s)
    if (
        isinstance(call_timeout, bool)
        or not isinstance(call_timeout, int | float)
        or call_timeout <= 0
    ):
        raise SettingsError(f"{where}.call_timeout_s: 必须是正数（秒）")
    cache = value.get("cache", current.cache)
    if not isinstance(cache, bool):
        raise SettingsError(f"{where}.cache: 必须是 true 或 false")
    return McpSettings(
        loading=loading,
        tool_token_budget=budget,
        connect_timeout_s=float(connect_timeout),
        call_timeout_s=float(call_timeout),
        cache=cache,
    )


__all__ = [
    "SETTINGS_FILE_NAME",
    "McpSettings",
    "SettingsError",
    "parse_mcp_settings",
]
