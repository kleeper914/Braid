"""配置层级：``--config``、环境变量与命令行的优先级（进程级，全部离线）。

单层的字段校验在包级 ``test_config_layers.py``；这里只断言"最后一个写入者赢"在真实
进程里成立，以及写错时退出码与 stderr 的形状。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from braid_ai.types import UserMessage
from braid_coding_agent.session import SessionManager

ROOT = Path(__file__).resolve().parents[2]


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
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
        "BRAID_AGENT_DIR": str(home / ".braid"),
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


def run_states(
    project: Path,
    home: Path,
    requests: list[dict[str, object]],
    *args: str,
) -> list[dict[str, object]]:
    """按顺序执行多条 RPC 请求，返回每条 ``response`` 的 data。"""
    result = run_cli(
        "--mode",
        "rpc",
        "--no-context-files",
        "--model",
        "deepseek/deepseek-flash",
        *args,
        home=home,
        project=project,
        stdin="".join(json.dumps(request, ensure_ascii=False) + "\n" for request in requests),
    )
    assert result.returncode == 0, result.stderr
    records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    states: list[dict[str, object]] = []
    for record in records:
        if record["type"] != "response":
            continue
        assert record["success"] is True, record
        states.append(record["data"])
    return states


def test_extra_config_file_overrides_the_project_file(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(
        project / ".braid" / "settings.json",
        {"default_model": "deepseek/deepseek-flash"},
    )
    extra = write(tmp_path / "extra.json", {"default_model": "openai/gpt-6.1-sol"})

    state = run_state(project, tmp_path / "home", "--config", str(extra), explicit_model=False)

    model = state["model"]
    assert isinstance(model, dict)
    assert (model["provider"], model["id"]) == ("openai", "gpt-6.1-sol")


def test_env_var_overrides_the_extra_config_file(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    extra = write(tmp_path / "extra.json", {"default_model": "openai/gpt-6.1-sol"})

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
    extra = write(tmp_path / "extra.json", {"default_modle": "deepseek/deepseek-flash"})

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
        str(tmp_path / "nope.json"),
        "--no-session",
        "--no-context-files",
        home=tmp_path / "home",
        project=project,
    )

    assert result.returncode == 1
    assert "配置文件不存在" in result.stderr


def test_models_marks_the_project_default(tmp_path: Path) -> None:
    home = tmp_path / "home"
    write(
        home / ".braid" / "settings.json",
        {"default_model": "deepseek/deepseek-flash"},
    )
    project = tmp_path / "project"
    write(
        project / ".braid" / "settings.json",
        {"default_model": "openai/gpt-6.1-sol"},
    )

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
    assert str(project / ".braid" / "settings.json") in result.stdout


def test_models_command_reports_both_config_files(tmp_path: Path) -> None:
    home = tmp_path / "home"
    global_file = write(
        home / ".braid" / "settings.json",
        {"default_model": "deepseek/deepseek-flash"},
    )
    project = tmp_path / "project"
    project_file = write(project / ".braid" / "settings.json", {"default_thinking": "low"})

    result = run_cli("models", home=home, project=project)

    assert result.returncode == 0, result.stderr
    assert str(global_file) in result.stdout
    assert str(project_file) in result.stdout


def test_compaction_settings_reach_the_session(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(
        project / ".braid" / "settings.json",
        {"compaction": {"reserve_tokens": 2048}},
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
        project / ".braid" / "settings.json",
        {"compaction": {"enabled": False}},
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


def test_effort_level_from_settings_reaches_the_session(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(project / ".braid" / "settings.json", {"effortLevel": "low"})

    state = run_state(project, tmp_path / "home")

    assert state["thinkingLevel"] == "low"


def test_model_effort_entry_wins_over_effort_level(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(
        project / ".braid" / "settings.json",
        {
            "effortLevel": "high",
            "models": {"deepseek/deepseek-flash": {"effort": "low"}},
        },
    )

    state = run_state(project, tmp_path / "home")

    assert state["thinkingLevel"] == "low"


def test_model_effort_auto_does_not_hide_effort_level(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(
        project / ".braid" / "settings.json",
        {
            "effortLevel": "low",
            "models": {"deepseek/deepseek-flash": {"effort": "auto"}},
        },
    )

    state = run_state(project, tmp_path / "home")

    assert state["thinkingLevel"] == "low"


def test_cli_effort_overrides_settings(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(project / ".braid" / "settings.json", {"effortLevel": "low"})

    state = run_state(project, tmp_path / "home", "--effort", "max")

    assert state["thinkingLevel"] == "max"


def test_cli_effort_auto_falls_through_to_settings(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(project / ".braid" / "settings.json", {"effortLevel": "low"})

    state = run_state(project, tmp_path / "home", "--effort", "auto")

    assert state["thinkingLevel"] == "low"


def test_cli_effort_auto_prefers_the_model_entry_over_effort_level(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(
        project / ".braid" / "settings.json",
        {
            "effortLevel": "high",
            "models": {"deepseek/deepseek-flash": {"effort": "low"}},
        },
    )

    state = run_state(project, tmp_path / "home", "--effort", "auto")

    assert state["thinkingLevel"] == "low"


def test_model_switch_re_resolves_the_configured_effort(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(
        project / ".braid" / "settings.json",
        {
            "effortLevel": "high",
            "models": {"deepseek/deepseek-v4-pro": {"effort": "low"}},
        },
    )

    states = run_states(
        project,
        tmp_path / "home",
        [
            {"id": "1", "type": "get_state"},
            {"id": "2", "type": "set_model", "provider": "deepseek", "modelId": "deepseek-v4-pro"},
            {"id": "3", "type": "get_state"},
        ],
    )

    assert states[0]["thinkingLevel"] == "high"
    assert states[2]["thinkingLevel"] == "low"


def test_env_thinking_overrides_the_model_effort(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(
        project / ".braid" / "settings.json",
        {
            "effortLevel": "low",
            "models": {"deepseek/deepseek-flash": {"effort": "low"}},
        },
    )

    state = run_state(
        project,
        tmp_path / "home",
        env={"BRAID_THINKING": "high"},
    )

    assert state["thinkingLevel"] == "high"


def test_env_thinking_auto_falls_through_to_the_model_effort(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(
        project / ".braid" / "settings.json",
        {
            "effortLevel": "high",
            "models": {"deepseek/deepseek-flash": {"effort": "low"}},
        },
    )

    state = run_state(
        project,
        tmp_path / "home",
        env={"BRAID_THINKING": "auto"},
    )

    assert state["thinkingLevel"] == "low"


def test_env_thinking_auto_falls_through_to_the_effort_level(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(project / ".braid" / "settings.json", {"effortLevel": "low"})

    state = run_state(
        project,
        tmp_path / "home",
        env={"BRAID_THINKING": "auto"},
    )

    assert state["thinkingLevel"] == "low"


def test_default_auto_uses_the_model_default_effort(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()

    state = run_state(project, tmp_path / "home")

    # deepseek-flash 的内置默认档位是 high；没有任何配置时 auto 取它。
    assert state["thinkingLevel"] == "high"


def test_flat_model_id_profile_reaches_the_session(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(
        project / ".braid" / "settings.json",
        {
            "base_url": "http://127.0.0.1:9/v1",
            "env_key": "LOCAL_API_KEY",
            "model": "deepseek-v4-flash",
            "context_window": 256000,
            "max_tokens": 131072,
        },
    )

    state = run_state(
        project,
        tmp_path / "home",
        "--model",
        "custom/deepseek-v4-flash",
        explicit_model=False,
    )

    model = state["model"]
    assert isinstance(model, dict)
    assert model["provider"] == "custom"
    assert model["id"] == "deepseek-v4-flash"
    assert state["thinkingLevel"] == "high"


def test_thinking_is_a_compatibility_alias_for_effort(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()

    state = run_state(project, tmp_path / "home", "--thinking", "low")

    assert state["thinkingLevel"] == "low"


def test_resumed_session_effort_wins_over_the_startup_value(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    manager = SessionManager.create(str(project), str(tmp_path / "sessions"))
    manager.append_message(UserMessage(timestamp=1_700_000_000_000, content="早先的一问"))
    manager.append_thinking_level_change("max")
    session_file = manager.get_session_file()
    assert session_file is not None
    manager.release_lock()

    state = run_state(
        project,
        tmp_path / "home",
        "--session",
        session_file,
        "--effort",
        "low",
    )

    assert state["thinkingLevel"] == "max"


def test_resumed_auto_effort_uses_the_startup_value(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(project / ".braid" / "settings.json", {"effortLevel": "low"})
    manager = SessionManager.create(str(project), str(tmp_path / "sessions"))
    manager.append_message(UserMessage(timestamp=1_700_000_000_000, content="早先的一问"))
    manager.append_thinking_level_change("auto")
    session_file = manager.get_session_file()
    assert session_file is not None
    manager.release_lock()

    state = run_state(
        project,
        tmp_path / "home",
        "--session",
        session_file,
        "--effort",
        "high",
    )

    assert state["thinkingLevel"] == "high"


def test_resumed_auto_effort_resolves_the_settings(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write(project / ".braid" / "settings.json", {"effortLevel": "low"})
    manager = SessionManager.create(str(project), str(tmp_path / "sessions"))
    manager.append_message(UserMessage(timestamp=1_700_000_000_000, content="早先的一问"))
    manager.append_thinking_level_change("auto")
    session_file = manager.get_session_file()
    assert session_file is not None
    manager.release_lock()

    state = run_state(
        project,
        tmp_path / "home",
        "--session",
        session_file,
    )

    assert state["thinkingLevel"] == "low"
