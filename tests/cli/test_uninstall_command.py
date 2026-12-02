"""``braid uninstall``：卸载 uv tool 安装，再删除全局数据目录。

进程级用例走真实 CLI 与临时目录，确认子命令注册、源码安装分支和退出码。工具卸载
分支用临时 ``uv`` 可执行文件记录真实子进程调用，测试不接触本机安装。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping
from io import StringIO
from pathlib import Path

import pytest

from braid_coding_agent.commands import CommandError
from braid_coding_agent.commands.uninstall import (
    UNINSTALL_PENDING,
    Plan,
    build_plan,
    execute,
    run,
    validate_agent_dir,
)

ROOT = Path(__file__).resolve().parents[2]


def write_uv(path: Path) -> Path:
    path.write_text(
        """#!/bin/sh
printf '%s\\n' "$*" >> "$UV_CALL_LOG"
if [ "$1" = "tool" ] && [ "$2" = "list" ]; then
  if [ "$UV_INSTALLED" = "1" ]; then
    printf 'braid-coding-agent v0.1.0\\n- braid\\n'
  fi
  exit 0
fi
if [ "$1" = "tool" ] && [ "$2" = "uninstall" ]; then
  printf 'uninstalled\\n'
  exit "${UV_UNINSTALL_CODE:-0}"
fi
printf 'unexpected arguments\\n' >&2
exit 3
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def uv_plan(
    tmp_path: Path,
    *,
    keep_data: bool = False,
    source_root: Path | None = None,
) -> tuple[Plan, Path, Path]:
    agent_dir = tmp_path / "home" / ".braid"
    agent_dir.mkdir(parents=True)
    (agent_dir / "settings.json").write_text('{"config_version": 1}\n', encoding="utf-8")
    cwd = tmp_path / "project"
    cwd.mkdir()
    uv = write_uv(tmp_path / "uv")
    plan = build_plan(
        agent_dir=agent_dir,
        cwd=cwd,
        source_root=source_root,
        keep_data=keep_data,
        home=tmp_path / "home",
        uv=str(uv),
    )
    return plan, agent_dir, uv


def run_cli(
    agent_dir: Path,
    *args: str,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    base = {key: value for key, value in os.environ.items() if not key.startswith("BRAID_")}
    base["BRAID_AGENT_DIR"] = str(agent_dir)
    if env is not None:
        base.update(env)
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", "uninstall", *args],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=base,
        timeout=60.0,
    )


def test_help_lists_the_two_deletion_targets(tmp_path: Path) -> None:
    agent_dir = tmp_path / "home" / ".braid"
    agent_dir.mkdir(parents=True)
    out = StringIO()

    code = run(["--help"], agent_dir=agent_dir, cwd=str(tmp_path), out=out)

    assert code == 0
    assert "braid uninstall" in out.getvalue()
    assert "--keep-data" in out.getvalue()
    assert "~/.braid/" in out.getvalue()
    assert agent_dir.is_dir()


def test_unknown_argument_is_a_usage_error(tmp_path: Path) -> None:
    with pytest.raises(CommandError, match="未知参数"):
        run(["--all"], agent_dir=tmp_path / ".braid", cwd=str(tmp_path), out=StringIO())


def test_yes_uninstalls_the_tool_then_removes_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, agent_dir, _ = uv_plan(tmp_path)
    log = tmp_path / "calls.txt"
    monkeypatch.setenv("UV_CALL_LOG", str(log))
    monkeypatch.setenv("UV_INSTALLED", "1")
    out = StringIO()

    code = execute(plan, assume_yes=True, out=out)

    assert code == 0
    assert log.read_text(encoding="utf-8").splitlines() == [
        "tool list",
        "tool uninstall braid-coding-agent",
    ]
    assert not agent_dir.exists()
    assert "已卸载 uv tool" in out.getvalue()
    assert "已删除全局数据目录" in out.getvalue()
    assert "钥匙串中的凭证没有改动" in out.getvalue()


def test_keep_data_removes_only_the_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan, agent_dir, _ = uv_plan(tmp_path, keep_data=True)
    log = tmp_path / "calls.txt"
    monkeypatch.setenv("UV_CALL_LOG", str(log))
    monkeypatch.setenv("UV_INSTALLED", "1")
    out = StringIO()

    code = execute(plan, assume_yes=True, out=out)

    assert code == 0
    assert agent_dir.is_dir()
    assert (agent_dir / "settings.json").is_file()
    assert log.read_text(encoding="utf-8").splitlines() == [
        "tool list",
        "tool uninstall braid-coding-agent",
    ]
    assert "按 --keep-data 保留全局数据目录" in out.getvalue()


