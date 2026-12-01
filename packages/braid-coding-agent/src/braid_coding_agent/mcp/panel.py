"""``/mcp`` 面板：查看服务器状态、工具 Schema、调用历史与管理连接。

面板是一组纯文本行。REPL 直接逐行打印，TUI 交给 Markdown 渲染器；两条路径
共用同一份格式化逻辑，避免同一个状态在两种界面里显示成不同的样子。
"""

from __future__ import annotations

import json

from braid_coding_agent.mcp.catalog import ToolEntry, estimate_tokens
from braid_coding_agent.mcp.runtime import McpRuntime, McpServerStatus

USAGE = """用法：/mcp [子命令]
  /mcp                          服务器状态与工具数量
  /mcp show <服务器>             配置、能力与最近错误
  /mcp tools [服务器]            工具目录与加载方式
  /mcp schema <工具>             完整参数 Schema
  /mcp load <工具>               载入一个延迟加载的工具
  /mcp history [条数]            最近的工具调用
  /mcp enable <服务器>           连接并启用
  /mcp disable <服务器>          断开并撤下工具
  /mcp reconnect <服务器>        断开后重新连接
  /mcp refresh <服务器>          重新发现工具、资源与提示词
  /mcp reload                    重新读取两份 mcp.json 并重连"""


async def run_panel(runtime: McpRuntime | None, args: str) -> str:
    """执行一条 ``/mcp`` 命令并返回要显示的文本。"""
    if runtime is None:
        return "没有配置 MCP 服务器（~/.braid/mcp.json 或 <工作目录>/.braid/mcp.json）"
    words = args.split()
    if not words:
        return render_overview(runtime)
    verb, rest = words[0], words[1:]
    if verb in ("list", "status"):
        return render_overview(runtime)
    if verb == "show":
        if not rest:
            return "用法：/mcp show <服务器>"
        return render_server(runtime, rest[0])
    if verb == "tools":
        return render_tools(runtime, rest[0] if rest else None)
    if verb == "schema":
        if not rest:
            return "用法：/mcp schema <工具名>"
        return render_schema(runtime, rest[0])
    if verb == "load":
        if not rest:
            return "用法：/mcp load <工具名>"
        try:
            entry = runtime.load_tool(rest[0])
        except KeyError as error:
            return _key_error(error)
        return f"已载入 {entry.provider_name}（{entry.server} / {entry.tool.name}）"
    if verb == "history":
        limit: int | None = None
        if rest:
            try:
                limit = max(1, int(rest[0]))
            except ValueError:
                return "用法：/mcp history [条数]"
        return render_history(runtime, limit)
    if verb in ("enable", "disable", "reconnect", "refresh"):
        if not rest:
            return f"用法：/mcp {verb} <服务器>"
        try:
            status = await getattr(runtime, verb)(rest[0])
        except KeyError as error:
            return _key_error(error)
        return _status_line(status) + _error_line(status)
    if verb == "reload":
        await runtime.reload()
        return "已重新读取配置。\n\n" + render_overview(runtime)
    return USAGE


def render_overview(runtime: McpRuntime) -> str:
    """服务器列表、状态与目录规模。"""
    statuses = runtime.statuses()
    if not statuses:
        return "没有配置 MCP 服务器（~/.braid/mcp.json 或 <工作目录>/.braid/mcp.json）"
    settings = runtime.settings
    loaded = runtime.loaded_tools
    lazy = [entry for entry in runtime.catalog.entries if entry.loading == "lazy"]
    eager = [entry for entry in runtime.catalog.entries if entry.loading == "eager"]
    lines = [
        f"MCP 服务器（{len(statuses)} 个）",
        f"加载：默认 {settings.loading} · 延迟目录预算 {settings.tool_token_budget} Token",
        f"目录：{len(eager)} 个预加载 · {len(lazy)} 个延迟加载 · 已载入 {len(loaded)} 个延迟工具",
        "",
    ]
    for status in statuses:
        lines.append(_status_line(status))
        lines.append(
            f"    工具 {status.tool_count} · 资源 {status.resource_count} · "
            f"提示词 {status.prompt_count} · 延迟已载入 {status.loaded_tools}"
        )
        if status.error:
            lines.append(f"    最近错误：{_one_line(status.error)}")
    lines.extend(("", "工具名形如 mcp__<服务器>__<工具>；/mcp schema 查看参数。"))
    return "\n".join(lines)


