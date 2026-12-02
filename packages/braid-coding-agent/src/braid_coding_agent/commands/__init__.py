"""``braid models``、``braid auth``、``braid mcp``、``braid doctor``、``braid upgrade``、
``braid setup``、``braid uninstall`` 与 ``braid config`` 这些子命令的公共部分。

子命令在 ``run_cli`` 解析参数之前分流：``braid models`` 是"看目录"，``braid auth``
是"管钥匙串"，``braid mcp`` 是"管 MCP 服务器与它的令牌"，``braid doctor`` 是
"查这台机器的安装状态"，``braid upgrade`` 是"换一个版本的 braid"，``braid config``
是"管配置文件本身"，``braid setup`` 是"准备全局目录"，``braid uninstall`` 是
"删掉工具与全局目录"。它们都不发提示、不建会话。
把它们做成子命令而不是 ``--models`` 这样的开关，是因为它们与"这次跑哪个提示"没有
关系——``braid models`` 后面跟的东西永远不是提示文本。

子命令共用同一套配置读取（:func:`load_base_config`）与错误类型
（:class:`CommandError`）；``run_cli`` 把后者翻成 :class:`~braid_coding_agent.cli.CliError`，
退出码与 stderr 的约定因此只有一份。
"""

from __future__ import annotations

from pathlib import Path

from braid_coding_agent.config import AgentConfig, ConfigError, load_config
from braid_coding_agent.discovery import merge_cached


class CommandError(Exception):
    """子命令的用法错误或配置错误。``run_cli`` 翻成 ``CliError``。"""


def load_base_config(
    *, agent_dir: Path, cwd: str, extra_files: tuple[Path, ...] = ()
) -> AgentConfig:
    """读配置并把端点刷新缓存并进去。

    缓存是派生数据，启动路径不联网；``braid models --refresh`` 才会走到网络那一步。
    """
    try:
        config = load_config(agent_dir=agent_dir, cwd=cwd, extra_files=extra_files)
    except ConfigError as exc:
        raise CommandError(str(exc)) from exc
    return merge_cached(config, agent_dir=agent_dir)


def take_value(argv: list[str], index: int, *, flag: str) -> tuple[str, int]:
    """取一个选项的值。返回值与新的下标（调用方负责再 +1）。"""
    if index + 1 >= len(argv):
        raise CommandError(f"{flag} 需要一个值")
    return argv[index + 1], index + 1


__all__ = ["CommandError", "load_base_config", "take_value"]