def test_missing_tool_still_removes_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan, agent_dir, _ = uv_plan(tmp_path)
    log = tmp_path / "calls.txt"
    monkeypatch.setenv("UV_CALL_LOG", str(log))
    monkeypatch.setenv("UV_INSTALLED", "0")
    out = StringIO()

    code = execute(plan, assume_yes=True, out=out)

    assert code == 0
    assert log.read_text(encoding="utf-8").splitlines() == ["tool list"]
    assert not agent_dir.exists()
    assert "跳过工具卸载" in out.getvalue()


def test_missing_data_directory_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, agent_dir, _ = uv_plan(tmp_path)
    for child in sorted(agent_dir.iterdir()):
        child.unlink()
    agent_dir.rmdir()
    log = tmp_path / "calls.txt"
    monkeypatch.setenv("UV_CALL_LOG", str(log))
    monkeypatch.setenv("UV_INSTALLED", "0")
    out = StringIO()

    code = execute(plan, assume_yes=True, out=out)

    assert code == 0
    assert not agent_dir.exists()
    assert "不存在，跳过" in out.getvalue()


def test_without_yes_in_a_non_tty_it_changes_nothing(tmp_path: Path) -> None:
    plan, agent_dir, _ = uv_plan(tmp_path)
    out = StringIO()

    code = execute(plan, assume_yes=False, out=out)

    assert code == UNINSTALL_PENDING
    assert agent_dir.is_dir()
    assert "没有终端可以确认" in out.getvalue()
    assert "braid uninstall --yes" in out.getvalue()


def test_tool_failure_stops_before_data_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, agent_dir, _ = uv_plan(tmp_path)
    log = tmp_path / "calls.txt"
    monkeypatch.setenv("UV_CALL_LOG", str(log))
    monkeypatch.setenv("UV_INSTALLED", "1")
    monkeypatch.setenv("UV_UNINSTALL_CODE", "9")

    with pytest.raises(CommandError, match="卸载 braid-coding-agent 失败"):
        execute(plan, assume_yes=True, out=StringIO())

    assert agent_dir.is_dir()
    assert "tool uninstall braid-coding-agent" in log.read_text(encoding="utf-8")


def test_source_install_keeps_the_checkout_and_removes_data(tmp_path: Path) -> None:
    source = tmp_path / "checkout"
    source.mkdir()
    plan, agent_dir, _ = uv_plan(tmp_path, source_root=source)
    out = StringIO()

    code = execute(plan, assume_yes=True, out=out)

    assert code == 0
    assert source.is_dir()
    assert not agent_dir.exists()
    assert "当前是源码安装" in out.getvalue()


def test_source_install_with_keep_data_changes_nothing(tmp_path: Path) -> None:
    source = tmp_path / "checkout"
    source.mkdir()
    plan, agent_dir, _ = uv_plan(tmp_path, source_root=source, keep_data=True)

    code = execute(plan, assume_yes=True, out=StringIO())

    assert code == 0
    assert source.is_dir()
    assert agent_dir.is_dir()


def test_root_home_and_working_directory_are_refused(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()

    with pytest.raises(CommandError, match="文件系统根目录"):
        validate_agent_dir(Path("/"), cwd=project, home=tmp_path / "home")

    home = tmp_path / "home"
    home.mkdir()
    with pytest.raises(CommandError, match="用户主目录"):
        validate_agent_dir(home, cwd=project, home=home)

    with pytest.raises(CommandError, match="当前工作目录"):
        validate_agent_dir(tmp_path, cwd=project, home=tmp_path.parent / "other-home")


def test_a_symlink_data_directory_is_refused(tmp_path: Path) -> None:
    target = tmp_path / "real-data"
    target.mkdir()
    link = tmp_path / "linked-data"
    link.symlink_to(target, target_is_directory=True)

    with pytest.raises(CommandError, match="符号链接"):
        validate_agent_dir(link, cwd=tmp_path / "project", home=tmp_path / "home")

    assert target.is_dir()


def test_cli_in_a_source_checkout_deletes_only_the_isolated_data(tmp_path: Path) -> None:
    agent_dir = tmp_path / "home" / ".braid"
    agent_dir.mkdir(parents=True)
    (agent_dir / "settings.json").write_text('{"config_version": 1}\n', encoding="utf-8")

    result = run_cli(agent_dir, "--yes")

    assert result.returncode == 0, result.stderr
    assert not agent_dir.exists()
    assert "当前是源码安装" in result.stdout
    assert "已删除全局数据目录" in result.stdout
