"""``format`` 工具：路由、执行、改动检测、失败与未配置的措辞。

三条命令都是真的程序：

- 一个 Python 单行脚本，把文件末尾多余空白删掉（可预测的"有改动"）；
- 一个立刻以 2 退出的脚本（可预测的"格式化失败"）；
- 以及本机 ruff（本仓库的开发依赖），用来证明它对真实格式化器同样工作。
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from braid_agent.tools import AgentToolResult
from braid_coding_agent.formatting import FormatSettings, create_format_tool

TRIM_SCRIPT = (
    "import pathlib, sys; p = pathlib.Path(sys.argv[1]); "
    "p.write_text(p.read_text().rstrip() + chr(10))"
)
FAIL_SCRIPT = "import sys; sys.stderr.write('style violation\\n'); sys.exit(2)"


async def _ignore(_result: AgentToolResult) -> None:
    return None


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content if hasattr(block, "text"))


def settings_with(argv: tuple[str, ...], *, extension: str = ".txt") -> FormatSettings:
    return FormatSettings(commands={extension: argv})


async def test_formatting_a_file_reports_the_command_and_the_change(workdir: Path) -> None:
    target = workdir / "notes.txt"
    target.write_text("hello   \n\n\n", encoding="utf-8")
    tool = create_format_tool(
        settings_with((sys.executable, "-c", TRIM_SCRIPT, "{path}")), cwd=str(workdir)
    )
    result = await tool.execute("call_1", {"path": "notes.txt"}, None, _ignore)
    assert result.is_error is False
    assert "exit 0" in text_of(result)
    assert "changed" in text_of(result)
    assert target.read_text(encoding="utf-8") == "hello\n"
    assert result.structured_content is not None


async def test_a_formatter_that_changes_nothing_is_reported_as_unchanged(workdir: Path) -> None:
    target = workdir / "notes.txt"
    target.write_text("already tidy\n", encoding="utf-8")
    tool = create_format_tool(
        settings_with((sys.executable, "-c", TRIM_SCRIPT, "{path}")), cwd=str(workdir)
    )
    result = await tool.execute("call_1", {"path": "notes.txt"}, None, _ignore)
    assert "unchanged" in text_of(result)
    assert target.read_text(encoding="utf-8") == "already tidy\n"


async def test_a_failing_formatter_is_an_error_with_its_output(workdir: Path) -> None:
    (workdir / "notes.txt").write_text("x\n", encoding="utf-8")
    tool = create_format_tool(
        settings_with((sys.executable, "-c", FAIL_SCRIPT, "{path}")), cwd=str(workdir)
    )
    result = await tool.execute("call_1", {"path": "notes.txt"}, None, _ignore)
    assert result.is_error is True
    assert "exit 2" in text_of(result)
    assert "style violation" in text_of(result)


async def test_an_unconfigured_extension_lists_what_is_configured(workdir: Path) -> None:
    (workdir / "notes.md").write_text("x\n", encoding="utf-8")
    tool = create_format_tool(
        settings_with((sys.executable, "-c", TRIM_SCRIPT, "{path}")), cwd=str(workdir)
    )
    result = await tool.execute("call_1", {"path": "notes.md"}, None, _ignore)
    assert result.is_error is True
    assert "没有为 .md 配置格式化命令" in text_of(result)
    assert ".txt" in text_of(result)


async def test_a_missing_file_is_reported_before_any_command_runs(workdir: Path) -> None:
    tool = create_format_tool(
        settings_with((sys.executable, "-c", TRIM_SCRIPT, "{path}")), cwd=str(workdir)
    )
    result = await tool.execute("call_1", {"path": "ghost.txt"}, None, _ignore)
    assert result.is_error is True
    assert "文件不存在" in text_of(result)


@pytest.mark.skipif(shutil.which("ruff") is None, reason="需要 ruff（本仓库的开发依赖）")
async def test_real_ruff_format_rewrites_the_file(workdir: Path) -> None:
    target = workdir / "demo.py"
    target.write_text("def f( a,b ):\n    return  a+b\n", encoding="utf-8")
    tool = create_format_tool(
        FormatSettings(commands={".py": ("ruff", "format", "{path}")}), cwd=str(workdir)
    )
    result = await tool.execute("call_1", {"path": "demo.py"}, None, _ignore)
    assert result.is_error is False
    assert "changed" in text_of(result)
    formatted = target.read_text(encoding="utf-8")
    assert formatted == "def f(a, b):\n    return a + b\n"
