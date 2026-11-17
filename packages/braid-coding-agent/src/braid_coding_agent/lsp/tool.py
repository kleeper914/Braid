"""``lsp`` 工具：把编译器的判断交给模型。

## 四个动作，一条路由

``diagnostics`` / ``definition`` / ``references`` / ``symbols`` 对应 OpenCode 与
Claude Code 里"LSP 作为工具"的最小可用集合：

- **诊断**回答"我刚改的东西错在哪"，是修复闭环的起点；
- **定义跳转**回答"这个名字是哪来的"，比 ``grep`` 精确：正则分不清局部变量与同名方法；
- **引用查找**回答"改这个符号会影响到谁"，重构前必查；
- **符号列表**回答"这个文件/这个仓库里有什么"，省掉一次通读。

## 行列从 1 开始

模型读过 ``grep -n`` 的输出，见过的都是 ``文件:行:列`` 的 1 基写法。工具的参数因此
也按 1 基收，转换只在 :mod:`braid_coding_agent.lsp.client` 里做一次。

## 诊断默认只给 error 与 warning

一个中等规模的 Python 文件在 pyright 下常有几十条 ``hint``（未使用的导入提示、
类型收窄建议）。它们会挤掉真正要修的两条错误。默认门槛是 ``warning``，模型可以用
``severity = "info"`` 放宽，也可以用 ``severity = "error"`` 只看错误。

## 失败要说清是哪一层

没有服务器处理这个扩展名、服务器起不来、请求超时、服务器回了错误——四种情况的
处置完全不同（改配置 / 装服务器 / 重试 / 换个动作），所以错误消息必须带上是哪一层
出的问题，并且给出下一条可执行的命令（``braid`` 的哪个配置项、哪条安装命令）。
"""

from __future__ import annotations

import os

from braid_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue, TextContent
from braid_coding_agent.lsp.manager import LspManager
from braid_coding_agent.lsp.model import (
    SEVERITIES,
    Diagnostic,
    Severity,
    Symbol,
    severity_at_least,
)
from braid_coding_agent.lsp.protocol import (
    LspError,
    LspResponseError,
    LspServerGone,
    LspTimeout,
)
from braid_coding_agent.tools.args import (
    optional_integer_arg,
    optional_string_arg,
    string_arg,
)
from braid_coding_agent.tools.path_utils import relative_posix, resolve_to_cwd
from braid_coding_agent.tools.prompt_notes import LSP_GUIDELINES, LSP_SNIPPET

#: 一次结果里最多列多少条。超出的部分只报数量，避免一次诊断刷满上下文。
DEFAULT_LIMIT = 50
#: 上限。模型可以要求更多，但不能无限。
MAX_LIMIT = 500
#: 诊断的默认级别门槛。
DEFAULT_SEVERITY: Severity = "warning"

LSP_ACTION_NAMES: tuple[str, ...] = ("diagnostics", "definition", "references", "symbols")

LSP_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": list(LSP_ACTION_NAMES),
            "description": (
                "diagnostics: errors and warnings for a file; definition: where a symbol is "
                "defined; references: where a symbol is used; symbols: outline of a file, or "
                "workspace-wide search when query is given"
            ),
        },
        "path": {
            "type": "string",
            "description": "File to inspect (relative or absolute). Required except for a "
            "workspace symbol search with only a query",
        },
        "line": {
            "type": "integer",
            "description": "1-indexed line of the symbol (definition and references)",
        },
        "column": {
            "type": "integer",
            "description": "1-indexed column of the symbol (defaults to 1)",
        },
        "query": {
            "type": "string",
            "description": "Symbol name to search across the workspace (symbols action)",
        },
        "severity": {
            "type": "string",
            "enum": list(SEVERITIES),
            "description": "Minimum severity for diagnostics (default: warning)",
        },
        "limit": {
            "type": "integer",
            "description": f"Maximum items to list (default {DEFAULT_LIMIT}, max {MAX_LIMIT})",
        },
    },
    "required": ["action"],
    "additionalProperties": False,
}


