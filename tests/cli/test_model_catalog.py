"""模型目录：配置声明、覆盖、解析与错误文案（进程级，全部离线）。

缺陷的形状是"真实端点只有一家、加一家就得改代码"，所以断言点在进程边界上：

- ``/models`` 是否列出配置文件声明的条目，且带上下文窗口、输入能力与价格；
- ``--model`` 的三种写法（``provider/id``、裸 id、裸 id + ``--provider``）是否都能定位；
- 目录里没有的名字是否给出"可用清单"；
- 项目配置是否按字段覆盖全局配置；
- 会话记录的模型是否在恢复时被用上，显式 ``--model`` 是否写进会话文件。

所有用例把 ``HOME`` 与 ``BRAID_AGENT_DIR`` 都指到临时目录：开发机上的
``~/.braid/settings.json`` 会改变目录内容，让它参与断言等于让测试依赖个人的 dotfiles。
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
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"

LOCAL_PROVIDER = {
    "providers": {"local": {"base_url": "http://127.0.0.1:8000/v1"}},
    "models": {
        "local/coder-32b": {
            "name": "Local Coder",
            "context_window": 32768,
            "max_tokens": 4096,
        }
    },
}


def write_config(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def run_cli(
    *args: str,
    home: Path,
    cwd: Path | None = None,
    stdin: str | None = None,
    agent_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "HOME": str(home),
        # 全局配置目录显式指到临时位置：开发机上设过同名变量时测试也要自洽。
        "BRAID_AGENT_DIR": str(agent_dir if agent_dir is not None else home / ".braid"),
        # 环境变量那一层保持为空：用例靠配置文件声明 provider，不靠开发机上的导出。
        "BRAID_MODEL": "",
        "BRAID_THINKING": "",
    }
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(cwd or ROOT),
        env=env,
        timeout=60.0,
    )


def repl(
    project: Path, home: Path, *args: str, stdin: str = "/models\n/quit\n"
) -> subprocess.CompletedProcess[str]:
    return run_cli(
        "--repl",
        "--no-session",
        "--no-context-files",
        "--cwd",
        str(project),
        *args,
        home=home,
        stdin=stdin,
    )


def rpc_state(
    project: Path,
    home: Path,
    *args: str,
    agent_dir: Path | None = None,
) -> dict[str, object]:
    """跑一次 ``get_state``，返回它的 ``data``。不发起任何模型请求。"""
    result = run_cli(
        "--mode",
        "rpc",
        "--no-context-files",
        "--cwd",
        str(project),
        *args,
        home=home,
        agent_dir=agent_dir,
        stdin='{"id":"1","type":"get_state"}\n',
    )
    assert result.returncode == 0, result.stderr
    records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    response = next(record for record in records if record["type"] == "response")
    assert response["success"] is True, response
    return response["data"]


def session_entries(path: Path) -> list[dict[str, object]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def make_session(project: Path, sessions: Path) -> Path:
    """用库造一个"上一轮用的是 local/thinker"的会话文件。

    落盘是懒的，只有 user/assistant 消息才会建文件，所以先追加一句用户消息；
    ``model_change`` 是这次要覆盖的那个旧选择。
    """
    manager = SessionManager.create(str(project), str(sessions))
    manager.append_message(UserMessage(timestamp=1_700_000_000_000, content="早先的一问"))
    manager.append_model_change("local", "thinker")
    path = manager.get_session_file()
    assert path is not None
    return Path(path)


def test_models_lists_the_config_declared_catalog(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write_config(project / ".braid" / "settings.json", LOCAL_PROVIDER)

    result = repl(project, tmp_path / "home", "--model", "local/coder-32b")

    assert result.returncode == 0, result.stderr
    # 条目带上下文窗口、输出上限与输入能力：这三个数决定"切过去会发生什么"。
    assert "local/coder-32b · Local Coder · 上下文 32768 · 输出 4096 · 输入 text" in result.stdout
    # 内置条目仍在目录里，配置文件是"追加"而不是"替换"。
    assert "deepseek/deepseek-flash" in result.stdout
    assert "openai/gpt-6.1-sol" in result.stdout


def test_models_command_lists_the_same_catalog(tmp_path: Path) -> None:
    """``braid models`` 与 ``/models`` 读同一份目录：模型集合必须一致。"""
    project = tmp_path / "project"
    write_config(project / ".braid" / "settings.json", LOCAL_PROVIDER)

    listed = run_cli("models", "--cwd", str(project), home=tmp_path / "home")
    assert listed.returncode == 0, listed.stderr
    repl_out = repl(project, tmp_path / "home", "--model", "local/coder-32b")

    specs = ["local/coder-32b", "deepseek/deepseek-flash", "openai/gpt-6-sol"]
    for spec in specs:
        assert spec in listed.stdout
        assert spec in repl_out.stdout
    # 价格只出现在目录视图里：切模型时也要能看出"这个模型贵不贵"。
    assert "价格 0.15/0.6" in listed.stdout


def test_project_config_overrides_a_global_entry(tmp_path: Path) -> None:
    home = tmp_path / "home"
    agent_dir = home / ".braid"
    write_config(
        agent_dir / "settings.json",
        {
            "providers": {"local": {"base_url": "http://127.0.0.1:8000/v1"}},
            "models": {"local/coder-32b": {"context_window": 32768, "max_tokens": 4096}},
        },
    )
    project = tmp_path / "project"
    write_config(
        project / ".braid" / "settings.json",
        {"models": {"local/coder-32b": {"context_window": 4096}}},
    )

    result = repl(project, home, "--model", "local/coder-32b")

    assert result.returncode == 0, result.stderr
    # 项目文件只写了上下文长度，输出上限从全局条目继承。
    assert "上下文 4096 · 输出 4096" in result.stdout


def test_global_config_dir_env_var_moves_the_catalog(tmp_path: Path) -> None:
    agent_dir = tmp_path / "elsewhere"
    write_config(agent_dir / "settings.json", LOCAL_PROVIDER)
    project = tmp_path / "project"
    project.mkdir()

    result = run_cli(
        "--repl",
        "--no-session",
        "--no-context-files",
        "--cwd",
        str(project),
        "--model",
        "local/coder-32b",
        home=tmp_path / "home",
        agent_dir=agent_dir,
        stdin="/models\n/quit\n",
    )

    assert result.returncode == 0, result.stderr
    assert "local/coder-32b" in result.stdout


def test_default_model_chooses_the_model_and_thinking_level(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write_config(
        project / ".braid" / "settings.json",
        {
            "default_model": "local/thinker",
            "default_thinking": "high",
            "providers": {"local": {"base_url": "http://127.0.0.1:8000/v1"}},
            "models": {
                "local/thinker": {
                    "context_window": 65536,
                    "max_tokens": 8192,
                    "reasoning": True,
                }
            },
        },
    )

    state = rpc_state(project, tmp_path / "home")

    model = state["model"]
    assert isinstance(model, dict)
    assert model["provider"] == "local"
    assert model["id"] == "thinker"
    assert state["thinkingLevel"] == "high"
    # 两个数字进的是会话层持有的模型对象：压缩阈值按 contextWindow 算，
    # 请求体的输出预算按 maxTokens 填（--max-tokens 缺省时）。
    assert model["contextWindow"] == 65536
    assert model["maxTokens"] == 8192


def test_unknown_provider_names_the_available_ones(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()

    result = run_cli(
        "-p",
        "hi",
        "--model",
        "nope/x",
        "--no-session",
        "--no-context-files",
        "--cwd",
        str(project),
        home=tmp_path / "home",
    )

    assert result.returncode == 1
    assert "未知 provider: nope" in result.stderr
    assert "deepseek" in result.stderr and "openai" in result.stderr


def test_unknown_model_names_the_available_ones(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write_config(project / ".braid" / "settings.json", LOCAL_PROVIDER)

    result = run_cli(
        "-p",
        "hi",
        "--model",
        "local/nope",
        "--no-session",
        "--no-context-files",
        "--cwd",
        str(project),
        home=tmp_path / "home",
    )

    assert result.returncode == 1
    assert "未知模型: local/nope" in result.stderr
    assert "local/coder-32b" in result.stderr


def test_bare_model_id_is_resolved_across_providers(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()

    result = repl(project, tmp_path / "home", "--model", "gpt-6.1-sol", stdin="/quit\n")

    assert result.returncode == 0, result.stderr
    assert "braid 0.1.1 · openai/gpt-6.1-sol" in result.stdout


def test_provider_flag_takes_a_bare_model_id(tmp_path: Path) -> None:
    project = tmp_path / "project"
    write_config(project / ".braid" / "settings.json", LOCAL_PROVIDER)

    result = repl(
        project,
        tmp_path / "home",
        "--provider",
        "local",
        "--model",
        "coder-32b",
        stdin="/quit\n",
    )

    assert result.returncode == 0, result.stderr
    assert "braid 0.1.1 · local/coder-32b" in result.stdout


def test_broken_config_stops_before_the_session_file(tmp_path: Path) -> None:
    project = tmp_path / "project"
    sessions = project / "sessions"
    path = write_config(
        project / ".braid" / "settings.json",
        {"providers": {"local": {"baseUrl": "http://127.0.0.1:8000/v1"}}},
    )

    result = run_cli(
        "-p",
        "hi",
        "--session-dir",
        str(sessions),
        "--no-context-files",
        "--cwd",
        str(project),
        home=tmp_path / "home",
    )

    assert result.returncode == 1
    assert "未知字段 baseUrl" in result.stderr
    assert str(path) in result.stderr
    # 配置错误发生在装配之前：一个会话文件都不该留下。
    assert not list(sessions.rglob("*.jsonl"))


def test_explicit_model_on_resume_is_recorded_and_reused(tmp_path: Path) -> None:
    project = tmp_path / "project"
    sessions = tmp_path / "sessions"
    write_config(
        project / ".braid" / "settings.json",
        {
            "providers": {"local": {"base_url": "http://127.0.0.1:8000/v1"}},
            "models": {"local/thinker": {"context_window": 65536, "max_tokens": 8192}},
        },
    )
    session_file = make_session(project, sessions)

    # 恢复时显式换一家：选择要落进会话，否则进程退出后"这次用的哪个模型"就丢了。
    switched = rpc_state(
        project,
        tmp_path / "home",
        "--session",
        str(session_file),
        "--model",
        "openai/gpt-6.1-sol",
    )
    model = switched["model"]
    assert isinstance(model, dict)
    assert (model["provider"], model["id"]) == ("openai", "gpt-6.1-sol")

    last = session_entries(session_file)[-1]
    assert last["type"] == "model_change"
    assert (last["provider"], last["modelId"]) == ("openai", "gpt-6.1-sol")

    # 第三次不给 --model：会话记录里的模型就是这次要用的那个。
    resumed = rpc_state(project, tmp_path / "home", "--session", str(session_file))
    model = resumed["model"]
    assert isinstance(model, dict)
    assert (model["provider"], model["id"]) == ("openai", "gpt-6.1-sol")


def test_faux_is_not_marked_unavailable(tmp_path: Path) -> None:
    """``--script`` 注册的 faux 不在配置里，但它不需要凭证——不能标成不可用。"""
    project = tmp_path / "project"
    project.mkdir()

    result = repl(
        project,
        tmp_path / "home",
        "--model",
        "faux/faux-1",
        "--script",
        str(HELLO),
        stdin="/models\n/quit\n",
    )

    assert result.returncode == 0, result.stderr
    row = next(line for line in result.stdout.splitlines() if "faux/faux-1 · Faux Model" in line)
    assert "不可用" not in row


def test_faux_is_still_the_offline_default(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()

    result = run_cli(
        "-p",
        "hi",
        "--no-session",
        "--no-context-files",
        "--cwd",
        str(project),
        home=tmp_path / "home",
    )

    assert result.returncode == 1
    assert "faux 模型需要 --script" in result.stderr

    runnable = run_cli(
        "-p",
        "hi",
        "--model",
        "faux/faux-1",
        "--script",
        str(HELLO),
        "--no-session",
        "--no-context-files",
        "--cwd",
        str(project),
        home=tmp_path / "home",
    )
    assert runnable.returncode == 0, runnable.stderr
    assert runnable.stdout.strip()
