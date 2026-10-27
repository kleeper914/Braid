"""S04 契约测试（一）：凭证解析链。

断言的是**优先级**与**失败语义**，不是实现细节：

- 环境变量按 provider 声明的顺序取第一个非空值；
- 配置文件每次解析都重读，文件坏了等价于"未配置"而不是崩溃；
- 链式解析第一个非空结果生效——这就是 PLAN S04 的"环境变量 > 配置文件"。

所有用例都注入假环境与临时文件，不读写真实的 ``os.environ`` 与用户目录：
凭证解析是纯函数，测试不该依赖跑测试时机器上碰巧设了什么变量。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from pi_ai.auth import (
    AuthResolver,
    ChainedAuthResolver,
    ConfigFileAuthResolver,
    EnvAuthResolver,
)


@dataclass(frozen=True)
class StubProvider:
    """只满足 ``HasEnvKeys`` 的最小对象。凭证解析不需要传输实现。"""

    id: str
    env_keys: tuple[str, ...] = ()


# --------------------------------------------------------------------- 环境变量


async def test_env_resolver_takes_the_first_declared_key() -> None:
    """声明顺序就是优先顺序：第一个非空的生效，后面的不看。"""
    provider = StubProvider("deepseek", ("DEEPSEEK_API_KEY", "DEEPSEEK_FALLBACK_KEY"))
    resolver = EnvAuthResolver({"DEEPSEEK_API_KEY": "primary", "DEEPSEEK_FALLBACK_KEY": "fallback"})

    assert resolver.resolve(provider) == "primary"


async def test_env_resolver_skips_unset_and_empty_values() -> None:
    """空串等价于未设置——导出变量时写成空值是常见的配置事故。"""
    provider = StubProvider("deepseek", ("DEEPSEEK_API_KEY", "DEEPSEEK_FALLBACK_KEY"))
    resolver = EnvAuthResolver({"DEEPSEEK_API_KEY": "", "DEEPSEEK_FALLBACK_KEY": "fallback"})

    assert resolver.resolve(provider) == "fallback"


async def test_env_resolver_returns_none_for_unknown_provider_keys() -> None:
    """provider 没声明变量（keyless）永远解析不到。"""
    resolver = EnvAuthResolver({"ANY_KEY": "value"})

    assert resolver.resolve(StubProvider("local", ())) is None
    assert resolver.resolve(StubProvider("deepseek", ("MISSING_KEY",))) is None


# ------------------------------------------------------------------- 配置文件


def write_config(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


async def test_config_file_resolver_reads_provider_entry(config_dir: Path) -> None:
    path = write_config(config_dir / "auth.json", {"deepseek": "file-key"})
    resolver = ConfigFileAuthResolver(path)

    assert resolver.resolve(StubProvider("deepseek")) == "file-key"
    assert resolver.resolve(StubProvider("openai")) is None


async def test_config_file_resolver_treats_missing_file_as_unconfigured(
    config_dir: Path,
) -> None:
    """文件不存在是常态（第一次运行），不是错误。"""
    resolver = ConfigFileAuthResolver(config_dir / "nope.json")

    assert resolver.resolve(StubProvider("deepseek")) is None


async def test_config_file_resolver_treats_malformed_json_as_unconfigured(
    config_dir: Path,
) -> None:
    """手写配置文件写坏了：降级成未配置，让上层的错误消息指路。"""
    path = config_dir / "auth.json"
    path.write_text("{not json", encoding="utf-8")
    resolver = ConfigFileAuthResolver(path)

    assert resolver.resolve(StubProvider("deepseek")) is None


async def test_config_file_resolver_ignores_non_string_values(config_dir: Path) -> None:
    """``{"deepseek": 123}`` 不是凭证；宁可当作没配，也不要拿字符串化的数字去请求。"""
    path = write_config(config_dir / "auth.json", {"deepseek": 123})
    resolver = ConfigFileAuthResolver(path)

    assert resolver.resolve(StubProvider("deepseek")) is None


async def test_config_file_resolver_rereads_the_file_on_every_call(config_dir: Path) -> None:
    """不缓存：长任务中途换了凭证，下一次请求应当用新的（对应上游"每次请求前重新解析"）。"""
    path = write_config(config_dir / "auth.json", {"deepseek": "old-key"})
    resolver = ConfigFileAuthResolver(path)
    provider = StubProvider("deepseek")

    assert resolver.resolve(provider) == "old-key"
    write_config(path, {"deepseek": "new-key"})
    assert resolver.resolve(provider) == "new-key"


# ------------------------------------------------------------------------ 链


async def test_chain_resolves_in_declaration_order(config_dir: Path) -> None:
    """环境变量先于配置文件：PLAN S04 契约的中间两级。"""
    path = write_config(config_dir / "auth.json", {"deepseek": "file-key"})
    resolver: AuthResolver = ChainedAuthResolver(
        [EnvAuthResolver({"DEEPSEEK_API_KEY": "env-key"}), ConfigFileAuthResolver(path)]
    )

    assert resolver.resolve(StubProvider("deepseek", ("DEEPSEEK_API_KEY",))) == "env-key"


async def test_chain_falls_through_to_the_config_file(config_dir: Path) -> None:
    path = write_config(config_dir / "auth.json", {"deepseek": "file-key"})
    resolver: AuthResolver = ChainedAuthResolver(
        [EnvAuthResolver({}), ConfigFileAuthResolver(path)]
    )

    assert resolver.resolve(StubProvider("deepseek", ("DEEPSEEK_API_KEY",))) == "file-key"


async def test_chain_returns_none_when_every_link_misses(config_dir: Path) -> None:
    resolver: AuthResolver = ChainedAuthResolver(
        [EnvAuthResolver({}), ConfigFileAuthResolver(config_dir / "auth.json")]
    )

    assert resolver.resolve(StubProvider("deepseek", ("DEEPSEEK_API_KEY",))) is None
