"""``braid setup``：首次安装后准备全局目录，并保持重复执行安全。

这组用例走真实子进程，确认用户取得的退出码、文件与提示都来自实际安装入口。
安装脚本另用一份假的 ``uv`` 与 ``braid`` 验证调用顺序，不触碰本机真实目录。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from braid_coding_agent.config import load_config
from braid_coding_agent.config_files import CONFIG_FILE_NAME

ROOT = Path(__file__).resolve().parents[2]


def run(
    agent_dir: Path,
    *args: str,
    cwd: Path,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    base = {key: value for key, value in os.environ.items() if not key.startswith("BRAID_")}
    base["BRAID_AGENT_DIR"] = str(agent_dir)
    if env is not None:
        base.update(env)
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", "setup", *args],
        capture_output=True,
        text=True,
        cwd=str(cwd),
        env=base,
        timeout=60.0,
    )


def write_executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def test_setup_creates_the_global_layout_and_a_loadable_config(tmp_path: Path) -> None:
    agent_dir = tmp_path / "home" / ".braid"
    project = tmp_path / "project"
    project.mkdir()

    result = run(agent_dir, cwd=project)

    assert result.returncode == 0, result.stderr
    assert agent_dir.is_dir()
    assert (agent_dir / CONFIG_FILE_NAME).is_file()
    permissions = agent_dir / "permissions.json"
    assert permissions.is_file()
    document = json.loads(permissions.read_text(encoding="utf-8"))
    assert document["version"] == 1
    assert document["allow"]
    assert document["ask"]
    assert document["deny"]
    for name in ("agents", "sessions", "skills"):
        assert (agent_dir / name).is_dir()
    config = load_config(agent_dir=agent_dir, cwd=str(project), env={})
    assert config.config_version == 1
    assert "braid auth login" in result.stdout
    assert "braid doctor" in result.stdout


def test_setup_keeps_an_existing_config_byte_for_byte(tmp_path: Path) -> None:
    agent_dir = tmp_path / "home" / ".braid"
    agent_dir.mkdir(parents=True)
    config = agent_dir / CONFIG_FILE_NAME
    original = '{\n  "config_version": 1\n}\n'
    config.write_text(original, encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()

    result = run(agent_dir, cwd=project)

    assert result.returncode == 0, result.stderr
    assert config.read_text(encoding="utf-8") == original
    assert "保留原内容" in result.stdout
    assert (agent_dir / "permissions.json").is_file()
    for name in ("agents", "sessions", "skills"):
        assert (agent_dir / name).is_dir()


def test_setup_is_idempotent(tmp_path: Path) -> None:
    agent_dir = tmp_path / "home" / ".braid"
    project = tmp_path / "project"
    project.mkdir()

    first = run(agent_dir, cwd=project)
    second = run(agent_dir, cwd=project)

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    assert "已经初始化" in second.stdout
    assert "已创建" not in second.stdout


def test_setup_rejects_unknown_arguments(tmp_path: Path) -> None:
    result = run(tmp_path / "home" / ".braid", "--overwrite", cwd=tmp_path)

    assert result.returncode == 1
    assert "未知参数" in result.stderr


def test_setup_stops_on_a_legacy_toml_config(tmp_path: Path) -> None:
    agent_dir = tmp_path / "home" / ".braid"
    agent_dir.mkdir(parents=True)
    legacy = agent_dir / "config.toml"
    legacy.write_text("config_version = 1\n", encoding="utf-8")

    result = run(agent_dir, cwd=tmp_path)

    assert result.returncode == 1
    assert "旧版 TOML 配置不再读取" in result.stderr
    assert CONFIG_FILE_NAME in result.stderr
    assert not (agent_dir / CONFIG_FILE_NAME).exists()


def test_setup_help_lists_the_generated_layout(tmp_path: Path) -> None:
    result = run(tmp_path / "home" / ".braid", "--help", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert "braid setup" in result.stdout
    assert "会话/技能/子代理目录" in result.stdout
    assert not (tmp_path / "home").exists()


def test_install_script_runs_setup_with_the_installed_entry(tmp_path: Path) -> None:
    tool_bin = tmp_path / "tool-bin"
    tool_bin.mkdir()
    call_log = tmp_path / "calls.txt"
    write_executable(
        tool_bin / "uv",
        """#!/bin/sh
printf '%s\\n' "$*" >> "$BRAID_UV_LOG"
if [ "$1" = "tool" ] && [ "$2" = "dir" ] && [ "$3" = "--bin" ]; then
  printf '%s\\n' "$FAKE_TOOL_BIN"
fi
exit 0
""",
    )
    write_executable(
        tool_bin / "braid",
        """#!/bin/sh
printf '%s\\n' "$*" >> "$BRAID_CALL_LOG"
if [ "$1" = "--version" ]; then
  printf 'braid 0.1.0\\n'
fi
exit 0
""",
    )
    dist = tmp_path / "dist"
    dist.mkdir()
    for name in (
        "braid_ai",
        "braid_agent",
        "braid_coding_agent",
        "braid_durable",
        "braid_mcp",
        "braid_tui",
    ):
        (dist / f"{name}-0.1.0-py3-none-any.whl").write_bytes(b"")
    uv_log = tmp_path / "uv-calls.txt"
    environment = {
        "PATH": f"{tool_bin}:{os.defpath}",
        "HOME": str(tmp_path / "home"),
        "FAKE_TOOL_BIN": str(tool_bin),
        "BRAID_CALL_LOG": str(call_log),
        "BRAID_UV_LOG": str(uv_log),
    }

    result = subprocess.run(
        ["bash", str(ROOT / "install.sh"), str(dist)],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=environment,
        timeout=60.0,
    )

    assert result.returncode == 0, result.stderr
    assert call_log.read_text(encoding="utf-8").splitlines() == ["--version", "setup"]
    install_call = next(
        line
        for line in uv_log.read_text(encoding="utf-8").splitlines()
        if line.startswith("tool install")
    )
    assert "braid_ai-0.1.0-py3-none-any.whl" in install_call
    assert "braid_coding_agent-0.1.0-py3-none-any.whl" in install_call
    assert "--with" in install_call
    assert "Installation complete" in result.stdout
