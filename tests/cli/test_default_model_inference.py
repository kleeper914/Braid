"""无显式模型时的默认推断：从凭证可用的 provider 里选，而不是落到测试用的 faux。

用户 ``braid auth login deepseek`` 之后裸跑 ``braid`` 应当直接用 deepseek 启动。
此前选择链最后兜底 ``faux/faux-1``，faux 需要 --script，于是报出引导错误。
本测试把「凭证可用 → 推断成默认」钉成契约，覆盖多家凭证、无凭证与免密端点。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from braid_coding_agent.cli import infer_model_spec
from braid_coding_agent.config import AgentConfig, load_config
from braid_coding_agent.credentials import Credentials, KeychainError


class EmptyKeychain:
    """测试用钥匙串：可用但永远查不到记录，避免读本机真实凭证。"""

    @property
    def name(self) -> str:
        return "Empty Keyring"

    @property
    def available(self) -> bool:
        return True

    def get(self, provider_id: str) -> str | None:
        return None

    def set(self, provider_id: str, secret: str) -> None:
        raise KeychainError("测试钥匙串只读")

    def delete(self, provider_id: str) -> bool:
        return False


TWO_PROVIDERS = {
    "providers": {
        "first": {"base_url": "http://127.0.0.1:8001/v1", "env_key": "FIRST_KEY"},
        "second": {"base_url": "http://127.0.0.1:8002/v1", "env_key": "SECOND_KEY"},
    },
    "models": {
        "first/alpha": {"context_window": 8000, "max_tokens": 1000},
        "second/beta": {"context_window": 8000, "max_tokens": 1000},
    },
}


def config_with(tmp_path: Path, document: dict[str, object]) -> AgentConfig:
    path = tmp_path / ".braid" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return load_config(agent_dir=tmp_path / "agent", cwd=str(tmp_path), env={})


def test_infers_first_provider_with_a_credential(tmp_path: Path) -> None:
    config = config_with(tmp_path, TWO_PROVIDERS)
    credentials = Credentials(config, env={"SECOND_KEY": "k"}, keychain=EmptyKeychain())

    assert infer_model_spec(config, credentials) == "second/beta"


def test_uses_first_model_when_provider_has_several(tmp_path: Path) -> None:
    config = config_with(
        tmp_path,
        {
            "providers": {
                "first": {
                    "base_url": "http://127.0.0.1:8001/v1",
                    "env_key": "FIRST_KEY",
                }
            },
            "models": {
                "first/alpha": {"context_window": 8000, "max_tokens": 1000},
                "first/gamma": {"context_window": 8000, "max_tokens": 1000},
            },
        },
    )
    credentials = Credentials(config, env={"FIRST_KEY": "k"}, keychain=EmptyKeychain())

    assert infer_model_spec(config, credentials) == "first/alpha"


def test_returns_none_when_no_provider_has_a_credential(tmp_path: Path) -> None:
    config = config_with(tmp_path, TWO_PROVIDERS)
    credentials = Credentials(config, env={}, keychain=EmptyKeychain())

    assert infer_model_spec(config, credentials) is None


def test_keyless_provider_counts_as_available(tmp_path: Path) -> None:
    config = config_with(
        tmp_path,
        {
            "providers": {"local": {"base_url": "http://127.0.0.1:8001/v1"}},
            "models": {"local/alpha": {"context_window": 8000, "max_tokens": 1000}},
        },
    )
    credentials = Credentials(config, env={}, keychain=EmptyKeychain())

    assert infer_model_spec(config, credentials) == "local/alpha"


def test_keychain_credential_counts_as_available(tmp_path: Path) -> None:
    """braid auth login 写进系统钥匙串的凭证同样能推断出默认模型。"""

    class KeychainWithSecret(EmptyKeychain):
        def get(self, provider_id: str) -> str | None:
            return "stored-key" if provider_id == "first" else None

    config = config_with(tmp_path, TWO_PROVIDERS)
    credentials = Credentials(config, env={}, keychain=KeychainWithSecret())

    assert infer_model_spec(config, credentials) == "first/alpha"


def test_script_flag_keeps_faux_fallback_even_with_credentials(tmp_path: Path) -> None:
    """给了 --script 就是要用 faux 做测试，凭证推断不能抢走这个选择。

    没给 --model 时 spec 会兜底 faux，配合 --script 注册 faux provider；若此时按凭证
    推断成真实端点，就会撞上「--script 只对 faux 有效」。这条测试守住那条边界。
    """
    root = Path(__file__).resolve().parents[2]
    hello = root / "fixtures" / "scripts" / "hello.json"
    project = tmp_path / "project"
    project.mkdir()
    (project / ".braid").mkdir()
    (project / ".braid" / "settings.json").write_text(
        json.dumps(
            {
                "providers": {
                    "ds": {
                        "base_url": "http://127.0.0.1:9/v1",
                        "env_key": "DS_TEST_KEY",
                    }
                },
                "models": {"ds/local-model": {"context_window": 8000, "max_tokens": 1000}},
            }
        ),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "BRAID_AGENT_DIR": str(tmp_path / "home" / ".braid"),
        "DS_TEST_KEY": "test-key",
        "BRAID_MODEL": "",
        "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "-p",
            "你好",
            "--script",
            str(hello),
            "--no-session",
            "--no-context-files",
        ],
        capture_output=True,
        text=True,
        cwd=str(project),
        env=env,
        timeout=60.0,
    )
    assert result.returncode == 0, result.stderr
    assert "你好！我是 Braid 的 faux 模型。" in result.stdout


def test_bare_start_uses_credentialed_provider_without_script(tmp_path: Path) -> None:
    """登录真实端点后裸跑 braid：选中的是那家端点，不再报 faux 缺脚本的错。

    RPC 的 get_state 只回报选中的模型，不发真实请求，也不产生费用。
    """
    project = tmp_path / "project"
    project.mkdir()
    (project / ".braid").mkdir()
    (project / ".braid" / "settings.json").write_text(
        json.dumps(
            {
                "providers": {
                    "ds": {
                        "base_url": "http://127.0.0.1:9/v1",
                        "env_key": "DS_TEST_KEY",
                    }
                },
                "models": {"ds/local-model": {"context_window": 8000, "max_tokens": 1000}},
            }
        ),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "BRAID_AGENT_DIR": str(tmp_path / "home" / ".braid"),
        "DS_TEST_KEY": "test-key",
        "DEEPSEEK_API_KEY": "",
        "OPENAI_API_KEY": "",
        "BRAID_MODEL": "",
        # 屏蔽本机钥匙串：断言只依赖注入的 DS_TEST_KEY，不受开发机登录状态影响。
        "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--mode",
            "rpc",
            "--no-session",
            "--no-context-files",
        ],
        input='{"id":"1","type":"get_state"}\n',
        capture_output=True,
        text=True,
        cwd=str(project),
        env=env,
        timeout=60.0,
    )
    assert result.returncode == 0, result.stderr
    assert "faux 模型需要" not in result.stderr
    records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    response = next(record for record in records if record["type"] == "response")
    model = response["data"]["model"]
    assert (model["provider"], model["id"]) == ("ds", "local-model")
