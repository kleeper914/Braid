"""凭证解析：环境变量 → 系统钥匙串 → 配置静态值，以及界面用的来源说明。

真实钥匙串的往返（``SystemKeychain``）用独占服务名跑一遍再删掉，其余用例注入
:class:`StubKeychain`：它代表"这台机器没有钥匙串"与"钥匙串读不出来"两种平台状态，
真实机器上没法按需制造。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from braid_coding_agent.config import CONFIG_FILE_NAME, AgentConfig, load_config
from braid_coding_agent.credentials import (
    SERVICE_NAME,
    Credentials,
    KeychainError,
    SystemKeychain,
)
from braid_coding_agent.models_view import catalog_lines

#: 真钥匙串测试用的服务名。每次导入换一个，不会读到开发机上的真实记录。
KEYCHAIN_SERVICE = f"braid-test-{uuid.uuid4().hex}"


class StubKeychain:
    """代表平台状态的钥匙串：没有后端、已上锁、或里面存着一条记录。"""

    def __init__(
        self, *, available: bool = True, broken: bool = False, secret: str | None = None
    ) -> None:
        self._available = available
        self._broken = broken
        self._secret = secret

    @property
    def name(self) -> str:
        return "Stub Keyring"

    @property
    def available(self) -> bool:
        return self._available

    def get(self, provider_id: str) -> str | None:
        if not self._available:
            return None
        if self._broken:
            raise KeychainError("Stub Keyring: 钥匙串已锁定")
        return self._secret

    def set(self, provider_id: str, secret: str) -> None:
        self._secret = secret

    def delete(self, provider_id: str) -> bool:
        existed = self._secret is not None
        self._secret = None
        return existed


@pytest.fixture
def isolated_keychain() -> Iterator[SystemKeychain]:
    store = SystemKeychain(service=KEYCHAIN_SERVICE)
    yield store
    if not store.available:
        return
    store.delete("probe")
    store.delete("local")


def write(path: Path, document: dict[str, object]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def config_with(tmp_path: Path, document: dict[str, object]) -> AgentConfig:
    write(tmp_path / ".braid" / CONFIG_FILE_NAME, document)
    return load_config(agent_dir=tmp_path / "agent", cwd=str(tmp_path), env={})


LOCAL_PROVIDER = {
    "providers": {
        "local": {
            "base_url": "http://127.0.0.1:8000/v1",
            "env_key": "LOCAL_API_KEY",
            "api_key": "static-key",
        }
    },
    "models": {"local/coder": {"context_window": 8000, "max_tokens": 1000}},
}


def test_env_wins_over_keychain_and_static_value(tmp_path: Path) -> None:
    config = config_with(tmp_path, LOCAL_PROVIDER)
    credentials = Credentials(
        config, env={"LOCAL_API_KEY": "env-key"}, keychain=StubKeychain(secret="keychain-key")
    )

    assert credentials.secret("local") == "env-key"
    status = credentials.status("local")
    assert status.source == "env"
    assert status.detail == "环境变量 LOCAL_API_KEY"


def test_keychain_wins_over_the_static_value(tmp_path: Path) -> None:
    config = config_with(tmp_path, LOCAL_PROVIDER)
    credentials = Credentials(config, env={}, keychain=StubKeychain(secret="keychain-key"))

    assert credentials.secret("local") == "keychain-key"
    status = credentials.status("local")
    assert status.source == "keychain"
    assert status.detail == "Stub Keyring local"


def test_static_value_is_the_last_resort(tmp_path: Path) -> None:
    config = config_with(tmp_path, LOCAL_PROVIDER)
    credentials = Credentials(config, env={}, keychain=StubKeychain())

    assert credentials.secret("local") == "static-key"
    status = credentials.status("local")
    assert status.source == "config"
    assert status.detail == "settings.json 里的 api_key"


def test_missing_everything_explains_what_to_do(tmp_path: Path) -> None:
    config = config_with(
        tmp_path,
        {
            "providers": {
                "local": {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "env_key": "LOCAL_API_KEY",
                }
            },
            "models": {"local/coder": {"context_window": 8000, "max_tokens": 1000}},
        },
    )
    credentials = Credentials(config, env={}, keychain=StubKeychain())

    assert credentials.secret("local") is None
    status = credentials.status("local")
    assert status.available is False
    assert "环境变量 LOCAL_API_KEY 为空" in status.detail
    assert "braid auth login local" in status.detail


def test_keyless_provider_is_available_without_a_secret(tmp_path: Path) -> None:
    config = config_with(
        tmp_path,
        {
            "providers": {"ollama": {"base_url": "http://127.0.0.1:11434/v1"}},
            "models": {"ollama/llama": {"context_window": 8000, "max_tokens": 1000}},
        },
    )

    credentials = Credentials(config, env={}, keychain=StubKeychain())

    assert credentials.secret("ollama") is None
    status = credentials.status("ollama")
    assert status.available is True
    assert status.source == "keyless"


def test_unavailable_keychain_is_reported_next_to_the_missing_env_var(tmp_path: Path) -> None:
    config = config_with(
        tmp_path,
        {
            "providers": {
                "local": {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "env_key": "LOCAL_API_KEY",
                }
            },
            "models": {"local/coder": {"context_window": 8000, "max_tokens": 1000}},
        },
    )

    status = Credentials(config, env={}, keychain=StubKeychain(available=False)).status("local")

    assert status.available is False
    assert "系统钥匙串不可用（Stub Keyring）" in status.detail


def test_a_broken_keychain_does_not_stop_the_start(tmp_path: Path) -> None:
    """钥匙串读不出来时仍然给出一份状态：界面能显示原因，进程照常启动。"""
    config = config_with(
        tmp_path,
        {
            "providers": {
                "local": {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "env_key": "LOCAL_API_KEY",
                }
            },
            "models": {"local/coder": {"context_window": 8000, "max_tokens": 1000}},
        },
    )

    status = Credentials(config, env={}, keychain=StubKeychain(broken=True)).status("local")

    assert status.available is False
    assert "系统钥匙串不可读" in status.detail


def test_unknown_provider_has_a_status_too(tmp_path: Path) -> None:
    config = config_with(tmp_path, LOCAL_PROVIDER)
    credentials = Credentials(config, env={}, keychain=StubKeychain())

    status = credentials.status("nowhere")

    assert status.available is False
    assert "模型目录里没有 nowhere" in status.detail


def test_resolver_reads_the_keychain_live(tmp_path: Path) -> None:
    """解析器每次请求都重新取值：另一个终端里 login 之后，本进程下一次就能用上。"""
    config = config_with(tmp_path, LOCAL_PROVIDER)
    keychain = StubKeychain()
    credentials = Credentials(config, env={}, keychain=keychain)
    resolver = credentials.resolver()
    entry = config.provider("local")
    assert entry is not None

    assert resolver.resolve(entry) == "static-key"

    keychain.set("local", "fresh-key")

    assert resolver.resolve(entry) == "fresh-key"


def test_system_keychain_round_trip(isolated_keychain: SystemKeychain) -> None:
    """真钥匙串：写入、读回、删除。独占服务名保证不碰开发机上的记录。"""
    if not isolated_keychain.available:
        pytest.skip("这台机器没有可用的系统钥匙串后端")

    isolated_keychain.set("probe", "probe-secret")
    assert isolated_keychain.get("probe") == "probe-secret"
    assert isolated_keychain.delete("probe") is True
    assert isolated_keychain.get("probe") is None
    # 再删一次：没有这条记录，返回 False 而不是抛错。
    assert isolated_keychain.delete("probe") is False


def test_service_and_account_shape(isolated_keychain: SystemKeychain) -> None:
    """服务名固定 ``braid``，账户名是 provider id——login 与 logout 才找得到同一条。"""
    assert SERVICE_NAME == "braid"
    assert isolated_keychain.name.endswith("Keyring")


def test_catalog_marks_unavailable_models(tmp_path: Path) -> None:
    config = config_with(
        tmp_path,
        {
            "providers": {
                "local": {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "env_key": "LOCAL_API_KEY",
                }
            },
            "models": {"local/coder": {"context_window": 8000, "max_tokens": 1000}},
        },
    )
    credentials = Credentials(config, env={}, keychain=StubKeychain())

    lines = catalog_lines(config.models(), current=None, config=config, credentials=credentials)

    assert any(line.endswith("不可用") for line in lines if "local/coder" in line)
    assert any("local ← 未配置" in line for line in lines)


def test_catalog_omits_price_when_it_is_not_declared(tmp_path: Path) -> None:
    config = config_with(
        tmp_path,
        {
            "providers": {"local": {"base_url": "http://127.0.0.1:8000/v1"}},
            "models": {"local/coder": {"context_window": 8000, "max_tokens": 1000}},
        },
    )

    lines = catalog_lines(config.models(), current=None, config=config)

    row = next(line for line in lines if "local/coder" in line)
    # 0/0 会被读成"免费"，所以干脆不显示价格。
    assert "价格" not in row
