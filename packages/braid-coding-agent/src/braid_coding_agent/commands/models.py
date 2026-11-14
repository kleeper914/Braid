"""``braid models``：把配置里的模型目录打出来。

输出与 REPL 的 ``/models`` 来自同一个 :func:`~braid_coding_agent.models_view.catalog_lines`，
所以两处永远不会给出不同的模型集合。区别只有一处：``/models`` 列的是运行时注册表，
``--script`` 现场注册的 ``faux`` 也在里面；``braid models`` 列的是配置对象里的目录。
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from braid_ai.types import Model
from braid_coding_agent.commands import CommandError, load_base_config, take_value
from braid_coding_agent.config import AgentConfig
from braid_coding_agent.credentials import Credentials
from braid_coding_agent.discovery import refresh_catalog
from braid_coding_agent.models_view import catalog_lines

USAGE = """braid models [选项]
  列出 provider、模型、上下文窗口、输入能力、价格与当前默认项

选项:
  --refresh        重新读配置并访问 discover 端点，刷新模型清单缓存
  --config PATH    额外配置文件（可重复，按给出顺序后者覆盖前者）
  --cwd PATH       工作目录（决定读哪个项目配置）
  -h, --help       显示本帮助"""


@dataclass(slots=True)
class _Options:
    refresh: bool = False
    cwd: str = ""
    configs: list[Path] = field(default_factory=list[Path])
    help: bool = False


def _parse(argv: Sequence[str]) -> _Options:
    options = _Options()
    values = list(argv)
    index = 0
    while index < len(values):
        argument = values[index]
        if argument in ("-h", "--help"):
            options.help = True
        elif argument == "--refresh":
            options.refresh = True
        elif argument == "--config":
            value, index = take_value(values, index, flag="--config")
            options.configs.append(Path(value))
        elif argument == "--cwd":
            value, index = take_value(values, index, flag="--cwd")
            options.cwd = value
        else:
            raise CommandError(f"未知参数: {argument}（braid models --help 查看用法）")
        index += 1
    return options


def _default_model(config: AgentConfig) -> Model | None:
    """默认模型对应的对象，用来标 ``*``。没声明默认模型时返回 ``None``。"""
    if config.default_model is None:
        return None
    provider_id, _, model_id = config.default_model.partition("/")
    return config.find(provider_id, model_id)


async def run(argv: Sequence[str], *, agent_dir: Path, cwd: str) -> int:
    options = _parse(argv)
    if options.help:
        print(USAGE)
        return 0
    config = load_base_config(
        agent_dir=agent_dir,
        cwd=options.cwd or cwd,
        extra_files=tuple(options.configs),
    )
    credentials = Credentials(config)
    if options.refresh:
        config, report = await refresh_catalog(config, agent_dir=agent_dir, credentials=credentials)
        for line in report.lines():
            print(line, file=sys.stderr)
    for line in catalog_lines(
        config.models(),
        current=_default_model(config),
        config=config,
        credentials=credentials,
    ):
        print(line)
    return 0


__all__ = ["run"]
