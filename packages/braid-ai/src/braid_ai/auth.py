"""凭证解析：把"Provider 是谁"翻译成"这次请求用什么 Key"。

主干只有一条：**按 provider 解析出 API Key，解析不到就报告"未配置"**。

凭证在这套架构里是独立的一层，而不是 Provider 的私有字段：

- **模型目录**（:class:`~braid_ai.types.Model`）回答"有哪些模型、能力价格如何"；
- **Provider**（:mod:`braid_ai.models`）回答"请求怎么发、流怎么归一化"；
- **凭证**回答"这次请求以谁的身份发出"。

三层分开，同一个 Provider 才能在"环境变量 / 配置文件 / 显式传参"之间切换而
不动传输代码；测试也能用假环境变量驱动真分发逻辑。

解析的优先级链::

    显式参数（``StreamOptions.api_key``）
      > 环境变量（:class:`EnvAuthResolver`）
      > 配置文件（:class:`ConfigFileAuthResolver`）
      > 无（→ :class:`braid_ai.models.ModelsError`）

环境变量名**不硬编码在解析器里**：每个 Provider 在自己的 ``env_keys`` 里声明
认识哪些变量。解析器只负责"按声明顺序取第一个非空值"。这样新增 Provider
不需要改解析器，测试注入假环境也不需要 monkeypatch 全局状态。
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable

from braid_ai.types import JsonValue


@runtime_checkable
class HasEnvKeys(Protocol):
    """带凭证声明的东西：一个 id，外加它认识的环境变量名。

    :class:`braid_ai.models.Provider` 继承这个协议。单独提出来是因为 auth 只需要
    这两个字段——凭证解析不应该依赖传输实现（拿得到 ``stream`` 方法也用不上）。
    """

    @property
    def id(self) -> str: ...

    @property
    def env_keys(self) -> Sequence[str]: ...


@runtime_checkable
class AuthResolver(Protocol):
    """凭证解析器：按 provider 返回一个 API Key，或 ``None``（未配置）。

    ``None`` 不是错误：调用方（:class:`braid_ai.models.Models`）决定"未配置"算不算
    失败——声明了 ``env_keys`` 的 provider 解析不到凭证是配置错误，keyless 的
    provider（``env_keys`` 为空）本来就无需凭证。
    """

    def resolve(self, provider: HasEnvKeys) -> str | None: ...


class EnvAuthResolver:
    """环境变量解析：按 ``provider.env_keys`` 声明顺序取第一个非空值。

    解析规则：**声明顺序就是优先顺序**。
    anthropic 声明 ``[ANTHROPIC_AUTH_TOKEN, ANTHROPIC_OAUTH_TOKEN, ANTHROPIC_API_KEY]``
    时会先取 AUTH_TOKEN——清单本身表达了"哪个变量优先"。

    ``env`` 参数默认接 ``os.environ``；测试注入一个普通 ``dict`` 即可离线驱动，
    不需要 monkeypatch 进程全局状态。
    """

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        self._env: Mapping[str, str] = os.environ if env is None else env

    def resolve(self, provider: HasEnvKeys) -> str | None:
        for name in provider.env_keys:
            value = self._env.get(name)
            if value:
                return value
        return None


class ConfigFileAuthResolver:
    """配置文件解析：一个 JSON 文件，形如 ``{"deepseek": "sk-..."}``。

    键是 provider id，值是 API Key。文件**每次解析都重读**——这是刻意的：
    长任务里的短期 Token 会在中途轮换，缓存一份就等于把"启动时刻的凭证"
    钉到进程结束。

    文件不存在、不是合法 JSON、值不是字符串——一律视为"该 provider 未配置"，
    而不是抛异常。配置文件属于用户手写的环境，格式写错时"降级到无凭证、
    报未配置错误"比"解析栈崩溃"更可行动：错误消息会把三种设置方式都列出来。
    """

    def __init__(self, path: Path) -> None:
        self._path = path

    def resolve(self, provider: HasEnvKeys) -> str | None:
        try:
            text = self._path.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            data: JsonValue = json.loads(text)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        value = data.get(provider.id)
        return value if isinstance(value, str) and value else None


class ChainedAuthResolver:
    """按顺序尝试多个解析器，第一个非空结果生效。

    默认链的优先级：环境变量在前、配置文件在后::

        ChainedAuthResolver([EnvAuthResolver(), ConfigFileAuthResolver(path)])
    """

    def __init__(self, resolvers: Sequence[AuthResolver]) -> None:
        self._resolvers: tuple[AuthResolver, ...] = tuple(resolvers)

    def resolve(self, provider: HasEnvKeys) -> str | None:
        for resolver in self._resolvers:
            key = resolver.resolve(provider)
            if key:
                return key
        return None


__all__ = [
    "AuthResolver",
    "ChainedAuthResolver",
    "ConfigFileAuthResolver",
    "EnvAuthResolver",
    "HasEnvKeys",
]
