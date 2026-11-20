"""settings.json 的进程级行为：目录、`--model`、默认模型与凭证来源。

全部离线：设置文件写的是假端点，断言只到"目录里能看到 / 选中了哪个模型"，
不发起任何模型请求。真实请求在 network 标记的用例里单独做。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def run_cli(
    *args: str, home: Path, cwd: Path | None = None, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "HOME": str(home),
        "BRAID_AGENT_DIR": str(home / ".braid"),
        "BRAID_MODEL": "",
        "BRAID_THINKING": "",
        # 开发机上的钥匙串可能有同名账户；测试只看来源文案，不读真 Key。
        "DEEPSEEK_API_KEY": "",
        "OPENAI_API_KEY": "",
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


def write_settings(home: Path, body: str) -> Path:
    path = home / ".braid" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def catalog(home: Path) -> subprocess.CompletedProcess[str]:
    return run_cli("models", "--cwd", str(home), home=home)


def test_models_lists_settings_provider_and_source(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    path = write_settings(
        home,
        json.dumps(
            {
                "base_url": "https://gateway.example.com/v1",
                "apikey": "sk-not-real",
                "model": "flash-1",
                "context_window": 64000,
                "max_tokens": 2048,
            }
        ),
    )

    result = catalog(home)

    assert result.returncode == 0, result.stderr
    assert "custom/flash-1" in result.stdout
    assert "上下文 64000" in result.stdout
    assert str(path) in result.stdout
    assert "custom ← settings.json" in result.stdout


def test_default_model_from_settings_is_used(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    write_settings(
        home,
        json.dumps(
            {
                "providers": {
                    "gateway": {
                        "base_url": "https://gateway.example.com/v1",
                        "apikey": "sk-not-real",
                        "api": "openai-responses",
                        "models": ["resp-1"],
                        "context_window": 100000,
                        "max_tokens": 4096,
                    }
                },
                "default_model": "gateway/resp-1",
            }
        ),
    )

    result = run_cli(
        "--mode",
        "rpc",
        "--no-session",
        "--no-context-files",
        "--cwd",
        str(home),
        home=home,
        stdin='{"id":"1","type":"get_state"}\n',
    )

    assert result.returncode == 0, result.stderr
    reply = next(
        json.loads(line) for line in result.stdout.splitlines() if line.strip().startswith("{")
    )
    state = reply["data"]
    assert state["model"]["provider"] == "gateway"
    assert state["model"]["id"] == "resp-1"
    assert state["model"]["api"] == "openai-responses"


def test_explicit_model_overrides_settings_default(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    write_settings(
        home,
        json.dumps(
            {
                "base_url": "https://gateway.example.com/v1",
                "apikey": "sk-not-real",
                "model": "flash-1",
            }
        ),
    )

    result = run_cli(
        "--model",
        "custom/flash-1",
        "--mode",
        "rpc",
        "--no-session",
        "--no-context-files",
        "--cwd",
        str(home),
        home=home,
        stdin='{"id":"1","type":"get_state"}\n',
    )

    assert result.returncode == 0, result.stderr
    reply = next(
        json.loads(line) for line in result.stdout.splitlines() if line.strip().startswith("{")
    )
    selected = reply["data"]["model"]
    assert selected["provider"] == "custom"
    assert selected["id"] == "flash-1"


def test_unknown_model_lists_settings_entry(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    write_settings(
        home,
        json.dumps(
            {
                "base_url": "https://gateway.example.com/v1",
                "apikey": "sk-not-real",
                "model": "flash-1",
            }
        ),
    )

    result = run_cli("--model", "custom/typo", "--no-context-files", home=home)

    assert result.returncode != 0
    assert "custom/flash-1" in result.stderr


def test_invalid_settings_fails_before_session_created(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    write_settings(home, '{"base_url": "https://x",}')

    result = run_cli("--no-context-files", home=home)

    assert result.returncode != 0
    assert "settings.json" in result.stderr
