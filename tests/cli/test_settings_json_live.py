"""settings.json 自定义供应商的真实端点实测（显式 network 标记，默认跳过）。

运行方式：

```bash
uv run --env-file .env.user pytest tests/cli/test_settings_json_live.py -m network -q -s
```

用例本身不读取 ``.env.user``：三个值由 ``--env-file`` 注入进程环境，再在临时目录里
现场生成 ``~/.braid/settings.json``。子进程的环境里**删掉**所有同名变量与内置两家
厂商的 Key，因此请求能成功只能说明凭证确实来自 settings.json。每次运行硬预算
2 次请求，超限直接 fail。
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
MAX_REQUESTS = 2
_budget = {"requests": 0}


def _credentials() -> tuple[str, str, str] | None:
    base_url = os.environ.get("BASE_URL", "").strip()
    model = os.environ.get("MODEL_NAME", "").strip()
    api_key = os.environ.get("API_KEY", "").strip()
    if not (base_url and model and api_key):
        return None
    return base_url, model, api_key


def _setup(tmp_path: Path, base_url: str, model: str, api_key: str) -> Path:
    home = tmp_path / "home"
    (home / ".braid").mkdir(parents=True)
    # 扁平写法 + 显式 completions：被测端点就是 OpenAI 兼容网关。
    (home / ".braid" / "settings.json").write_text(
        json.dumps(
            {
                "base_url": base_url,
                "apikey": api_key,
                "model": model,
                "api": "openai-completions",
                "context_window": 128000,
                "max_tokens": 64,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return home


def _run(home: Path, prompt: str) -> subprocess.CompletedProcess[str]:
    _budget["requests"] += 1
    if _budget["requests"] > MAX_REQUESTS:
        pytest.fail(f"超出实测预算（{MAX_REQUESTS} 次请求）")
    # 抹掉所有 Key 与地址变量：子进程只能从 settings.json 拿到凭证和端点。
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"BASE_URL", "MODEL_NAME", "API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"}
    }
    env.update(
        {
            "HOME": str(home),
            "BRAID_AGENT_DIR": str(home / ".braid"),
            "BRAID_MODEL": "",
            "BRAID_THINKING": "",
        }
    )
    return subprocess.run(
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
            "--cwd",
            str(home),
            prompt,
        ],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=env,
        timeout=120.0,
    )


def test_settings_json_drives_real_completion(tmp_path: Path) -> None:
    credentials = _credentials()
    if credentials is None:
        pytest.skip(".env.user 的 BASE_URL / MODEL_NAME / API_KEY 未注入")
    base_url, model, api_key = credentials
    home = _setup(tmp_path, base_url, model, api_key)

    result = _run(home, "只回答两个字：收到")

    print(f"\n[实测 1] stdout:\n{result.stdout}")
    print(f"[实测 1] stderr:\n{result.stderr}")
    assert result.returncode == 0, f"stdout={result.stdout!r}\nstderr={result.stderr!r}"
    assert "收到" in result.stdout, f"stdout={result.stdout!r}\nstderr={result.stderr!r}"
    assert _budget["requests"] <= MAX_REQUESTS


def test_settings_json_credential_source_is_visible(tmp_path: Path) -> None:
    """第二次实测：同一份 settings.json 换进程再问一次，确认不是第一次的偶然成功。"""
    credentials = _credentials()
    if credentials is None:
        pytest.skip(".env.user 的 BASE_URL / MODEL_NAME / API_KEY 未注入")
    base_url, model, api_key = credentials
    home = _setup(tmp_path, base_url, model, api_key)

    result = _run(home, "只回答一个数字：7")

    print(f"\n[实测 2] stdout:\n{result.stdout}")
    print(f"[实测 2] stderr:\n{result.stderr}")
    assert result.returncode == 0, f"stdout={result.stdout!r}\nstderr={result.stderr!r}"
    assert "7" in result.stdout, f"stdout={result.stdout!r}\nstderr={result.stderr!r}"
    assert _budget["requests"] <= MAX_REQUESTS
