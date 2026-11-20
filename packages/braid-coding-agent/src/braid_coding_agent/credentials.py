"""凭证解析：环境变量 → 系统钥匙串 → 配置里的静态值。

``Models`` 在每次请求前调用 :meth:`Credentials.resolver` 给出的解析器，所以这里
不缓存密钥：用户在另一个终端跑完 ``braid auth login``，当前会话的下一次请求就能
用上新 Key。

优先级与理由：

```text
StreamOptions(api_key=...)   显式参数，编程调用方的一次性覆盖（Models 层处理）
  > 环境变量                 部署形态的事实标准；CI 与容器只认这个
  > 系统钥匙串               braid auth login 写入；三个桌面平台各有后端
  > 配置里的 api_key         config.toml 只给本机端点；settings.json 可给远端端点
```

**为什么不提供 ``--api-key`` 命令行参数**：它会出现在 ``ps`` 的输出与 shell 历史里。
需要一次性覆盖的编程调用方有 ``StreamOptions(api_key=...)``，交互式用户有
``braid auth login``，命令行参数这一层没有存在的理由。

**钥匙串读不出来时不终止进程**：主机没解锁、容器里没有 Secret Service，都会让
``keyring`` 抛错。凭证缺失的表现是"这个 provider 不可用"，``/models`` 与
``braid auth status`` 会把原因写在旁边；只有 ``braid auth login`` 才把它当失败，
因为那是用户明确要求写钥匙串的动作。

## 服务名与账户名

服务名固定 ``braid``，账户名是 provider id（``deepseek``、``openai``…）。
``keyring`` 在三个平台上都按 ``(service, username)`` 定位一条记录，所以
``braid auth logout deepseek`` 删掉的正是 ``braid auth login deepseek`` 写进去的那条。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

import keyring
from keyring.backends.fail import Keyring as FailKeyring
from keyring.errors import KeyringError, PasswordDeleteError

from braid_ai.auth import AuthResolver, HasEnvKeys
from braid_coding_agent.config import SETTINGS_FILE_NAME, AgentConfig, ProviderEntry

#: 钥匙串里的服务名。所有 provider 共用，账户名区分它们。
SERVICE_NAME = "braid"

#: 凭证的来源标签。``None`` 表示解析不到。
type CredentialSource = Literal["env", "keychain", "config", "keyless"]


class KeychainError(RuntimeError):
    """系统钥匙串不可用或读写失败。消息里带后端给的原文。"""


@runtime_checkable
class Keychain(Protocol):
    """系统钥匙串的最小接口。测试注入内存实现，产品用 :class:`SystemKeychain`。"""

    @property
    def name(self) -> str: ...

    @property
    def available(self) -> bool: ...

    def get(self, provider_id: str) -> str | None: ...

    def set(self, provider_id: str, secret: str) -> None: ...

    def delete(self, provider_id: str) -> bool: ...


class SystemKeychain:
    """``keyring`` 包装：macOS Keychain、Windows 凭据管理器、Linux Secret Service。

    ``keyring`` 在没有可用后端时会选中 ``fail`` 后端，任何读写都抛
    ``NoKeyringError``。把它提前判出来，``/models`` 才能说"这台机器没有钥匙串"，
    而不是每次解析都撞一次异常。
    """

    def __init__(self, service: str = SERVICE_NAME) -> None:
        self._service = service

    @property
    def name(self) -> str:
        backend = type(keyring.get_keyring())
        label = backend.__module__.rsplit(".", 1)[-1]
        return f"{label} Keyring"

    @property
    def available(self) -> bool:
        return not isinstance(keyring.get_keyring(), FailKeyring)

    def get(self, provider_id: str) -> str | None:
        if not self.available:
            return None
        try:
            return keyring.get_password(self._service, provider_id)
        except KeyringError as exc:
            raise KeychainError(f"{self.name}: {exc}") from exc

    def set(self, provider_id: str, secret: str) -> None:
        if not self.available:
            raise KeychainError(f"系统钥匙串不可用（{self.name}）")
        try:
            keyring.set_password(self._service, provider_id, secret)
        except KeyringError as exc:
            raise KeychainError(f"{self.name}: {exc}") from exc

    def delete(self, provider_id: str) -> bool:
        if not self.available:
            raise KeychainError(f"系统钥匙串不可用（{self.name}）")
        try:
            keyring.delete_password(self._service, provider_id)
        except PasswordDeleteError:
            return False
        except KeyringError as exc:
            raise KeychainError(f"{self.name}: {exc}") from exc
        return True


@dataclass(slots=True, frozen=True)
class ProviderCredential:
    """一家 Provider 的凭证状况。

    ``available`` 为真时 ``detail`` 是来源说明（``环境变量 DEEPSEEK_API_KEY``）；
    为假时是一句可执行的原因（缺哪个变量、钥匙串里有没有、该跑哪条命令）。
    """

    provider_id: str
    source: CredentialSource | None
    detail: str

    @property
    def available(self) -> bool:
        return self.source is not None


class Credentials:
    """按优先级为每个 provider 解析密钥，并为界面保留一份来源说明。

    :param config: 启动时构造的配置对象，提供 provider 表与它们的 ``env_key``。
    :param env: 环境变量表，缺省读 ``os.environ``。
    :param keychain: 钥匙串实现，缺省用 :class:`SystemKeychain`。
    """

    def __init__(
        self,
        config: AgentConfig,
        *,
        env: Mapping[str, str] | None = None,
        keychain: Keychain | None = None,
    ) -> None:
        self._config = config
        self._env: Mapping[str, str] = os.environ if env is None else env
        self._keychain: Keychain = keychain if keychain is not None else SystemKeychain()
        # 启动时探一次，`/models` 与 `braid auth status` 直接读；密钥本身每次请求重取。
        self._statuses: dict[str, ProviderCredential] = {
            entry.id: self._probe(entry) for entry in config.providers
        }

    # ------------------------------------------------------------------ 查询

    def status(self, provider_id: str) -> ProviderCredential:
        """该 provider 的凭证状况。配置里没有这家时返回"未配置"。"""
        known = self._statuses.get(provider_id)
        if known is not None:
            return known
        return ProviderCredential(
            provider_id=provider_id, source=None, detail=f"未配置：模型目录里没有 {provider_id}"
        )

    def statuses(self) -> tuple[ProviderCredential, ...]:
        """全部 provider 的凭证状况，顺序与模型目录一致。"""
        return tuple(self._statuses.values())

    # ------------------------------------------------------------------ 解析

    def secret(self, provider_id: str) -> str | None:
        """按优先级取一次密钥。给 ``GET /models`` 这类非流式调用用。"""
        entry = self._config.provider(provider_id)
        if entry is None:
            return None
        if entry.env_key:
            value = self._env.get(entry.env_key)
            if value:
                return value
        secret = self._keychain.get(provider_id)
        if secret:
            return secret
        return entry.api_key

    def resolver(self) -> AuthResolver:
        """给 :class:`~braid_ai.models.Models` 用的解析器，每次请求都重新取值。"""
        return _ResolutionOrder(self)

    # ------------------------------------------------------------------ 内部

    def _probe(self, entry: ProviderEntry) -> ProviderCredential:
        """探一次来源，不读完整的密钥值——只判断"有没有"。"""
        if entry.env_key:
            value = self._env.get(entry.env_key)
            if value:
                return ProviderCredential(entry.id, "env", f"环境变量 {entry.env_key}")

        keychain_note = ""
        if self._keychain.available:
            try:
                if self._keychain.get(entry.id):
                    return ProviderCredential(
                        entry.id, "keychain", f"{self._keychain.name} {entry.id}"
                    )
            except KeychainError as exc:
                keychain_note = f"，系统钥匙串不可读（{exc}）"
        else:
            keychain_note = f"，系统钥匙串不可用（{self._keychain.name}）"

        if entry.api_key is not None:
            if entry.api_key_source == SETTINGS_FILE_NAME:
                detail = "settings.json 里的 api_key"
            else:
                detail = "配置文件里的 api_key"
            return ProviderCredential(entry.id, "config", detail)
        if not entry.env_key:
            return ProviderCredential(entry.id, "keyless", "免密端点（没有声明 env_key）")
        return ProviderCredential(
            entry.id,
            None,
            f"未配置：环境变量 {entry.env_key} 为空{keychain_note}；"
            f"运行 braid auth login {entry.id} 写入系统钥匙串",
        )


class _ResolutionOrder:
    """``Credentials`` 的解析器视图：每次 ``resolve`` 都重新走一遍优先级。"""

    def __init__(self, credentials: Credentials) -> None:
        self._credentials = credentials

    def resolve(self, provider: HasEnvKeys) -> str | None:
        return self._credentials.secret(provider.id)


__all__ = [
    "SERVICE_NAME",
    "CredentialSource",
    "Credentials",
    "Keychain",
    "KeychainError",
    "ProviderCredential",
    "SystemKeychain",
]
