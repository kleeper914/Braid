"""真实端点实测：从 DeepSeek 的 ``GET /models`` 拉清单，再用拉到的模型发一次请求。

```bash
uv run --env-file .env pytest tests/cli/test_model_discovery_live.py -m network -q -s
```

**请求预算：1 次对话（硬上限 2）**，外加两次不消耗 token 的 ``GET /models``。

1. 配置里声明一个只在配置里存在的 provider（``ds-alt``），它挂一个占位模型；
   ``--refresh-models`` 之后端点自己的两个模型（``deepseek-flash``、``deepseek-v4-pro``）
   应该以"端点刷新"的身份出现。
2. 用其中一个刷出来的模型发一条真实请求：这证明刷新带进来的上下文长度、输出上限
   （1M / 384K）不会被端点拒绝。
3. 再刷一次内置的 ``deepseek``：它的清单应与内置目录一致，即"新增 0 个"——内置条目
   不是拍脑袋写的，是端点自己列的。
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
API_KEY_ENV = "DEEPSEEK_API_KEY"
MAX_REQUESTS = 2

CONFIG = {
    "providers": {
        "ds-alt": {
            "base_url": "https://api.deepseek.com/v1",
            "env_key": "DEEPSEEK_API_KEY",
            "discover": True,
        }
    },
    "models": {"ds-alt/placeholder": {"context_window": 8000, "max_tokens": 1000}},
}

QUESTION = "用一句话说明什么是模型目录，不要使用任何工具。"

requests = {"n": 0}


def run_cli(
    *args: str, home: Path, project: Path, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=str(project),
        env={
            **os.environ,
            "HOME": str(home),
            "BRAID_AGENT_DIR": str(home / ".braid"),
        },
        timeout=300.0,
    )


def run_chat(*args: str, home: Path, project: Path) -> subprocess.CompletedProcess[str]:
    requests["n"] += 1
    assert requests["n"] <= MAX_REQUESTS, f"实测请求数超过上限 {MAX_REQUESTS}，已中止"
    return run_cli(*args, home=home, project=project)


@pytest.mark.skipif(not os.environ.get(API_KEY_ENV), reason=f"没有 {API_KEY_ENV}")
def test_refresh_pulls_and_then_serves_a_real_request(tmp_path: Path) -> None:
    project = tmp_path / "project"
    home = tmp_path / "home"
    config = project / ".braid" / "settings.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps(CONFIG), encoding="utf-8")

    refresh = run_cli(
        "--repl",
        "--no-session",
        "--no-context-files",
        "--model",
        "ds-alt/placeholder",
        "--refresh-models",
        home=home,
        project=project,
        stdin="/models\n/quit\n",
    )
    assert refresh.returncode == 0, refresh.stderr
    assert "ds-alt：新增 2 个（deepseek-flash、deepseek-v4-pro）" in refresh.stderr, refresh.stderr
    assert "ds-alt/deepseek-flash · DeepSeek-V4.1-Flash · 上下文 1048576 · 输出 393216" in (
        refresh.stdout
    ), refresh.stdout
    assert "端点刷新" in refresh.stdout

    cache = json.loads((home / ".braid" / "models-cache.json").read_text(encoding="utf-8"))
    assert [m["id"] for m in cache["providers"]["ds-alt"]["models"]] == [
        "deepseek-flash",
        "deepseek-v4-pro",
    ]
    print(f"\n[live] 刷新 request=0 cache={json.dumps(cache['providers']['ds-alt'])}"[:600])

    answer = run_chat(
        "--mode",
        "json",
        QUESTION,
        "--model",
        "ds-alt/deepseek-v4-pro",
        "--no-session",
        "--no-context-files",
        home=home,
        project=project,
    )
    assert answer.returncode == 0, answer.stderr
    records = [json.loads(line) for line in answer.stdout.splitlines() if line.strip()]
    finals = [
        record
        for record in records
        if record["type"] == "message_end" and record["message"]["role"] == "assistant"
    ]
    message = finals[-1]["message"]
    assert message["model"] == "deepseek-v4-pro"
    assert message["stopReason"] == "stop"
    usage = message["usage"]
    print(
        f"\n[live] 刷出来的模型 requests={requests['n']} "
        f"input={usage['input']} output={usage['output']}"
    )


@pytest.mark.skipif(not os.environ.get(API_KEY_ENV), reason=f"没有 {API_KEY_ENV}")
def test_builtin_catalog_matches_the_endpoint(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    home = tmp_path / "home"

    result = run_cli(
        "--repl",
        "--no-session",
        "--no-context-files",
        "--model",
        "deepseek/deepseek-flash",
        "--refresh-models",
        home=home,
        project=project,
        stdin="/quit\n",
    )

    assert result.returncode == 0, result.stderr
    # 内置条目与端点清单一致：没有"新增"，只有可能出现的数值更新。
    assert "deepseek：新增 0 个" in result.stderr, result.stderr
    print(f"\n[live] 内置目录与端点对比：{result.stderr.strip().splitlines()[0]}")
