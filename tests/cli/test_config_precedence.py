"""配置层级：``--config``、环境变量与命令行的优先级（进程级，全部离线）。

单层的字段校验在包级 ``test_config_layers.py``；这里只断言"最后一个写入者赢"在真实
进程里成立，以及写错时退出码与 stderr 的形状。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def write(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")
    return path


def run_cli(
    *args: str,
    home: Path,
    project: Path,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged = {
        **os.environ,
        "HOME": str(home),
        "BRAID_AGENT_DIR": str(home / ".braid" / "agent"),
        "BRAID_MODEL": "",
        "BRAID_THINKING": "",
        "BRAID_COMPACTION_ENABLED": "",
        "BRAID_COMPACTION_RESERVE_TOKENS": "",
        "BRAID_COMPACTION_KEEP_RECENT_TOKENS": "",
    }
    if env:
        merged.update(env)
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(project),
        env=merged,
        timeout=60.0,
    )


def state_of(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    assert result.returncode == 0, result.stderr
    records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    response = next(record for record in records if record["type"] == "response")
    assert response["success"] is True, response
    return response["data"]


def run_state(
    project: Path,
    home: Path,
    *args: str,
    env: dict[str, str] | None = None,
    explicit_model: bool = True,
) -> dict[str, object]:
    """跑一次 ``get_state``。

    ``explicit_model`` 默认给一个模型：没有默认模型的目录会落到缺 ``--script`` 的
    faux 上。断言"默认模型来自哪一层"的用例要关掉它——命令行永远最高。
    """
    command = ["--mode", "rpc", "--no-context-files"]
    if explicit_model:
        command += ["--model", "deepseek/deepseek-flash"]
    return state_of(
        run_cli(
            *command,
            *args,
            home=home,
            project=project,
            stdin='{"id":"1","type":"get_state"}\n',
            env=env,
        )
    )


def test_extra_config_file_overrides_the_project_file(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(project / ".braid" / "config.toml", 'default_model = "deepseek/deepseek-flash"\n')
    extra = write(tmp_path / "extra.toml", 'default_model = "openai/gpt-6.1-sol"\n')

    state = run_state(project, tmp_path / "home", "--config", str(extra), explicit_model=False)

    model = state["model"]
    assert isinstance(model, dict)
    assert (model["provider"], model["id"]) == ("openai", "gpt-6.1-sol")


def test_env_var_overrides_the_extra_config_file(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    extra = write(tmp_path / "extra.toml", 'default_model = "openai/gpt-6.1-sol"\n')

    state = run_state(
        project,
        tmp_path / "home",
        "--config",
        str(extra),
        env={"BRAID_MODEL": "deepseek/deepseek-v4-pro"},
        explicit_model=False,
    )

    model = state["model"]
    assert isinstance(model, dict)
    assert (model["provider"], model["id"]) == ("deepseek", "deepseek-v4-pro")


def test_broken_extra_config_names_the_file_and_the_key(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    extra = write(tmp_path / "extra.toml", 'default_modle = "deepseek/deepseek-flash"\n')

    result = run_cli(
        "-p",
        "hi",
        "--config",
        str(extra),
        "--no-session",
        "--no-context-files",
        home=tmp_path / "home",
        project=project,
    )

    assert result.returncode == 1
    assert str(extra) in result.stderr
    assert "default_modle" in result.stderr


def test_missing_extra_config_is_an_error(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()

    result = run_cli(
        "-p",
        "hi",
        "--config",
        str(tmp_path / "nope.toml"),
        "--no-session",
        "--no-context-files",
        home=tmp_path / "home",
        project=project,
    )

    assert result.returncode == 1
    assert "配置文件不存在" in result.stderr


def test_models_marks_the_project_default(tmp_path: Path) -> None:
    home = tmp_path / "home"
    write(home / ".braid" / "agent" / "config.toml", 'default_model = "deepseek/deepseek-flash"\n')
    project = tmp_path / "project"
    write(project / ".braid" / "config.toml", 'default_model = "openai/gpt-6.1-sol"\n')

    result = run_cli(
        "--repl",
        "--no-session",
        "--no-context-files",
        home=home,
        project=project,
        stdin="/models\n/quit\n",
    )

    assert result.returncode == 0, result.stderr
    # 项目配置压过全局配置：星号落在后写的那条上。
    assert "* openai/gpt-6.1-sol" in result.stdout
    assert "默认模型：openai/gpt-6.1-sol（来自 " in result.stdout
    assert str(project / ".braid" / "config.toml") in result.stdout


def test_models_command_reports_both_config_files(tmp_path: Path) -> None:
    home = tmp_path / "home"
    global_file = write(
        home / ".braid" / "agent" / "config.toml", 'default_model = "deepseek/deepseek-flash"\n'
    )
    project = tmp_path / "project"
    project_file = write(project / ".braid" / "config.toml", 'default_thinking = "low"\n')

    result = run_cli("models", home=home, project=project)

    assert result.returncode == 0, result.stderr
    assert str(global_file) in result.stdout
    assert str(project_file) in result.stdout


def test_compaction_settings_reach_the_session(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(
        project / ".braid" / "config.toml",
        """
        [compaction]
        reserve_tokens = 2048
        """,
    )

    state = run_state(project, tmp_path / "home")

    context = state["context"]
    assert isinstance(context, dict)
    assert state["autoCompactionEnabled"] is True
    # 触发线 = 上下文窗口 - 预留。两个数字都来自配置，不是写死的默认值。
    assert context["reserveTokens"] == 2048
    assert context["threshold"] == context["contextWindow"] - 2048


def test_disabling_compaction_removes_the_threshold(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(
        project / ".braid" / "config.toml",
        """
        [compaction]
        enabled = false
        """,
    )

    state = run_state(project, tmp_path / "home")

    context = state["context"]
    assert isinstance(context, dict)
    assert state["autoCompactionEnabled"] is False
    # 关掉自动压缩后没有触发线：`/context` 会显示"本次进程不设触发线"。
    assert context["reserveTokens"] is None
    assert context["threshold"] is None


def test_env_var_can_disable_compaction(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()

    state = run_state(project, tmp_path / "home", env={"BRAID_COMPACTION_ENABLED": "false"})

    assert state["autoCompactionEnabled"] is False
