"""线上对象的收窄：位置基址、URI 解码、三种返回形状。

这些函数是纯的，测试不需要服务器进程。它们的错误最隐蔽：行列少减或多减一，
模型会跳到隔壁一行然后改错地方；URI 不解码，中文目录会变成 ``%E4%B8%AD``。
"""

from __future__ import annotations

import pytest

from braid_coding_agent.lsp.model import (
    diagnostic_from_wire,
    locations_from_wire,
    path_from_uri,
    severity_at_least,
    severity_from_code,
    symbols_from_document_wire,
    symbols_from_workspace_wire,
)
from braid_coding_agent.lsp.protocol import LspProtocolError


def test_positions_are_converted_from_zero_based_to_one_based() -> None:
    item = {
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 3}},
        "severity": 1,
        "message": "boom",
        "code": "E1",
        "source": "pyright",
    }
    diagnostic = diagnostic_from_wire("/a.py", item)
    assert (diagnostic.line, diagnostic.column) == (1, 1)
    assert (diagnostic.severity, diagnostic.code, diagnostic.source) == ("error", "E1", "pyright")


def test_missing_severity_is_an_error_per_the_spec() -> None:
    item = {
        "range": {"start": {"line": 4, "character": 2}, "end": {"line": 4, "character": 3}},
        "message": "no severity",
    }
    assert diagnostic_from_wire("/a.py", item).severity == "error"


def test_numeric_codes_become_strings() -> None:
    item = {
        "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
        "message": "x",
        "code": 42,
    }
    assert diagnostic_from_wire("/a.py", item).code == "42"


def test_bad_diagnostic_shape_raises_instead_of_returning_garbage() -> None:
    with pytest.raises(LspProtocolError, match=r"diagnostic\.range"):
        diagnostic_from_wire("/a.py", {"message": "no range"})


def test_plain_location_array() -> None:
    item = [{"uri": "file:///repo/a.py", "range": {"start": {"line": 2, "character": 3}}}]
    assert [(loc.path, loc.line, loc.column) for loc in locations_from_wire(item)] == [
        ("/repo/a.py", 3, 4)
    ]


def test_location_link_uses_the_target_range() -> None:
    item = [
        {
            "targetUri": "file:///repo/b.py",
            "targetRange": {"start": {"line": 9, "character": 0}},
            "targetSelectionRange": {"start": {"line": 9, "character": 4}},
        }
    ]
    assert [(loc.path, loc.line, loc.column) for loc in locations_from_wire(item)] == [
        ("/repo/b.py", 10, 5)
    ]


def test_single_location_object_and_null() -> None:
    single = {"uri": "file:///a.py", "range": {"start": {"line": 0, "character": 0}}}
    assert len(locations_from_wire(single)) == 1
    assert locations_from_wire(None) == []


def test_uri_decoding_for_chinese_and_spaces() -> None:
    assert path_from_uri("file:///tmp/%E4%B8%AD%E6%96%87/a%20b.py") == "/tmp/中文/a b.py"
    assert path_from_uri("untitled:Untitled-1") == "untitled:Untitled-1"


def test_windows_drive_uri_loses_the_extra_slash() -> None:
    assert path_from_uri("file:///C:/repo/a.py") == "C:/repo/a.py"


def test_nested_document_symbols() -> None:
    item = [
        {
            "name": "Greeter",
            "kind": 5,
            "range": {"start": {"line": 0, "character": 0}},
            "selectionRange": {"start": {"line": 0, "character": 6}},
            "children": [
                {
                    "name": "hello",
                    "kind": 6,
                    "range": {"start": {"line": 1, "character": 4}},
                    "selectionRange": {"start": {"line": 1, "character": 8}},
                }
            ],
        }
    ]
    symbols = symbols_from_document_wire(item)
    assert (symbols[0].kind, symbols[0].name, symbols[0].line) == ("class", "Greeter", 1)
    assert (symbols[0].children[0].kind, symbols[0].children[0].line) == ("method", 2)


def test_flat_symbol_information_is_also_accepted() -> None:
    item = [
        {
            "name": "helper",
            "kind": 12,
            "location": {
                "uri": "file:///repo/a.py",
                "range": {"start": {"line": 7, "character": 0}},
            },
            "containerName": "module",
        }
    ]
    symbols = symbols_from_document_wire(item)
    assert (symbols[0].kind, symbols[0].line, symbols[0].detail) == ("function", 8, "module")


def test_workspace_symbols_keep_their_file() -> None:
    item = [
        {
            "name": "helper",
            "kind": 12,
            "location": {
                "uri": "file:///repo/a.py",
                "range": {"start": {"line": 3, "character": 0}},
            },
        }
    ]
    symbols = symbols_from_workspace_wire(item)
    assert (symbols[0].path, symbols[0].line) == ("/repo/a.py", 4)


def test_unknown_symbol_kind_is_labelled_with_its_number() -> None:
    item = [
        {
            "name": "x",
            "kind": 99,
            "location": {"uri": "file:///a.py", "range": {"start": {"line": 0, "character": 0}}},
        }
    ]
    assert symbols_from_workspace_wire(item)[0].kind == "kind-99"


def test_severity_ordering_and_filtering() -> None:
    assert severity_from_code(2) == "warning"
    assert severity_from_code(99) == "error"
    assert severity_at_least("error", "warning") is True
    assert severity_at_least("warning", "error") is False
    assert severity_at_least("hint", "hint") is True
