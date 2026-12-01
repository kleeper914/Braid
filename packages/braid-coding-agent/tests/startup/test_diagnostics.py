"""后台诊断出口：未绑定界面时写 stderr，绑定后交给界面显示。"""

from __future__ import annotations

import pytest

from braid_coding_agent.startup.diagnostics import RuntimeDiagnostics


def test_unbound_diagnostics_write_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    diagnostics = RuntimeDiagnostics()

    diagnostics.emit("[agents] ignored: 忽略不支持的字段 targets")

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "[agents] ignored: 忽略不支持的字段 targets\n"


def test_bound_diagnostics_do_not_touch_the_terminal(capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[tuple[str, str]] = []
    diagnostics = RuntimeDiagnostics()
    diagnostics.bind(lambda text, role: seen.append((text, role)))

    diagnostics.emit("[agents] skipped: frontmatter 解析失败", role="err")

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert seen == [("[agents] skipped: frontmatter 解析失败", "err")]
