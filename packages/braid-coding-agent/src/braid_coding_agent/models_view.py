"""模型目录的唯一呈现：``braid models`` 与 ``/models`` 输出同一组行。

两处各写一份渲染的后果很具体：``braid models`` 里能看到价格，``/models`` 里看不到；
或者一边改了字段名，另一边还在打旧字段。这里只保留一个函数，两处都调它。

一行回答五个问题：

- 这是哪个模型（``provider/id``，与 ``--model``、会话记录、``/models`` 一致）；
- 装得下多少（上下文窗口）与写多长（输出上限）；
- 能不能看图（输入模态）、会不会思考（档位）；
- 花多少钱（美元 / 百万 token，只显示模型目录声明过的价格）；
- 现在能不能用（不可用的模型标一个 ``不可用``，原因统一写在末尾的「凭证」一行）。

价格只在输入或输出有一个非零时出现：没有声明价格的模型打 ``0/0`` 会被读成"免费"。
"""

from __future__ import annotations

from collections.abc import Sequence

from braid_ai.types import Model
from braid_coding_agent.config import AgentConfig
from braid_coding_agent.credentials import Credentials


def format_model(
    model: Model,
    *,
    current: Model | None,
    config: AgentConfig | None = None,
    credentials: Credentials | None = None,
    mark: str = "*",
) -> str:
    """一个模型一行。``mark`` 是当前选中项的标记（视觉模式用 ``●``，纯文本用 ``*``）。"""
    parts = [f"{mark if _same_model(model, current) else ' '} {model.provider}/{model.id}"]
    if model.name and model.name != model.id:
        parts.append(model.name)
    parts.append(f"上下文 {model.context_window}")
    parts.append(f"输出 {model.max_tokens}")
    parts.append(f"输入 {'+'.join(model.input)}")
    if model.thinking_levels:
        parts.append(f"思考 {'/'.join(model.thinking_levels)}")
    elif model.reasoning:
        parts.append("推理")
    if model.cost.input or model.cost.output:
        parts.append(f"价格 {model.cost.input:g}/{model.cost.output:g}")
    if config is not None and config.is_discovered(model.provider, model.id):
        parts.append("端点刷新")
    if credentials is not None and config is not None:
        entry = config.provider(model.provider)
        if entry is not None and not credentials.status(entry.id).available:
            # 原因统一写在末尾的「凭证」一行：每个模型都重复一遍会把目录刷成一片红。
            parts.append("不可用")
    return " · ".join(parts)


def catalog_lines(
    models: Sequence[Model],
    *,
    current: Model | None,
    config: AgentConfig | None = None,
    credentials: Credentials | None = None,
    mark: str = "*",
) -> list[str]:
    """完整的目录视图：标题、每个模型一行、末尾的来源说明。

    :param models: 要显示的模型。``/models`` 传运行时的注册表（可能含 ``faux``），
        ``braid models`` 传配置对象里的目录。
    :param config: 给了它才显示默认模型、配置文件与环境变量的来源。
    :param credentials: 给了它才显示"哪些模型现在不可用"。
    """
    providers = list(dict.fromkeys(model.provider for model in models))
    lines = [f"模型目录（{len(providers)} 个 provider，{len(models)} 个模型）："]
    lines.extend(
        format_model(model, current=current, config=config, credentials=credentials, mark=mark)
        for model in models
    )
    if config is None:
        return lines
    if config.default_model is not None:
        lines.append(f"默认模型：{config.default_model}（来自 {config.default_model_source}）")
    else:
        lines.append("默认模型：未声明（启动时按命令行与会话记录决定）")
    if config.sources:
        lines.append(f"配置文件：{' → '.join(config.sources)}")
    else:
        lines.append("配置文件：没有读到（只用了内置默认值）")
    if config.env_overrides:
        lines.append(f"环境变量覆盖：{', '.join(config.env_overrides)}")
    if credentials is not None:
        lines.append(f"凭证：{_credential_summary(credentials)}")
    return lines


def _credential_summary(credentials: Credentials) -> str:
    """``deepseek ← 环境变量 X；openai ← 未配置：…`` 一行说完。"""
    parts = [f"{status.provider_id} ← {status.detail}" for status in credentials.statuses()]
    return "；".join(parts) if parts else "（模型目录里没有 provider）"


def _same_model(left: Model, right: Model | None) -> bool:
    return right is not None and left.provider == right.provider and left.id == right.id


__all__ = ["catalog_lines", "format_model"]