def render_server(runtime: McpRuntime, name: str) -> str:
    """单个服务器的配置、能力与工具清单。"""
    try:
        status = runtime.status(name)
        connection = runtime.connection(name)
    except KeyError as error:
        return _key_error(error)
    config = connection.config
    lines = [
        f"{status.name} [{status.transport}]  {status.state}",
        f"  地址：{config.endpoint}",
        f"  启用：{'是' if config.enabled else '否'} · "
        f"信任：{'是' if config.trusted else '否'} · "
        f"超时：调用 {connection.call_timeout_s:g} 秒",
        _capabilities_line(connection.capabilities),
        _instructions_line(connection.instructions),
    ]
    if status.error:
        lines.append(f"  最近错误：{_one_line(status.error)}")
    catalogue = runtime.catalog.by_server(name)
    if catalogue:
        lines.extend(("", "工具："))
        for entry in catalogue:
            lines.append(_tool_line(entry, loaded=entry.provider_name in runtime.loaded_tools))
    else:
        lines.extend(("", "工具：无"))
    if status.resource_count:
        lines.extend(("", "资源：" + ", ".join(resource.uri for resource in connection.resources)))
    if status.prompt_count:
        lines.extend(("", "提示词：" + ", ".join(prompt.name for prompt in connection.prompts)))
    return "\n".join(lines)


def render_tools(runtime: McpRuntime, server: str | None = None) -> str:
    """按服务器列出工具目录。"""
    entries = runtime.catalog.by_server(server) if server else runtime.catalog.entries
    if not entries:
        if server:
            return f"{server} 没有发现工具"
        return "还没有发现工具，先连接服务器或用 /mcp reload 重试"
    lines = [f"MCP 工具（{len(entries)} 个）"]
    current = ""
    for entry in entries:
        if entry.server != current:
            current = entry.server
            lines.extend(("", f"[{current}]"))
        lines.append(_tool_line(entry, loaded=entry.provider_name in runtime.loaded_tools))
    return "\n".join(lines)


def render_schema(runtime: McpRuntime, query: str) -> str:
    """打印工具完整说明与 JSON Schema。"""
    entry = _resolve_tool(runtime, query)
    if isinstance(entry, str):
        return entry
    schema = entry.tool.input_schema
    lines = [
        f"{entry.provider_name}",
        f"服务器：{entry.server} · 远端名称：{entry.tool.name} · "
        f"加载：{entry.loading} · "
        f"已载入：{'是' if entry.provider_name in runtime.loaded_tools else '否'}",
        "",
        entry.tool.description or "（没有描述）",
        "",
        "参数 Schema：",
        json.dumps(schema, ensure_ascii=False, indent=2),
    ]
    return "\n".join(lines)


def render_history(runtime: McpRuntime, limit: int | None = None) -> str:
    """最近的工具调用、耗时与结果摘要。"""
    records = runtime.history(limit)
    if not records:
        return "还没有工具调用记录"
    lines = [f"最近的 MCP 调用（{len(records)} 条）"]
    for record in records:
        marker = "错误" if record.is_error else "完成"
        lines.append(
            f"  {record.at}  {record.server}/{record.tool}  {marker}  {record.duration_ms:.0f} 毫秒"
        )
        lines.append(f"    参数：{record.arguments}")
        lines.append(f"    结果：{_one_line(record.result)}")
    return "\n".join(lines)


def _resolve_tool(runtime: McpRuntime, query: str) -> ToolEntry | str:
    entry = runtime.catalog.get(query)
    if entry is not None:
        return entry
    server, _, tool = query.partition(":")
    if tool:
        for candidate in runtime.catalog.by_server(server):
            if candidate.tool.name == tool:
                return candidate
    matches = [item for item in runtime.catalog.entries if item.tool.name == query]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(item.provider_name for item in matches)
        return f"有多个工具叫 {query}：{names}；请用完整工具名"
    return f"未知 MCP 工具: {query}"


def _status_line(status: McpServerStatus) -> str:
    return f"  {status.name:<18} {status.transport:<5} {status.state}"


def _error_line(status: McpServerStatus) -> str:
    return f"\n  最近错误：{_one_line(status.error)}" if status.error else ""


def _tool_line(entry: ToolEntry, *, loaded: bool) -> str:
    marks = [entry.loading]
    if entry.loading == "lazy":
        marks.append("已载入" if loaded else "未载入")
    schema_tokens = estimate_tokens(json.dumps(entry.tool.input_schema, ensure_ascii=False))
    marks.append(f"约 {schema_tokens} Token")
    description = _one_line(entry.tool.description or "")
    suffix = f" — {description}" if description else ""
    return f"  {entry.provider_name}  [{' · '.join(marks)}]{suffix}"


def _capabilities_line(capabilities: frozenset[str]) -> str:
    return "  能力：" + (", ".join(sorted(capabilities)) if capabilities else "无")


def _instructions_line(instructions: str | None) -> str:
    if not instructions:
        return "  说明：无"
    return f"  说明：{_one_line(instructions)[:200]}"


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _key_error(error: KeyError) -> str:
    return str(error.args[0]) if error.args else "未知 MCP 服务器"


__all__ = [
    "USAGE",
    "render_history",
    "render_overview",
    "render_schema",
    "render_server",
    "render_tools",
    "run_panel",
]
