"""``braid config``：模板、路径状态与旧目录搬迁。

这一组用例盯住四件事：写出的模板能被读取、``--check`` 不落任何字节、有冲突时
一个文件都不动、跑第二遍没有动作。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from braid_coding_agent.config import load_config
from braid_coding_agent.config_files import CONFIG_FILE_NAME, CURRENT_CONFIG_VERSION

ROOT = Path(__file__).resolve().parents[2]


def run(
    agent_dir: Path,
    *args: str,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    base = {key: value for key, value in os.environ.items() if not key.startswith("BRAID_")}
    base["BRAID_AGENT_DIR"] = str(agent_dir)
    if env is not None:
        base.update(env)
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", "config", *args],
        capture_output=True,
        text=True,
        cwd=str(cwd or ROOT),
        env=base,
        timeout=120.0,
    )


def global_config(agent_dir: Path) -> Path:
    return agent_dir / CONFIG_FILE_NAME


def test_init_writes_a_loadable_template(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"

    result = run(agent_dir, "init", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    path = global_config(agent_dir)
    assert path.is_file()
    assert '"config_version": 1' in path.read_text(encoding="utf-8")
    permissions = agent_dir / "permissions.json"
    assert permissions.is_file()
    document = json.loads(permissions.read_text(encoding="utf-8"))
    assert document["allow"]
    assert document["ask"]
    assert document["deny"]
    config = load_config(agent_dir=agent_dir, cwd=str(tmp_path), env={})
    assert config.config_version == CURRENT_CONFIG_VERSION


def test_init_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    run(agent_dir, "init", cwd=tmp_path)
    global_config(agent_dir).write_text('{"config_version": 1}\n', encoding="utf-8")

    refused = run(agent_dir, "init", cwd=tmp_path)

    assert refused.returncode == 1
    assert "已存在" in refused.stderr
    assert global_config(agent_dir).read_text(encoding="utf-8") == '{"config_version": 1}\n'

    forced = run(agent_dir, "init", "--force", cwd=tmp_path)
    assert forced.returncode == 0
    assert '"permission"' in global_config(agent_dir).read_text(encoding="utf-8")


def test_init_can_target_an_explicit_path(tmp_path: Path) -> None:
    target = tmp_path / "custom" / "settings.json"

    result = run(tmp_path / "braid", "init", "--path", str(target), cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert target.is_file()


def test_path_lists_versions_and_flags_the_legacy_directory(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    run(agent_dir, "init", cwd=tmp_path)
    (agent_dir / "agent").mkdir()
    (agent_dir / "agent" / "AGENTS.md").write_text("旧规则\n", encoding="utf-8")

    result = run(agent_dir, "path", cwd=tmp_path)

    assert result.returncode == 0
    assert "（版本 1）" in result.stdout
    assert "（不存在）" in result.stdout
    assert "权限规则" in result.stdout
    assert "permissions.json" in result.stdout
    assert "旧布局" in result.stdout


def test_migrate_check_writes_nothing(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    legacy = agent_dir / "agent"
    legacy.mkdir(parents=True)
    (legacy / "AGENTS.md").write_text("旧规则\n", encoding="utf-8")

    result = run(agent_dir, "migrate", "--check", cwd=tmp_path)

    assert result.returncode == 10
    assert "将要执行" in result.stdout
    assert (legacy / "AGENTS.md").is_file()
    assert not (agent_dir / "AGENTS.md").exists()


def test_migrate_moves_the_legacy_directory(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    legacy = agent_dir / "agent"
    legacy.mkdir(parents=True)
    (legacy / CONFIG_FILE_NAME).write_text('{"config_version": 1}\n', encoding="utf-8")
    (legacy / "skills" / "demo").mkdir(parents=True)
    (legacy / "skills" / "demo" / "SKILL.md").write_text("# 技能\n", encoding="utf-8")

    result = run(agent_dir, "migrate", cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    moved = global_config(agent_dir)
    assert moved.read_text(encoding="utf-8") == '{"config_version": 1}\n'
    assert (agent_dir / "skills" / "demo" / "SKILL.md").is_file()
    assert legacy.is_dir()  # 目录本身不删
    assert "已经空了" in result.stdout


def test_migrate_stops_on_conflicts_without_touching_anything(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    agent_dir.mkdir()
    (agent_dir / "AGENTS.md").write_text("新规则\n", encoding="utf-8")
    legacy = agent_dir / "agent"
    legacy.mkdir()
    (legacy / "AGENTS.md").write_text("旧规则\n", encoding="utf-8")
    (legacy / CONFIG_FILE_NAME).write_text("{}", encoding="utf-8")

    result = run(agent_dir, "migrate", cwd=tmp_path)

    assert result.returncode == 1
    assert "同名" in result.stderr
    assert (legacy / CONFIG_FILE_NAME).is_file()
    assert not global_config(agent_dir).exists()
    assert (agent_dir / "AGENTS.md").read_text(encoding="utf-8") == "新规则\n"


def test_migrate_is_idempotent(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    agent_dir.mkdir()
    legacy = agent_dir / "agent"
    legacy.mkdir()
    (legacy / "AGENTS.md").write_text("旧规则\n", encoding="utf-8")

    first = run(agent_dir, "migrate", cwd=tmp_path)
    second = run(agent_dir, "migrate", cwd=tmp_path)

    assert first.returncode == 0
    assert second.returncode == 0
    assert "没有需要搬迁的内容" in second.stdout


def test_a_future_config_version_is_refused_when_loading(tmp_path: Path) -> None:
    agent_dir = tmp_path / "braid"
    agent_dir.mkdir()
    (global_config(agent_dir)).write_text('{"config_version": 99}\n', encoding="utf-8")

    result = run(agent_dir, "path", cwd=tmp_path)

    assert result.returncode == 0
    assert "高于本程序支持" in result.stdout

    models = subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", "models"],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env={key: value for key, value in os.environ.items() if not key.startswith("BRAID_")}
        | {"BRAID_AGENT_DIR": str(agent_dir)},
        timeout=60.0,
    )
    assert models.returncode == 1
    assert "高于本程序支持" in models.stderr