def create_lsp_tool(manager: LspManager, *, cwd: str) -> AgentTool:
    """构造 ``lsp`` 工具。``manager`` 决定用哪台服务器、在哪个根上启动。"""

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: ToolUpdateSink,
    ) -> AgentToolResult:
        del tool_call_id, on_update
        action = string_arg(args, "action")
        raw_path = optional_string_arg(args, "path")
        query = optional_string_arg(args, "query")
        limit = _limit(args)
        severity = _severity(args)
        try:
            if action == "diagnostics":
                return await _diagnostics(manager, raw_path, severity, limit, signal, cwd=cwd)
            if action in ("definition", "references"):
                return await _locations(manager, action, raw_path, args, limit, signal, cwd=cwd)
            if action == "symbols":
                return await _symbols(manager, raw_path, query, limit, signal, cwd=cwd)
        except LspTimeout as error:
            return _failure(
                f"语言服务器在 {error.seconds:g} 秒内没有返回 {error.method} 的结果。"
                "客户端已重启，可以再试一次；如果反复超时，检查 [lsp.*].timeout_seconds "
                "与服务器的日志。",
                {"action": action, "error": "timeout", "method": error.method},
            )
        except LspResponseError as error:
            return _failure(
                f"语言服务器拒绝了 {error.method}（错误码 {error.code}）：{error.message}",
                {"action": action, "error": "response", "method": error.method},
            )
        except LspServerGone as error:
            return _failure(
                f"{error}。可以用 bash 跑项目自己的检查命令，或检查 [lsp.*] 配置。",
                {"action": action, "error": "unavailable"},
            )
        except LspError as error:
            return _failure(
                f"LSP 调用失败：{error}",
                {"action": action, "error": "protocol"},
            )
        except _BadArgument as error:
            return _failure(str(error), {"action": action, "error": "bad_argument"})
        return _failure(
            f"未知的 action {action!r}（可用：{', '.join(LSP_ACTION_NAMES)}）",
            {"action": action, "error": "bad_action"},
        )

    return AgentTool(
        name="lsp",
        label="lsp",
        description=(
            "Ask the project's language server about a file: diagnostics (errors and "
            "warnings), definition and references at a 1-indexed line/column, or the symbol "
            "outline of a file / the whole workspace. Use diagnostics after editing to see "
            "what the compiler thinks before claiming the change is correct."
        ),
        parameters=LSP_PARAMETERS,
        execute=execute,
    )


async def _diagnostics(
    manager: LspManager,
    raw_path: str | None,
    severity: Severity,
    limit: int,
    signal: CancelToken | None,
    *,
    cwd: str,
) -> AgentToolResult:
    # 模型给的是相对路径（``src/a.py``），先按会话 cwd 解析：直接把它交给管理器，
    # 语言服务器会相对**进程**的当前目录去找文件，用户看到的是一句"文件不存在"。
    path = resolve_to_cwd(_require_path(raw_path, "diagnostics"), cwd)
    _require_file(path)
    items = await manager.diagnostics(path, signal=signal)
    selected = sorted(
        (item for item in items if severity_at_least(item.severity, severity)),
        key=lambda item: (item.rank, item.path, item.line, item.column),
    )
    counts = {name: 0 for name in SEVERITIES}
    for item in items:
        counts[item.severity] += 1
    summary = ", ".join(f"{counts[name]} {name}" for name in SEVERITIES if counts[name])
    header = (
        f"lsp diagnostics: {relative_posix(path, cwd)} — "
        f"{len(selected)} shown of {len(items)} ({summary or 'none'})"
    )
    if not selected:
        text = (
            f"{header}\nNo {severity} or worse diagnostics."
            if items
            else f"{header}\nNo diagnostics. The file parses and type-checks clean."
        )
        return AgentToolResult(
            content=[TextContent(text=text)],
            details={"action": "diagnostics", "path": path, "count": 0},
            structured_content={"action": "diagnostics", "path": path, "diagnostics": []},
        )
    lines = [header]
    for item in selected[:limit]:
        lines.append(_diagnostic_line(item, cwd))
    if len(selected) > limit:
        lines.append(f"... {len(selected) - limit} more (raise limit to see them)")
    return AgentToolResult(
        content=[TextContent(text="\n".join(lines))],
        details={"action": "diagnostics", "path": path, "count": len(selected)},
        structured_content={
            "action": "diagnostics",
            "path": path,
            "diagnostics": [_diagnostic_wire(item) for item in selected[:limit]],
        },
    )


