"""后端探测：把「文件在不在」与「沙箱能不能真的用」区分开。

探测用一个真实的最小调用。测试用两种桩可执行文件覆盖两条分支——探测成功与探测失败
——因为这两种结果决定了 CLI 是继续运行还是拒绝启动。
"""

from __future__ import annotations

import stat
import sys
from pathlib import Path

import pytest

from braid_coding_agent.sandbox.backend import (
    SandboxUnavailableError,
    detect_backend,
    probe_bubblewrap,
    probe_seatbelt,
)


def _script(path: Path, exit_code: int, stderr: str) -> str:
    """写一个可执行的 shell 桩：退出码与 stderr 由参数决定。"""
    path.write_text(f"#!/bin/sh\necho {stderr!r} >&2\nexit {exit_code}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def test_probe_reports_the_first_stderr_line(workspace: Path) -> None:
    stub = _script(workspace / "sandbox-exec", 71, "sandbox-exec: sandbox_apply: denied")
    reason = probe_seatbelt(stub)
    assert reason is not None
    assert "sandbox_apply: denied" in reason


def test_probe_succeeds_on_zero_exit(workspace: Path) -> None:
    stub = _script(workspace / "bwrap", 0, "")
    assert probe_bubblewrap(stub) is None


def test_probe_reports_a_missing_binary(workspace: Path) -> None:
    reason = probe_seatbelt(str(workspace / "not-here"))
    assert reason is not None
    assert "无法执行" in reason


def test_detect_returns_backend_when_probe_passes(workspace: Path) -> None:
    stub = _script(workspace / "sandbox-exec", 0, "")
    backend = detect_backend(executable=stub, platform="darwin")
    assert backend.name == "seatbelt"
    assert backend.executable == stub
    assert backend.probe() is None


def test_detect_raises_with_reason_and_hint_when_probe_fails(workspace: Path) -> None:
    stub = _script(workspace / "sandbox-exec", 71, "sandbox_apply: Operation not permitted")
    with pytest.raises(SandboxUnavailableError) as excinfo:
        detect_backend(executable=stub, platform="darwin")
    message = excinfo.value.message()
    assert "沙箱不可用（seatbelt）" in message
    assert "sandbox_apply" in message
    # 失败必须给出可执行的下一步，而不只是"失败了"。
    assert "修复方式" in message


def test_windows_requires_wsl() -> None:
    with pytest.raises(SandboxUnavailableError) as excinfo:
        detect_backend(platform="win32")
    assert "WSL" in excinfo.value.message()


def test_platform_rejects_foreign_backend() -> None:
    with pytest.raises(SandboxUnavailableError) as excinfo:
        detect_backend("bubblewrap", platform="darwin")
    assert "不支持后端" in excinfo.value.message()


def test_linux_without_bwrap_reports_the_install_command() -> None:
    # 在 macOS 上探 Linux 分支：PATH 上没有 bwrap，错误里必须带安装命令。
    if sys.platform == "linux":
        pytest.skip("本机就是 Linux，缺 bwrap 时这条断言由 packaging 环境决定")
    with pytest.raises(SandboxUnavailableError) as excinfo:
        detect_backend(platform="linux")
    message = excinfo.value.message()
    assert "bubblewrap" in message
    assert "apt install" in message
