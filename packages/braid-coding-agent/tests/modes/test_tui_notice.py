"""全屏 TUI 的后台诊断进入记录区，不直接写终端。"""

from __future__ import annotations

import pytest
from prompt_toolkit.output import DummyOutput
from tui_helpers import build_tui


async def test_notify_appends_to_transcript(capsys: pytest.CaptureFixture[str]) -> None:
    tui = build_tui(DummyOutput())

    tui.notify("[agents] ignored: 忽略不支持的字段 targets", role="warn")

    snapshot = tui.model.snapshot()
    assert snapshot.transcript[-1].kind == "notice"
    assert snapshot.transcript[-1].text == "[agents] ignored: 忽略不支持的字段 targets"
    assert snapshot.transcript[-1].level == "warn"
    assert capsys.readouterr().err == ""
