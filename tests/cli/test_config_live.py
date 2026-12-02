"""真实端点实测：配置层级与凭证链在真请求上成立。

```bash
uv run --env-file .env pytest tests/cli/test_config_live.py -m network -q -s
```

**请求预算：2 次对话（硬上限 3）。** ``braid models`` 与 ``braid auth`` 不消耗 token，
只有两次 ``-p`` 会计入预算。

1. **配置决定模型**：``--config`` 给出的文件里写着 ``default_model``，命令行不给
   ``--model``。请求真的发到那个 provider/id 上，说明"默认模型来自配置"不是一句空话。
2. **钥匙串提供密钥**：``braid auth login`` 把一个只在本次运行存在的 provider 名写进系统
   钥匙串，配置里给它一个**没有设置**的环境变量名。请求成功说明凭证链落到了第二层；
   结束时 ``braid auth logout`` 删掉那条记录。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]
API_KEY_ENV = "DEEPSEEK_API_KEY"

#: 硬性请求上限。超过它直接断言失败，宁可测试红也不要继续花钱。
MAX_REQUESTS = 3

QUESTION = "用一句话说明什么是配置层级，不要使用任何工具。"

#: 本次运行独占的 provider 名：钥匙串里的账户名就是它，结束时删掉。
KEYCHAIN_PROVIDER = f"ds-kc-{uuid.uuid4().hex[:8]}"

requests = {"n": 0}


def run_cli(
    *args: str, home: Path, project: Path, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    # HOME 保持真实：系统钥匙串按它定位 login keychain，改掉之后写入会失败。
    # 全局配置目录改由 BRAID_AGENT_DIR 指到临时位置，配置这一层仍然是隔离的。
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(project),
        env={
            **os.environ,
            "BRAID_AGENT_DIR": str(home / ".braid"),
        },
        timeout=300.0,
    )


def run_chat(*args: str, home: Path, project: Path) -> subprocess.CompletedProcess[str]:
    requests["n"] += 1
    assert requests["n"] <= MAX_REQUESTS, f"实测请求数超过上限 {MAX_REQUESTS}，已中止"
    return run_cli(*args, home=home, project=project)


def final_assistant(result: subprocess.CompletedProcess[str]) -> dict[str, object]:
    records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    messages = [
        record
        for record in records
        if record["type"] == "message_end" and record["message"]["role"] == "assistant"
    ]
    assert messages, result.stdout[-2000:]
    return messages[-1]["message"]  # type: ignore[no-any-return]


def text_of(message: dict[str, object]) -> str:
    blocks = message["content"]
    assert isinstance(blocks, list)
    return "".join(str(block["text"]) for block in blocks if block["type"] == "text")  # type: ignore[index]


def write_config(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


@pytest.mark.skipif(not os.environ.get(API_KEY_ENV), reason=f"没有 {API_KEY_ENV}")
def test_default_model_from_extra_config_serves_a_real_request(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    extra = write_config(
        tmp_path / "extra.json",
        {
            "default_model": "ds-alt/deepseek-flash",
            "providers": {
                "ds-alt": {
                    "base_url": "https://api.deepseek.com/v1",
                    "env_key": "DEEPSEEK_API_KEY",
                }
            },
            "models": {
                "ds-alt/deepseek-flash": {
                    "context_window": 1048576,
                    "max_tokens": 512,
                }
            },
        },
    )

    listed = run_cli("models", "--config", str(extra), home=tmp_path / "home", project=project)
    assert listed.returncode == 0, listed.stderr
    # 目录视图与真正的请求读同一份配置：默认项、来源、凭证都写在同一屏。
    assert "* ds-alt/deepseek-flash" in listed.stdout
    assert f"默认模型：ds-alt/deepseek-flash（来自 {extra}）" in listed.stdout
    assert "ds-alt ← 环境变量 DEEPSEEK_API_KEY" in listed.stdout

    result = run_chat(
        "--mode",
        "json",
        QUESTION,
        "--config",
        str(extra),
        "--no-session",
        "--no-context-files",
        home=tmp_path / "home",
        project=project,
    )
    assert result.returncode == 0, result.stderr

    message = final_assistant(result)
    assert message["provider"] == "ds-alt"
    assert message["model"] == "deepseek-flash"
    assert message["stopReason"] == "stop"
    assert text_of(message).strip(), "回答是空的"
    usage = message["usage"]
    assert isinstance(usage, dict)
    print(
        f"\n[live] 配置默认模型 requests={requests['n']} "
        f"input={usage['input']} output={usage['output']}"
    )


@pytest.mark.skipif(not os.environ.get(API_KEY_ENV), reason=f"没有 {API_KEY_ENV}")
def test_keychain_secret_serves_a_real_request(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    home = tmp_path / "home"
    # 环境变量名故意挑一个进程里不存在的：解析只能落到钥匙串上。
    env_name = f"{KEYCHAIN_PROVIDER.upper().replace('-', '_')}_API_KEY"
    assert env_name not in os.environ
    extra = write_config(
        tmp_path / "keychain.json",
        {
            "default_model": f"{KEYCHAIN_PROVIDER}/deepseek-flash",
            "providers": {
                KEYCHAIN_PROVIDER: {
                    "base_url": "https://api.deepseek.com/v1",
                    "env_key": env_name,
                }
            },
            "models": {
                f"{KEYCHAIN_PROVIDER}/deepseek-flash": {
                    "context_window": 1048576,
                    "max_tokens": 512,
                }
            },
        },
    )

    login = run_cli(
        "auth",
        "login",
        KEYCHAIN_PROVIDER,
        "--key-stdin",
        "--config",
        str(extra),
        home=home,
        project=project,
        stdin=f"{os.environ[API_KEY_ENV]}\n",
    )
    assert login.returncode == 0, login.stderr
    try:
        status = run_cli("auth", "status", "--config", str(extra), home=home, project=project)
        assert status.returncode == 0, status.stderr
        assert f"{KEYCHAIN_PROVIDER}" in status.stdout
        assert "Keyring" in status.stdout

        result = run_chat(
            "--mode",
            "json",
            QUESTION,
            "--config",
            str(extra),
            "--no-session",
            "--no-context-files",
            home=home,
            project=project,
        )
        assert result.returncode == 0, result.stderr

        message = final_assistant(result)
        assert message["provider"] == KEYCHAIN_PROVIDER
        assert message["stopReason"] == "stop"
        assert text_of(message).strip(), "回答是空的"
        usage = message["usage"]
        assert isinstance(usage, dict)
        print(
            f"\n[live] 钥匙串密钥 requests={requests['n']} "
            f"input={usage['input']} output={usage['output']}"
        )
    finally:
        logout = run_cli(
            "auth", "logout", KEYCHAIN_PROVIDER, "--config", str(extra), home=home, project=project
        )
        assert logout.returncode == 0, logout.stderr