async def _locations(
    manager: LspManager,
    action: str,
    raw_path: str | None,
    args: dict[str, JsonValue],
    limit: int,
    signal: CancelToken | None,
    *,
    cwd: str,
) -> AgentToolResult:
    path = resolve_to_cwd(_require_path(raw_path, action), cwd)
    _require_file(path)
    line = optional_integer_arg(args, "line")
    if line is None or line < 1:
        return _failure(
            f"{action} 需要 line（1 基行号）；先用 grep -n 或 read 找到符号所在行。",
            {"action": action, "error": "missing_position"},
        )
    column = optional_integer_arg(args, "column") or 1
    if column < 1:
        return _failure(
            f"column 必须是从 1 开始的列号，收到 {column}",
            {"action": action, "error": "bad_position"},
        )
    if action == "definition":
        locations = await manager.definition(path, line, column, signal=signal)
        title = "definition"
    else:
        locations = await manager.references(path, line, column, signal=signal)
        title = "references"
    origin = f"{relative_posix(path, cwd)}:{line}:{column}"
    if not locations:
        return AgentToolResult(
            content=[TextContent(text=f"lsp {title}: {origin} → nothing found")],
            details={"action": action, "path": path, "count": 0},
            structured_content={"action": action, "path": path, "locations": []},
        )
    lines = [f"lsp {title}: {origin} → {len(locations)} location(s)"]
    for location in locations[:limit]:
        lines.append(f"{relative_posix(location.path, cwd)}:{location.line}:{location.column}")
    if len(locations) > limit:
        lines.append(f"... {len(locations) - limit} more (raise limit to see them)")
    return AgentToolResult(
        content=[TextContent(text="\n".join(lines))],
        details={"action": action, "path": path, "count": len(locations)},
        structured_content={
            "action": action,
            "path": path,
            "locations": [
                {"path": item.path, "line": item.line, "column": item.column}
                for item in locations[:limit]
            ],
        },
    )


async def _symbols(
    manager: LspManager,
    raw_path: str | None,
    query: str | None,
    limit: int,
    signal: CancelToken | None,
    *,
    cwd: str,
) -> AgentToolResult:
    if query is not None and query.strip():
        symbols = await manager.workspace_symbols(query.strip(), signal=signal)
        title = f"workspace symbols: {query.strip()!r}"
    else:
        path = resolve_to_cwd(_require_path(raw_path, "symbols"), cwd)
        _require_file(path)
        symbols = await manager.document_symbols(path, signal=signal)
        title = f"symbols: {relative_posix(path, cwd)}"
    if not symbols:
        return AgentToolResult(
            content=[TextContent(text=f"lsp {title} → no symbols")],
            details={"action": "symbols", "count": 0},
            structured_content={"action": "symbols", "symbols": []},
        )
    lines = [f"lsp {title} → {_count_symbols(symbols)} symbol(s)"]
    for symbol in symbols[:limit]:
        lines.extend(_symbol_lines(symbol))
    if len(symbols) > limit:
        lines.append(f"... {len(symbols) - limit} more top-level symbols")
    return AgentToolResult(
        content=[TextContent(text="\n".join(lines))],
        details={"action": "symbols", "count": _count_symbols(symbols)},
        structured_content={
            "action": "symbols",
            "symbols": [_symbol_wire(symbol) for symbol in symbols[:limit]],
        },
    )


