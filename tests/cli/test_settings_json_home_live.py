"""真实 ``~/.braid/settings.json`` 的端到端实测（network 标记，默认跳过）。

前置条件：把 ``.env.user`` 的三项写进 ``~/.braid/settings.json``（写法见执行记录）。
本用例**不注入任何环境变量、不改 HOME、不建临时目录**，直接用当前用户的真实
全局配置跑一次模型调用，用来回答"settings.json 里的 Key 到底有没有真的被用上"。

运行：

```bash
uv run pytest tests/cli/test_settings_json_home_live.py -m network -q -s
```

预算：1 次请求（硬上限），并带 ``--no-retry``，失败不会自动重试放大请求数。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]
MAX_REQUESTS = 1
_budget = {"requests": 0}


def _settings() -> Path | None:
    path = Path.home() / ".braid" / "settings.json"
    return path if path.is_file() else None


def test_settings_json_values_match_env_user() -> None:
    """零请求核对：真实 settings.json 的三项确实来自 .env.user。"""
    env_file = ROOT / ".env.user"
    if not env_file.is_file():
        pytest.skip("没有找到 .env.user")
    path = _settings()
    if path is None:
        pytest.skip("没有找到 ~/.braid/settings.json")

    env_values: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            env_values[key.strip()] = value.strip()
    document = json.loads(path.read_text(encoding="utf-8"))

    assert document["base_url"] == env_values["BASE_URL"]
    assert document["model"] == env_values["MODEL_NAME"]
    assert document["apikey"] == env_values["API_KEY"]
    print("\n[核对] settings.json 的 base_url / model / apikey 与 .env.user 完全一致")


def test_real_home_settings_json_drives_a_real_request() -> None:
    path = _settings()
    if path is None:
        pytest.skip(f"没有找到 {path}，请先按执行记录写入 ~/.braid/settings.json")
    document = json.loads(path.read_text(encoding="utf-8"))
    model = document.get("model")
    if not model:
        pytest.skip("settings.json 里没有 model")
    assert document.get("apikey"), "settings.json 里没有 apikey"
    print(f"\n[配置] {path}（权限 {oct(path.stat().st_mode & 0o777)}）")
    print(f"[配置] base_url = {document.get('base_url')}")
    print(f"[配置] model    = {model}")
    print(f"[配置] apikey   = <已读取，长度 {len(document['apikey'])}>")

    _budget["requests"] += 1
    if _budget["requests"] > MAX_REQUESTS:
        pytest.fail(f"超出实测预算（{MAX_REQUESTS} 次请求）")

    # 不传 HOME / BRAID_AGENT_DIR 覆盖：让 CLI 走真实的 ~/.braid。
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"BRAID_AGENT_DIR", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"}
    }
    env["BRAID_MODEL"] = ""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "-p",
            "--no-session",
            "--no-context-files",
            "--no-retry",
            "--max-tokens",
            "64",
            "--model",
            f"custom/{model}",
            "--cwd",
            str(ROOT),
            "只回答两个字：收到",
        ],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=env,
        timeout=120.0,
    )
    print(f"[实测] stdout:\n{result.stdout}")
    print(f"[实测] stderr:\n{result.stderr}")
    assert result.returncode == 0, f"退出码 {result.returncode}"
    assert "收到" in result.stdout, "真实端点没有返回预期内容"
    assert _budget["requests"] <= MAX_REQUESTS
