"""LSP 测试共用的构造函数：指向假服务器的设置与临时目录里的样例文件。

放在独立模块里而不是 ``conftest``：pytest 按顶层模块收集测试，从 ``conftest``
导入会让模块名依赖收集顺序（与 ``tests/skills/skill_files.py`` 同一理由）。
"""

from __future__ import annotations

import sys
from pathlib import Path

from braid_coding_agent.lsp import LspServerSettings, LspSettings

FIXTURES = Path(__file__).resolve().parents[4] / "fixtures" / "lsp"
SERVER_SCRIPT = FIXTURES / "server.py"


def fake_server_settings(
    *,
    extensions: tuple[str, ...] = (".py",),
    timeout_seconds: float = 10.0,
    env: dict[str, str] | None = None,
    root_markers: tuple[str, ...] = (".git",),
) -> LspSettings:
    """指向假服务器的设置。每个用例自己建一份，避免进程在用例之间残留。"""
    return LspSettings(
        servers=(
            LspServerSettings(
                name="fake",
                command=(sys.executable, "-u", str(SERVER_SCRIPT)),
                extensions=extensions,
                language_id="python",
                root_markers=root_markers,
                env=env or {},
                timeout_seconds=timeout_seconds,
            ),
        )
    )


def write(path: Path, text: str) -> Path:
    """写一个 UTF-8 样例文件并返回路径。"""
    path.write_text(text, encoding="utf-8")
    return path