def diagnostic_text(item: Diagnostic, cwd: str) -> str:
    """``文件:行:列 级别: 消息 [code]``。一行的形状决定了模型能不能直接跳到那一行。"""
    location = f"{relative_posix(item.path, cwd)}:{item.line}:{item.column}"
    code = f" [{item.code}]" if item.code else ""
    return f"{location} {item.severity}: {item.message}{code}"


def _diagnostic_line(item: Diagnostic, cwd: str) -> str:
    return diagnostic_text(item, cwd)


def _diagnostic_wire(item: Diagnostic) -> dict[str, JsonValue]:
    return {
        "path": item.path,
        "line": item.line,
        "column": item.column,
        "severity": item.severity,
        "message": item.message,
        "code": item.code,
        "source": item.source,
    }


def _symbol_lines(symbol: Symbol, depth: int = 0) -> list[str]:
    indent = "  " * depth
    detail = f" — {symbol.detail}" if symbol.detail else ""
    location = f" {symbol.path}:{symbol.line}" if symbol.path else f" (line {symbol.line})"
    lines = [f"{indent}{symbol.kind} {symbol.name}{location}{detail}"]
    for child in symbol.children:
        lines.extend(_symbol_lines(child, depth + 1))
    return lines


def _symbol_wire(symbol: Symbol) -> dict[str, JsonValue]:
    return {
        "name": symbol.name,
        "kind": symbol.kind,
        "line": symbol.line,
        "path": symbol.path,
        "detail": symbol.detail,
        "children": [_symbol_wire(child) for child in symbol.children],
    }


def _count_symbols(symbols: list[Symbol]) -> int:
    return sum(1 + _count_symbols(list(symbol.children)) for symbol in symbols)


def _limit(args: dict[str, JsonValue]) -> int:
    value = optional_integer_arg(args, "limit")
    if value is None:
        return DEFAULT_LIMIT
    return max(1, min(value, MAX_LIMIT))


def _severity(args: dict[str, JsonValue]) -> Severity:
    value = optional_string_arg(args, "severity")
    if value is None:
        return DEFAULT_SEVERITY
    if value not in SEVERITIES:
        raise _BadArgument(f"severity 只能是 {', '.join(SEVERITIES)}，收到 {value!r}")
    return value


def _require_path(raw: str | None, action: str) -> str:
    if raw is None or not raw.strip():
        raise _BadArgument(f"{action} 需要 path（相对或绝对路径）")
    return raw


def _require_file(path: str) -> None:
    if not os.path.exists(path):
        raise _BadArgument(f"文件不存在：{path}")
    if os.path.isdir(path):
        raise _BadArgument(f"{path} 是目录；lsp 只处理单个文件")


class _BadArgument(Exception):
    """参数不足以执行这个动作。调用方翻成 ``is_error`` 结果，不当作服务器故障。"""


def _failure(text: str, details: dict[str, JsonValue]) -> AgentToolResult:
    return AgentToolResult(
        content=[TextContent(text=text)],
        details=details,
        is_error=True,
    )


#: 系统提示词里这一行怎么介绍 ``lsp``。文字放在 :mod:`braid_coding_agent.tools.prompt_notes`，
#: 那里不 import 任何东西，汇总点与这里都能安全取用。
PROMPT_SNIPPET = LSP_SNIPPET

#: 只有 ``lsp`` 可执行时才出现的规则条目。
PROMPT_GUIDELINES: tuple[str, ...] = LSP_GUIDELINES


__all__ = [
    "LSP_ACTION_NAMES",
    "LSP_PARAMETERS",
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "create_lsp_tool",
    "diagnostic_text",
]
