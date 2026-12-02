"""``braid auth``：把 API Key 存进系统钥匙串，或查看它们从哪来。

```bash
braid auth status            # 每个 provider 的凭证来源
braid auth login deepseek    # 从终端读一次 Key（不回显），写进系统钥匙串
braid auth logout deepseek   # 删除
```

Key 只进钥匙串，不进配置文件、不进会话文件、不进日志。``login`` 之后
``settings.json`` 里连 ``env_key`` 都不必改——provider 条目已经声明了该读哪个环境
变量，环境变量为空时解析链自然落到钥匙串。

``--key-stdin`` 是给脚本与测试用的：从标准输入读一行，省掉终端交互。它不适合
日常使用（Key 会留在 shell 历史或管道里），帮助里写明了。
"""

from __future__ import annotations

import getpass
import sys
from collections.abc import Sequence
from pathlib import Path

from braid_coding_agent.commands import CommandError, load_base_config, take_value
from braid_coding_agent.config import AgentConfig
from braid_coding_agent.credentials import SERVICE_NAME, Credentials, KeychainError, SystemKeychain

USAGE = """braid auth <子命令> [provider] [选项]
  管理 provider 的 API Key（存放位置：系统钥匙串，服务名 braid）

子命令:
  status                 列出每个 provider 的凭证来源
  login <provider>       从终端读取 API Key 并写入系统钥匙串
  logout <provider>      删除系统钥匙串里的 API Key

选项:
  --key-stdin            从标准输入读一行作为 Key（脚本与测试用）
  --config PATH          额外配置文件（可重复）
  --cwd PATH             工作目录（决定读哪个项目配置）
  -h, --help             显示本帮助"""

#: 占位符里常见的片段。这些值一定是复制模板后忘了替换。
_PLACEHOLDER_MARKERS = ("replace-with", "your-", "<", "xxxx")


def _parse(argv: Sequence[str]) -> tuple[str, str | None, bool, list[Path], str]:
    """返回 ``(子命令, provider, key_stdin, 额外配置, cwd)``。"""
    if not argv:
        raise CommandError("缺少子命令。用法: braid auth <status|login|logout> [provider]")
    if argv[0] in ("-h", "--help"):
        return "help", None, False, [], ""
    command = argv[0]
    provider: str | None = None
    key_stdin = False
    configs: list[Path] = []
    cwd = ""
    values = list(argv)
    index = 1
    while index < len(values):
        argument = values[index]
        if argument in ("-h", "--help"):
            return "help", None, False, [], ""
        elif argument == "--key-stdin":
            key_stdin = True
        elif argument == "--config":
            value, index = take_value(values, index, flag="--config")
            configs.append(Path(value))
        elif argument == "--cwd":
            value, index = take_value(values, index, flag="--cwd")
            cwd = value
        elif argument.startswith("-"):
            raise CommandError(f"未知参数: {argument}（braid auth --help 查看用法）")
        elif provider is None:
            provider = argument
        else:
            raise CommandError(f"多余的参数: {argument}")
        index += 1
    return command, provider, key_stdin, configs, cwd


def run(argv: Sequence[str], *, agent_dir: Path, cwd: str) -> int:
    command, provider, key_stdin, configs, requested_cwd = _parse(argv)
    if command == "help":
        print(USAGE)
        return 0
    if command not in ("status", "login", "logout"):
        raise CommandError(f"未知子命令: {command}（可用: status、login、logout）")
    config = load_base_config(
        agent_dir=agent_dir, cwd=requested_cwd or cwd, extra_files=tuple(configs)
    )
    if command == "status":
        return _status(config)
    if provider is None:
        raise CommandError(f"braid auth {command} 需要一个 provider 名（例如 deepseek）")
    _require_provider(config, provider)
    return _login(provider, key_stdin=key_stdin) if command == "login" else _logout(provider)


def _status(config: AgentConfig) -> int:
    keychain = SystemKeychain()
    state = "可用" if keychain.available else "不可用"
    print(f"系统钥匙串：{keychain.name}（{state}；服务名 {SERVICE_NAME}）")
    credentials = Credentials(config, keychain=keychain)
    for status in credentials.statuses():
        if status.available:
            print(f"  {status.provider_id:<16} {status.detail}")
        else:
            print(f"  {status.provider_id:<16} 不可用 —— {status.detail}")
    return 0


def _login(provider: str, *, key_stdin: bool) -> int:
    keychain = SystemKeychain()
    if not keychain.available:
        raise CommandError(f"系统钥匙串不可用（{keychain.name}），无法写入 {provider} 的密钥")
    secret = _read_secret(provider, key_stdin=key_stdin)
    try:
        keychain.set(provider, secret)
    except KeychainError as exc:
        raise CommandError(f"写入系统钥匙串失败：{exc}") from exc
    print(f"已写入 {keychain.name}：服务 {SERVICE_NAME}，账户 {provider}")
    print("环境变量为空时，下一次请求就会用它；环境变量里的值仍然优先")
    return 0


def _logout(provider: str) -> int:
    keychain = SystemKeychain()
    if not keychain.available:
        raise CommandError(f"系统钥匙串不可用（{keychain.name}），没有可删除的记录")
    try:
        removed = keychain.delete(provider)
    except KeychainError as exc:
        raise CommandError(f"删除系统钥匙串记录失败：{exc}") from exc
    if removed:
        print(f"已删除 {keychain.name} 里的 {SERVICE_NAME} / {provider}")
    else:
        print(f"{keychain.name} 里没有 {SERVICE_NAME} / {provider} 这条记录")
    return 0


def _read_secret(provider: str, *, key_stdin: bool) -> str:
    if key_stdin:
        secret = sys.stdin.readline()
    else:
        secret = getpass.getpass(f"{provider} 的 API Key（输入不回显）: ")
    secret = secret.strip()
    if not secret:
        raise CommandError("Key 为空，什么都没有写入")
    lowered = secret.lower()
    if any(marker in lowered for marker in _PLACEHOLDER_MARKERS):
        raise CommandError("这看起来是模板里的占位符，不是真的 Key")
    return secret


def _require_provider(config: AgentConfig, provider: str) -> None:
    if config.provider(provider) is None:
        known = ", ".join(config.provider_ids()) or "（目录为空）"
        raise CommandError(f"未知 provider: {provider}（可用: {known}）")


__all__ = ["run"]
