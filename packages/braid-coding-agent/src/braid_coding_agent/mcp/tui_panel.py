"""TUI 的 MCP 管理面板：服务器列表、服务器详情、工具 Schema 与调用历史。

这一层只维护层级、光标与滚动位置，并从 :class:`McpRuntime` 读取只读快照。
渲染交给 TUI 的内容块，按键在 :mod:`braid_coding_agent.modes.tui` 接线。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal

from braid_coding_agent.mcp.catalog import ToolEntry, estimate_tokens
from braid_coding_agent.mcp.runtime import McpRuntime, McpServerStatus

type McpPanelLevel = Literal["servers", "server", "schema", "history"]
type McpPanelVerb = Literal["toggle", "reconnect", "refresh", "reload"]

#: 服务器详情里排在最前面的管理动作行数。
_ACTION_ROWS = 5


@dataclass(slots=True, frozen=True)
class McpPanelView:
    """一帧可直接交给渲染层的内容。``selected`` 是 ``lines`` 里的高亮下标。"""

    title: str
    lines: tuple[str, ...]
    selected: int = -1
    hint: str = ""
    message: str = ""


@dataclass(slots=True, frozen=True)
class McpPanelAction:
    """面板发起的异步动作，由 TUI 调用运行时执行。"""

    verb: McpPanelVerb
    server: str | None = None


@dataclass(slots=True, frozen=True)
class _Row:
    kind: Literal["server", "action", "tool"]
    label: str
    value: str


class McpPanel:
    """MCP 管理面板的状态机。"""

    def __init__(self, runtime: McpRuntime | None) -> None:
        self._runtime = runtime
        self._level: McpPanelLevel = "servers"
        self._server: str | None = None
        self._tool: str | None = None
        self._cursor = 0
        self._scroll = 0
        self._message = ""

    @property
    def level(self) -> McpPanelLevel:
        return self._level

    @property
    def server(self) -> str | None:
        return self._server

    @property
    def tool(self) -> str | None:
        return self._tool

    def view(self, capacity: int) -> McpPanelView:
        """按终端可容纳的行数截取当前层级的内容。"""
        body, selected = self._body()
        hint = self._hint()
        size = max(3, capacity)
        if len(body) <= size:
            lines = body
            index = selected
        else:
            start = min(self._scroll, len(body) - size) if selected < 0 else selected - size // 2
            start = max(0, min(start, len(body) - size))
            lines = body[start : start + size]
            index = selected - start if selected >= 0 else -1
            hint = f"{hint} · 第 {start + 1}-{start + size}/{len(body)} 行"
        return McpPanelView(
            title=self._title(),
            lines=tuple(lines),
            selected=index,
            hint=hint,
            message=self._message,
        )

    def move(self, delta: int) -> None:
        """列表内移动光标；Schema 与历史视图里改为滚动。"""
        if self._level in ("schema", "history"):
            self._scroll = max(0, self._scroll + delta)
            return
        rows = self._rows()
        if not rows:
            self._cursor = 0
            return
        self._cursor = (self._cursor + delta) % len(rows)

    def page(self, delta: int, size: int) -> None:
        """整页翻动。``size`` 是当前可见行数。"""
        step = max(1, size)
        if self._level in ("schema", "history"):
            self._scroll = max(0, self._scroll + delta * step)
            return
        rows = self._rows()
        if not rows:
            return
        self._cursor = max(0, min(len(rows) - 1, self._cursor + delta * step))

    def back(self) -> bool:
        """返回上一层。已经位于服务器列表时返回 ``False``，由 TUI 关闭浮层。"""
        if self._level == "schema":
            self._level = "server"
            self._tool = None
            self._scroll = 0
            self._message = ""
            return True
        if self._level in ("server", "history"):
            self._level = "servers"
            self._server = None
            self._scroll = 0
            self._message = ""
            return True
        return False

    def activate(self) -> McpPanelAction | None:
        """Enter：进入下一层，或返回需要运行时执行的动作。"""
        row = self._current_row()
        if row is None:
            return None
        if self._level == "servers" and row.kind == "server":
            self._server = row.value
            self._level = "server"
            # 默认落在第一个工具上：进入详情后按 Enter 打开 Schema，
            # 不会误触顶部的断开与重连动作。
            self._cursor = _ACTION_ROWS if len(self._rows()) > _ACTION_ROWS else 0
            self._message = ""
            return None
        if self._level != "server":
            return None
        if row.kind == "tool":
            self._tool = row.value
            self._level = "schema"
            self._scroll = 0
            self._message = ""
            return None
        match row.value:
            case "toggle":
                return McpPanelAction("toggle", self._server)
            case "reconnect":
                return McpPanelAction("reconnect", self._server)
            case "refresh":
                return McpPanelAction("refresh", self._server)
            case "history":
                self._level = "history"
                self._scroll = 0
                self._message = ""
                return None
            case "back":
                self.back()
            case _:
                pass
        return None

    def shortcut(self, key: str) -> McpPanelAction | None:
        """单键操作。返回动作时由 TUI 异步执行，其余情况面板已就地更新。"""
        if self._runtime is None:
            return None
        if key == "L":
            return McpPanelAction("reload")
        if self._level == "schema":
            if key == "l":
                self._load(self._tool)
            return None
        if self._level == "history":
            return None
        server = self._active_server()
        if server is None:
            return None
        match key:
            case "e":
                return McpPanelAction("toggle", server)
            case "r":
                return McpPanelAction("reconnect", server)
            case "f":
                return McpPanelAction("refresh", server)
            case "h":
                self._level = "history"
                self._server = server
                self._scroll = 0
                self._message = ""
                return None
            case "l":
                row = self._current_row()
                if row is not None and row.kind == "tool":
                    self._load(row.value)
            case _:
                pass
        return None

    def set_message(self, text: str) -> None:
        self._message = text

    def refresh(self) -> None:
        """配置重载或连接状态变化后，丢弃已经不存在的服务器与工具。"""
        if self._runtime is None:
            self._level = "servers"
            self._server = None
            self._tool = None
            return
        names = {status.name for status in self._runtime.statuses()}
        if self._server is not None and self._server not in names:
            self._level = "servers"
            self._server = None
            self._tool = None
        if self._tool is not None and self._runtime.catalog.get(self._tool) is None:
            self._level = "server" if self._level == "schema" else self._level
            self._tool = None
        self._cursor = min(self._cursor, max(0, len(self._rows()) - 1))
        self._scroll = max(0, self._scroll)

    def _active_server(self) -> str | None:
        if self._level == "server":
            return self._server
        row = self._current_row()
        if row is not None and row.kind == "server":
            return row.value
        return None

    def _load(self, provider_name: str | None) -> None:
        if provider_name is None or self._runtime is None:
            return
        entry = self._runtime.catalog.get(provider_name)
        if entry is None:
            self._message = f"未知工具：{provider_name}"
            return
        if entry.loading == "eager":
            self._message = f"{provider_name} 是预加载工具，已经可用"
            return
        self._runtime.load_tool(provider_name)
        self._message = f"已载入 {provider_name}，下一回合模型可见"

    def _current_row(self) -> _Row | None:
        rows = self._rows()
        if not rows:
            return None
        return rows[min(self._cursor, len(rows) - 1)]

    def _body(self) -> tuple[list[str], int]:
        runtime = self._runtime
        if runtime is None:
            return (
                [
                    "没有配置 MCP 服务器。",
                    "",
                    "在 ~/.braid/mcp.json 或 <工作目录>/.braid/mcp.json 添加服务器，",
                    "再用 `braid mcp reload` 或重启会话。",
                ],
                -1,
            )
        if self._level == "schema":
            return self._schema_body()
        if self._level == "history":
            return self._history_body()
        rows = self._rows()
        header = self._header()
        if not rows:
            return [*header, "  没有可选项"], -1
        index = min(self._cursor, len(rows) - 1)
        if self._level == "server":
            actions = rows[:_ACTION_ROWS]
            tools = rows[_ACTION_ROWS:]
            body = [
                *header,
                "动作",
                *(row.label for row in actions),
                "",
                f"工具（{len(tools)}）",
                *(row.label for row in tools),
            ]
            if index < _ACTION_ROWS:
                selected = len(header) + 1 + index
            else:
                selected = len(header) + 1 + _ACTION_ROWS + 2 + (index - _ACTION_ROWS)
            return body, selected
        return [*header, *(row.label for row in rows)], len(header) + index

    def _header(self) -> list[str]:
        runtime = self._runtime
        if runtime is None:
            return []
        if self._level == "servers":
            statuses = runtime.statuses()
            lazy = sum(1 for entry in runtime.catalog.entries if entry.loading == "lazy")
            return [
                f"{len(statuses)} 个服务器 · 默认加载 {runtime.settings.loading} · "
                f"工具 {len(runtime.catalog.entries)} 个（延迟 {lazy}）",
                "",
            ]
        server = self._server
        if server is None:
            return []
        status = runtime.status(server)
        connection = runtime.connection(server)
        config = connection.config
        lines = [
            f"{status.name} [{status.transport}]  {status.state}",
            f"地址：{config.endpoint}",
            f"启用：{'是' if config.enabled else '否'} · "
            f"信任：{'是' if config.trusted else '否'} · "
            f"调用超时 {connection.call_timeout_s:g} 秒",
            f"工具 {status.tool_count} · 资源 {status.resource_count} · "
            f"提示词 {status.prompt_count}",
        ]
        if status.error:
            lines.append(f"最近错误：{_one_line(status.error)}")
        if status.state == "needs_auth":
            lines.append(f"认证：在终端运行 braid mcp login {status.name}")
        lines.append("")
        return lines

    def _schema_body(self) -> tuple[list[str], int]:
        runtime = self._runtime
        assert runtime is not None
        entry = runtime.catalog.get(self._tool) if self._tool else None
        if entry is None:
            return [f"未知工具：{self._tool or '（未选择）'}"], -1
        loaded = entry.provider_name in runtime.loaded_tools
        lines = [
            entry.provider_name,
            f"服务器：{entry.server} · 远端名称：{entry.tool.name} · "
            f"加载：{entry.loading} · 已载入：{'是' if loaded else '否'}",
            "",
            entry.tool.description or "（没有描述）",
            "",
            "参数 Schema：",
        ]
        lines.extend(json.dumps(entry.tool.input_schema, ensure_ascii=False, indent=2).splitlines())
        tokens = estimate_tokens(json.dumps(entry.tool.input_schema, ensure_ascii=False))
        lines.extend(("", f"Schema 约 {tokens} Token"))
        return lines, -1

    def _history_body(self) -> tuple[list[str], int]:
        runtime = self._runtime
        assert runtime is not None
        records = runtime.history()
        if self._server is not None and self._level == "history":
            records = [record for record in records if record.server == self._server]
        if not records:
            return ["还没有工具调用记录"], -1
        lines = [f"最近的 MCP 调用（{len(records)} 条）", ""]
        for record in records:
            marker = "错误" if record.is_error else "完成"
            lines.append(
                f"{record.at}  {record.server}/{record.tool}  {marker}  "
                f"{record.duration_ms:.0f} 毫秒"
            )
            lines.append(f"  参数：{_one_line(record.arguments)}")
            lines.append(f"  结果：{_one_line(record.result)}")
            lines.append("")
        return lines[:-1], -1

    def _rows(self) -> list[_Row]:
        runtime = self._runtime
        if runtime is None:
            return []
        if self._level == "servers":
            return [
                _Row("server", _server_line(status), status.name) for status in runtime.statuses()
            ]
        if self._level == "server" and self._server is not None:
            status = runtime.status(self._server)
            rows = [
                _Row(
                    "action",
                    "启用并连接" if status.state == "disabled" else "断开并禁用",
                    "toggle",
                ),
                _Row("action", "重新连接", "reconnect"),
                _Row("action", "刷新能力", "refresh"),
                _Row("action", "查看调用历史", "history"),
                _Row("action", "返回服务器列表", "back"),
            ]
            loaded = runtime.loaded_tools
            rows.extend(
                _Row(
                    "tool",
                    _tool_line(entry, loaded=entry.provider_name in loaded),
                    entry.provider_name,
                )
                for entry in runtime.catalog.by_server(self._server)
            )
            return rows
        return []

    def _title(self) -> str:
        if self._level == "server":
            return f"MCP 服务器 · {self._server}"
        if self._level == "schema":
            entry = self._runtime.catalog.get(self._tool) if self._runtime and self._tool else None
            return f"MCP 工具 · {entry.tool.name if entry is not None else self._tool}"
        if self._level == "history":
            return f"MCP 调用历史 · {self._server}" if self._server else "MCP 调用历史"
        return "MCP 服务器"

    def _hint(self) -> str:
        if self._level == "servers":
            return "↑↓ 移动 · Enter 详情 · e 启停 · r 重连 · f 刷新 · h 历史 · L 重载 · Esc 关闭"
        if self._level == "server":
            return "↑↓ 移动 · Enter 执行 · e 启停 · r 重连 · f 刷新 · h 历史 · l 载入 · Esc 返回"
        if self._level == "schema":
            return "↑↓ 滚动 · PgUp/PgDn 翻页 · l 载入 · Esc 返回"
        return "↑↓ 滚动 · PgUp/PgDn 翻页 · Esc 返回"


def _server_line(status: McpServerStatus) -> str:
    error = " · 最近错误" if status.error else ""
    return (
        f"{status.name:<16} {status.transport:<5} {status.state:<12} "
        f"{status.tool_count:>2} 工具{error}"
    )


def _tool_line(entry: ToolEntry, *, loaded: bool) -> str:
    marks = [entry.loading]
    if entry.loading == "lazy":
        marks.append("已载入" if loaded else "未载入")
    description = _one_line(entry.tool.description or "")
    suffix = f" — {description}" if description else ""
    return f"  {entry.provider_name}  [{' · '.join(marks)}]{suffix}"


def _one_line(text: str) -> str:
    return " ".join(text.split())


__all__ = ["McpPanel", "McpPanelAction", "McpPanelLevel", "McpPanelView"]
