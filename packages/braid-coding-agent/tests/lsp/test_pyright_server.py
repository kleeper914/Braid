"""真实 pyright 语言服务器：验收场景里的"改完 Python 文件，lsp 返回 pyright 诊断"。

这个用例跑真的 ``pyright-langserver --stdio``，因此能证明离线假服务器证明不了的事：

- 握手参数对得上（``workspaceFolders`` 让 pyright 把工作区根放在项目目录上）；
- 全文 ``didChange`` 被接受（pyright 声明增量同步，但规范允许整篇替换）；
- 诊断里的 ``code`` 是 pyright 的规则名（``reportUndefinedVariable``），
  模型据此知道该改什么；
- 修好之后同一台服务器会推送**空**诊断，而不是继续重复旧结果。

二进制不在时跳过：这个用例需要 ``pyright`` 这个开发依赖，它属于本仓库的工具链，
不属于运行时依赖。
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from lsp_files import write

from braid_coding_agent.lsp import LspManager, LspServerSettings, LspSettings


def pyright_server() -> LspServerSettings:
    binary = shutil.which("pyright-langserver")
    assert binary is not None
    return LspServerSettings(
        name="python",
        command=(binary, "--stdio"),
        extensions=(".py",),
        language_id="python",
        root_markers=("pyproject.toml",),
        timeout_seconds=60.0,
    )


@pytest.fixture
def pyright_manager(workdir: Path) -> Iterator[LspManager]:
    if shutil.which("pyright-langserver") is None:
        pytest.skip("没有 pyright-langserver：uv sync 之后才可用")
    settings = LspSettings(servers=(pyright_server(),))
    manager = LspManager(settings, cwd=str(workdir))
    yield manager


async def test_pyright_reports_an_undefined_name_and_then_goes_quiet(
    pyright_manager: LspManager, workdir: Path
) -> None:
    (workdir / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    target = write(
        workdir / "calc.py",
        "def add(a: int, b: int) -> int:\n    return missing_helper(a, b)\n",
    )
    diagnostics = await pyright_manager.diagnostics(str(target))
    assert diagnostics, "pyright 没有报出 undefined name"
    first = diagnostics[0]
    assert first.line == 2
    assert first.severity == "error"
    assert "missing_helper" in first.message
    assert first.code == "reportUndefinedVariable"

    # 改好之后，同一台服务器必须推送空诊断（版本比对上一条新）。
    target.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    after = await pyright_manager.diagnostics(str(target))
    assert after == ()


async def test_pyright_reports_a_type_error_with_the_rule_name(
    pyright_manager: LspManager, workdir: Path
) -> None:
    target = write(workdir / "types_demo.py", 'value: int = "text"\n')
    diagnostics = await pyright_manager.diagnostics(str(target))
    assert [item.code for item in diagnostics] == ["reportAssignmentType"]
    assert diagnostics[0].line == 1


async def test_pyright_document_symbols_and_references(
    pyright_manager: LspManager, workdir: Path
) -> None:
    target = write(
        workdir / "symbols_demo.py",
        "def helper(value: int) -> int:\n    return value + 1\n\n\ndef caller() -> int:\n"
        "    return helper(1)\n",
    )
    symbols = await pyright_manager.document_symbols(str(target))
    assert [symbol.name for symbol in symbols] == ["helper", "caller"]
    assert [symbol.kind for symbol in symbols] == ["function", "function"]

    references = await pyright_manager.references(str(target), 1, 5)
    lines = sorted(item.line for item in references)
    assert lines == [1, 6]
