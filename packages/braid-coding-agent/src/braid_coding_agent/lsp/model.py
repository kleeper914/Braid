"""把 LSP 的线上对象收窄成四种模型：诊断、位置、符号、文档。

线上格式有几个"同一概念多种形状"的地方，工具层不该各自处理：

- ``textDocument/definition`` 可以回 ``Location``、``Location[]`` 或 ``LocationLink[]``
  （后者带 ``targetUri`` / ``targetSelectionRange``）；
- ``textDocument/documentSymbol`` 可以回嵌套的 ``DocumentSymbol[]``（带 ``children``），
  也可以回平铺的 ``SymbolInformation[]``（带 ``location`` 与 ``containerName``）；
- 位置是 **0 基**（``line`` 与 ``character`` 都从 0 开始），而人读的 ``file:line:col``
  是 1 基。转换只在这里做一次：两处各转一次，总有一处会多减一。
- 诊断的 ``severity`` 是 1–4 的整数，缺省表示 ``error``（规范原话）。

字符串一律转成 posix 路径；``file://`` URI 的百分号转义要解掉，否则中文目录会变成
一串 ``%E4%B8%AD`` 摆在模型面前。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal
from urllib.parse import unquote, urlparse

from braid_ai.types import JsonValue
from braid_coding_agent.lsp.protocol import LspProtocolError

#: 诊断级别，按严重程度从高到低。工具按它过滤与排序。
type Severity = Literal["error", "warning", "info", "hint"]

SEVERITIES: tuple[Severity, ...] = ("error", "warning", "info", "hint")

_SEVERITY_BY_CODE: Final[dict[int, Severity]] = {
    1: "error",
    2: "warning",
    3: "info",
    4: "hint",
}
_SEVERITY_RANK: Final[dict[Severity, int]] = {
    severity: index for index, severity in enumerate(SEVERITIES)
}

#: LSP 的 SymbolKind。只用于把数字翻译成模型读得懂的一行标签。
_SYMBOL_KINDS: Final[dict[int, str]] = {
    1: "file",
    2: "module",
    3: "namespace",
    4: "package",
    5: "class",
    6: "method",
    7: "property",
    8: "field",
    9: "constructor",
    10: "enum",
    11: "interface",
    12: "function",
    13: "variable",
    14: "constant",
    15: "string",
    16: "number",
    17: "boolean",
    18: "array",
    19: "object",
    20: "key",
    21: "null",
    22: "enum member",
    23: "struct",
    24: "event",
    25: "operator",
    26: "type parameter",
}


@dataclass(slots=True, frozen=True)
class Diagnostic:
    """一条诊断。``line`` 与 ``column`` 都是 1 基。"""

    path: str
    line: int
    column: int
    severity: Severity
    message: str
    code: str | None = None
    source: str | None = None

    @property
    def rank(self) -> int:
        return _SEVERITY_RANK[self.severity]


@dataclass(slots=True, frozen=True)
class Location:
    """一个可跳转的位置。``line`` 与 ``column`` 都是 1 基。"""

    path: str
    line: int
    column: int


@dataclass(slots=True, frozen=True)
class Symbol:
    """文档或工作区里的一个符号。``children`` 只在分层返回时非空。

    ``path`` 只有工作区搜索会填：文档符号的路径就是请求时给的那个文件，再写一遍
    只是重复。
    """

    name: str
    kind: str
    line: int
    detail: str = ""
    path: str = ""
    children: tuple[Symbol, ...] = ()


def severity_from_code(code: int | None) -> Severity:
    """规范说 ``severity`` 缺省时按 error 处理。"""
    if code is None:
        return "error"
    return _SEVERITY_BY_CODE.get(code, "error")


def severity_at_least(severity: Severity, minimum: Severity) -> bool:
    """``severity`` 是否达到 ``minimum`` 的严重程度（error 最严重）。"""
    return _SEVERITY_RANK[severity] <= _SEVERITY_RANK[minimum]


def path_from_uri(uri: str) -> str:
    """``file://`` URI → posix 路径，解百分号转义。

    非 ``file`` 协议（``untitled:``、``jdt:``）原样返回：工具层没法读它们，
    但把原始 URI 摆在结果里比抛异常有用。
    """
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return uri
    path = unquote(parsed.path)
    # Windows 的 ``file:///C:/x`` 会多一个前导斜杠。
    if len(path) > 2 and path[0] == "/" and path[2] == ":":
        return path[1:]
    return path


def diagnostic_from_wire(path: str, item: JsonValue) -> Diagnostic:
    """一条 ``PublishDiagnosticsParams.diagnostics`` 元素。"""
    obj = _object(item, what="diagnostic")
    start = _object(_object(obj.get("range"), what="diagnostic.range").get("start"), what="start")
    code_value = obj.get("code")
    code = str(code_value) if isinstance(code_value, str | int) else None
    source_value = obj.get("source")
    return Diagnostic(
        path=path,
        line=_integer(start.get("line"), what="start.line") + 1,
        column=_integer(start.get("character"), what="start.character") + 1,
        severity=severity_from_code(_optional_integer(obj.get("severity"), what="severity")),
        message=_text(obj.get("message"), what="diagnostic.message"),
        code=code,
        source=source_value if isinstance(source_value, str) else None,
    )


def locations_from_wire(item: JsonValue) -> list[Location]:
    """``definition`` 的三种返回形状统一成位置列表。"""
    if item is None:
        return []
    items = item if isinstance(item, list) else [item]
    locations: list[Location] = []
    for entry in items:
        obj = _object(entry, what="location")
        # LocationLink：目标在 ``targetUri`` + ``targetSelectionRange``。
        if "targetUri" in obj:
            uri = _text(obj.get("targetUri"), what="targetUri")
            range_obj = _object(
                obj.get("targetSelectionRange", obj.get("targetRange")),
                what="targetSelectionRange",
            )
        else:
            uri = _text(obj.get("uri"), what="location.uri")
            range_obj = _object(obj.get("range"), what="location.range")
        start = _object(range_obj.get("start"), what="range.start")
        locations.append(
            Location(
                path=path_from_uri(uri),
                line=_integer(start.get("line"), what="start.line") + 1,
                column=_integer(start.get("character"), what="start.character") + 1,
            )
        )
    return locations


def symbols_from_document_wire(item: JsonValue) -> list[Symbol]:
    """``documentSymbol`` 的两种返回形状（嵌套 DocumentSymbol / 平铺 SymbolInformation）。"""
    if item is None:
        return []
    symbols: list[Symbol] = []
    for entry in _array(item, what="documentSymbol"):
        symbols.append(_document_symbol(entry))
    return symbols


def symbols_from_workspace_wire(item: JsonValue) -> list[Symbol]:
    """``workspace/symbol`` 的元素。新版规范允许顶层直接给 ``location`` 或 ``uri``。"""
    if item is None:
        return []
    symbols: list[Symbol] = []
    for entry in _array(item, what="workspaceSymbol"):
        obj = _object(entry, what="workspaceSymbol")
        location = obj.get("location")
        if isinstance(location, dict):
            start = _object(
                _object(location.get("range"), what="location.range").get("start"),
                what="location.range.start",
            )
            path = path_from_uri(_text(location.get("uri"), what="location.uri"))
        else:
            # 只有 uri（没有位置）的条目：行号记 0，表示"位置未知"。
            path = path_from_uri(_text(obj.get("uri"), what="uri")) if "uri" in obj else ""
            start = {}
        container = obj.get("containerName")
        symbols.append(
            Symbol(
                name=_text(obj.get("name"), what="symbol.name"),
                kind=_kind_name(obj.get("kind")),
                line=_integer(start.get("line"), what="start.line") + 1 if start else 0,
                detail=container if isinstance(container, str) else "",
                path=path,
            )
        )
    return symbols


def _document_symbol(item: JsonValue) -> Symbol:
    obj = _object(item, what="documentSymbol")
    # DocumentSymbol 用 range/selectionRange；SymbolInformation 用 location。
    if "location" in obj:
        location = _object(obj.get("location"), what="location")
        start = _object(
            _object(location.get("range"), what="location.range").get("start"),
            what="location.range.start",
        )
        line = _integer(start.get("line"), what="start.line") + 1
        container = obj.get("containerName")
        detail = container if isinstance(container, str) else ""
        return Symbol(
            name=_text(obj.get("name"), what="symbol.name"),
            kind=_kind_name(obj.get("kind")),
            line=line,
            detail=detail,
        )
    selection = _object(obj.get("selectionRange"), what="selectionRange")
    start = _object(selection.get("start"), what="selectionRange.start")
    detail_value = obj.get("detail")
    children_value = obj.get("children")
    children = (
        tuple(_document_symbol(child) for child in _array(children_value, what="children"))
        if children_value is not None
        else ()
    )
    return Symbol(
        name=_text(obj.get("name"), what="symbol.name"),
        kind=_kind_name(obj.get("kind")),
        line=_integer(start.get("line"), what="start.line") + 1,
        detail=detail_value if isinstance(detail_value, str) else "",
        children=children,
    )


def _kind_name(value: JsonValue) -> str:
    code = _optional_integer(value, what="symbol.kind")
    if code is None:
        return "symbol"
    return _SYMBOL_KINDS.get(code, f"kind-{code}")


def _object(value: JsonValue, *, what: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise LspProtocolError(f"{what} 应为对象，收到 {type(value).__name__}")
    return value


def _array(value: JsonValue, *, what: str) -> list[JsonValue]:
    if not isinstance(value, list):
        raise LspProtocolError(f"{what} 应为数组，收到 {type(value).__name__}")
    return value


def _integer(value: JsonValue, *, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise LspProtocolError(f"{what} 应为整数，收到 {value!r}")
    return value


def _optional_integer(value: JsonValue, *, what: str) -> int | None:
    if value is None:
        return None
    return _integer(value, what=what)


def _text(value: JsonValue, *, what: str) -> str:
    if not isinstance(value, str):
        raise LspProtocolError(f"{what} 应为字符串，收到 {value!r}")
    return value


__all__ = [
    "SEVERITIES",
    "Diagnostic",
    "Location",
    "Severity",
    "Symbol",
    "diagnostic_from_wire",
    "locations_from_wire",
    "path_from_uri",
    "severity_at_least",
    "severity_from_code",
    "symbols_from_document_wire",
    "symbols_from_workspace_wire",
]
