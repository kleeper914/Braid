"""初始化任务分级：Required、Eager、Lazy、Manual。

这张表是文档与 ``/monitor`` 共用的清单。当前版本没有实现的能力照样列出，
``implemented`` 标成 ``False``；用户能看到某个能力属于哪一级、为何还没接上。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

__all__ = ["INIT_SPECS", "InitPolicy", "InitSpec", "StartupPhase"]

type StartupPhase = Literal["bootstrap", "first_render", "background", "on_demand"]
type InitPolicy = Literal["required", "eager", "lazy", "manual"]


@dataclass(slots=True, frozen=True)
class InitSpec:
    """一项启动能力：阶段、策略、说明与是否已经实现。"""

    name: str
    phase: StartupPhase
    policy: InitPolicy
    description: str
    implemented: bool = True


INIT_SPECS: tuple[InitSpec, ...] = (
    InitSpec("cli.args", "bootstrap", "required", "解析命令行参数并校验互斥组合"),
    InitSpec("config", "bootstrap", "required", "读取全局、项目与显式配置文件"),
    InitSpec("security", "bootstrap", "required", "权限引擎、沙箱与 MCP 信任检查先于外部操作"),
    InitSpec("session", "first_render", "required", "建立会话、装配工具与首次渲染"),
    InitSpec("mcp.catalog", "first_render", "required", "从缓存读取 MCP 工具目录并注册元信息"),
    InitSpec(
        "skills.metadata",
        "first_render",
        "required",
        "技能元信息随会话装配扫描；缓存命中时只比对文件指纹，正文按需读取",
    ),
    InitSpec("model.metadata", "first_render", "required", "合并模型目录缓存，离线可用"),
    InitSpec(
        "config.cache",
        "bootstrap",
        "required",
        "配置解析缓存尚未实现：当前每次启动直接读取并合并配置文件",
        False,
    ),
    InitSpec("mcp.servers", "background", "eager", "后台连接 MCP 服务器并刷新工具目录"),
    InitSpec(
        "model.preflight",
        "background",
        "lazy",
        "真实端点连通性预检尚未实现：当前只合并离线模型目录并解析凭证",
        False,
    ),
    InitSpec("subagents.metadata", "background", "eager", "扫描子代理定义并写入元信息缓存"),
    InitSpec(
        "plugin.manifest_cache",
        "background",
        "eager",
        "插件清单缓存尚未实现：当前扩展只有配置加载，没有插件清单与安装目录",
        False,
    ),
    InitSpec(
        "cli.runtime_cache",
        "bootstrap",
        "required",
        "CLI 模块加载缓存尚未实现：当前依赖 Python 自身的字节码缓存",
        False,
    ),
    InitSpec("project.info", "background", "eager", "读取项目根目录、Git 分支与提交"),
    InitSpec("mcp.tools", "on_demand", "lazy", "调用 mcp_load_tool 时载入完整工具 Schema"),
    InitSpec("project.git_diff", "on_demand", "lazy", "首次查看 diff 时计算工作树差异"),
    InitSpec("code_index", "on_demand", "lazy", "代码索引与 RAG 检索尚未实现", False),
    InitSpec("browser", "on_demand", "lazy", "浏览器工具尚未实现", False),
    InitSpec("plugin.runtime", "on_demand", "lazy", "插件清单缓存与按需运行尚未实现", False),
    InitSpec("debug.tools", "on_demand", "manual", "调试与诊断工具仅在显式命令下装载"),
)
