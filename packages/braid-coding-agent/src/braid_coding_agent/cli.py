"""braid 命令行入口：交互会话、print、JSON、RPC 与 HTTP 服务。

```text
braid                            开启交互会话
braid "任务"                     开启交互会话，启动时先执行任务
braid -p ["任务"]                非交互式单发（不给任务时从 stdin 读取）
braid serve [options]            启动 HTTP 服务（默认 127.0.0.1:4096）
braid models [--refresh]         列出模型目录、价格与凭证来源
braid auth status|login|logout   管理系统钥匙串里的 API Key
braid mcp add|list|get|remove    添加、查看、删除 MCP 服务器
braid mcp login|logout           处理远程服务器的 OAuth 授权
braid doctor                     检查安装、配置、凭证、沙箱后端与终端能力
braid upgrade [--check]          检查（并询问后执行）版本升级
braid config path|init|migrate   查看、创建与迁移配置文件
braid setup                      创建首次使用的全局目录与默认配置
braid uninstall [--keep-data]    卸载工具并删除全局数据目录
braid [options] [--] [@files...] [message...]
```

全部选项、分组与示例由 :func:`build_parser` 生成，``braid --help`` 打印的就是那份文本。

## 参数解析

用标准库 ``argparse``。三处额外处理集中在 :func:`parse_args` 里：

- **解析失败不退出进程**：错误进 ``CliArgs.diagnostics``，由入口统一打印到 stderr、
  退出码 1；库调用方拿到的也是同一条消息，不需要捕获 ``SystemExit``；
- **位置参数与选项可以交错**：``parse_known_intermixed_args`` 让
  ``braid "任务" --model x`` 与 ``braid --model x "任务"`` 走同一条路径；
- **``--`` 与 ``@``**：``--`` 之后一律按位置参数处理，``@`` 前缀的条目归入
  ``file_args``，其余归入 ``messages``。

``-p "hello"`` 里 "hello" 本来就是位置参数，不需要"紧跟的词归给 -p"这条特例。
帮助文本由解析器自己生成，新增选项只改一处。

## 五种通道的关系

没有给出 ``-p``、``--repl``、``--mode`` 时默认进入交互 REPL：``braid`` 打开会话界面，
``braid "任务"`` 打开会话界面并先把任务作为第一轮提示发出去，之后继续接受输入。
默认交互由 ``CliArgs.mode_explicit`` 判定，用户显式给出的通道一律保持原语义。

``-p`` 与 ``--mode json`` 走 :mod:`braid_coding_agent.modes.print_mode`：一次进程一条
（或几条）提示，stdout 是协议通道。``--repl`` 走 :mod:`braid_coding_agent.modes.repl`：
进程常驻，stdout 是给人看的画面，因此两者互斥（同时给会直接报错）。
``--mode rpc`` 走 :mod:`braid_coding_agent.modes.rpc`：同样常驻，但 stdout 换回协议通道，
由 stdin 上的 JSON 命令驱动。``braid serve`` 走 :mod:`braid_coding_agent.server`：
HTTP + SSE，给编辑器、Web 前端与其他程序用。五种通道两两互斥。显式 ``--mode text``
仍是单发通道，"没有提供提示"的用法错误只发生在显式单发通道上。

``serve`` 复用主命令的全部装配参数（``--model``、``--tools``、``--permission-mode``、
``--mcp`` 等），只多出 ``--host`` / ``--port`` / ``--token`` / ``--cors-origin``
四个只属于它的选项。监听非本机地址时必须给令牌，否则拒绝启动。

## 进程契约

- stdout 是协议通道：text 模式只有最终文本，json 模式是头 + 事件 JSONL，
  rpc 模式只有命令响应与事件；serve 模式是一行启动信息（JSON），之后不再写；
- 一切诊断（解析错误、请求失败、工具异常）走 stderr，退出码 1；
- SIGINT：取消当前 run、输出已产生的事件后退出，退出码 130；再按一次强退；
- SIGTERM / SIGHUP：取消运行中的回合、写回会话、退出码 143 / 129；
- 管道 stdin：内容前置到第一条提示；``@file`` 读文本文件（图片后置）。

## 项目上下文文件

仓库里的 ``AGENTS.md`` / ``CLAUDE.md`` 在这里被读进来，作为系统提示词的
``project_context`` 节交给模型。加载顺序见 :mod:`braid_coding_agent.prompt.context_files`：

```text
~/.braid/AGENTS.md       → /repo/AGENTS.md   → /repo/packages/app/AGENTS.md
用户级偏好                 仓库级              包级（最具体，最后渲染）
```

``--no-context-files`` 跳过整个加载过程，给调试与"最小上下文"场景用；
``--append-system-prompt`` 把一段文本或一个文件的正文追加成 ``addendum`` 节，
排在 ``project_context`` 之前——用户临时补的话应当先于项目规则被读到。

## 输出预算

一次回答最多写多少 token 由模型目录的 ``max_tokens`` 决定（DeepSeek ``deepseek-chat``
是 8192，faux 是 16384），CLI 不另设默认值：目录里的数字就是端点承诺的能力，覆盖它
只会让长回答在用户不知情的地方被切断。需要压低成本时显式给 ``--max-tokens N``，
这个值进入 ``SimpleStreamOptions.max_tokens``，Provider 构造请求时优先于目录值。

压缩摘要不走这条路径：摘要请求不设 ``max_tokens``（见
:mod:`braid_coding_agent.compaction.summarize`），它要用满模型自己的输出上限。

## 配置层级

行为不再由命令行参数单独决定。启动时依次读全局、项目与 ``--config`` 三处文件，
再叠一层环境变量，命令行参数最后压上去：

```text
内置默认值 → ~/.braid/settings.json → <cwd>/.braid/settings.json
           → --config PATH（可重复）→ 环境变量 → 命令行
```

合并由 :func:`braid_coding_agent.config.load_config` 一次完成，产物
:class:`~braid_coding_agent.config.AgentConfig` 在启动时构造一次，之后五种模式都读
同一个对象（``AgentSession.config``）。运行中不重读文件：中途改过的配置会让两个
回合的压缩阈值与重试次数互相矛盾，而用户看到的只是"回答突然变了"。

配置写错一律停在装配之前：未知字段、非法的数字、默认模型不在目录里，都会以退出码 1
和一条带文件路径与键名的消息结束。命令行参数与环境的完整说明见
:mod:`braid_coding_agent.config` 的模块文档。

## 安装面：doctor、upgrade、config、setup 与 uninstall

这些子命令都只做"检查或修改安装状态"，不发提示、不建会话：

```text
braid doctor            Python 版本、配置文件、凭证、沙箱后端、MCP 服务器与终端能力
braid upgrade           查索引最新版本，询问后执行 uv tool install；--check 只查
braid config            配置路径、默认模板与旧目录迁移
braid setup             准备全局目录与默认配置
braid uninstall         卸载 uv tool 安装并删除全局数据目录
```

``doctor`` 不联网：它读配置文件、环境变量、钥匙串、``PATH``，再起一个最小
``/bin/true`` 探测沙箱后端。``upgrade`` 是唯一会访问包索引的命令，退出码 ``10``
表示"有新版但没装"，脚本据此区分"查不到"与"确实该升级"。配置文件版本戳
``config_version`` 高于程序支持的版本时直接报错；``braid config migrate`` 只负责
把旧全局目录 ``~/.braid/agent/`` 里的条目搬到 ``~/.braid/``。
``setup`` 只补齐缺失内容，重复执行不覆盖已有文件。``uninstall`` 先卸载 uv tool
安装，再删除全局目录；uv 卸载失败时全局目录保持不变。

## 凭证

```text
StreamOptions(api_key=...) → 环境变量 → 系统钥匙串 → 配置里的 api_key（只限本机端点）
```

产品层不提供 ``--api-key``：它会出现在 ``ps`` 与 shell 历史里。交互式用户跑
``braid auth login <provider>``，Key 进系统钥匙串（服务名 ``braid``，账户名是
provider id）；``braid auth status`` 看每个 provider 的来源，``braid auth logout``
删除。``/models`` 与 ``braid models`` 会标出"这个 provider 现在没有凭证，原因是什么"。

## 自动重试

产品装配默认启用 ``RetryPolicy(enabled=True, max_retries=3, base_delay_ms=2000,
max_agent_delay_ms=60000)``。库层的
``AgentSession`` 仍保持 ``retry_policy=None``：编程调用方要显式选择才会退避。

设置来自 ``settings.json`` 的 ``retry`` 对象（全局 → 项目，逐字段覆盖），命令行
``--no-retry`` 关闭它、``--max-retries N`` 覆盖次数，优先级是命令行 > 项目 > 全局 >
内置默认。``build_session`` 是 print、JSON、REPL、RPC 四种入口共用的装配闭包，
``/clear`` 与 ``new_session`` 换会话树时复用同一个策略对象。

## MCP 服务器

配置写在 ``~/.braid/mcp.json`` 与 ``<cwd>/.braid/mcp.json``，形状是其它 MCP
客户端共用的 ``mcpServers`` 对象（见 :mod:`braid_coding_agent.mcp.config`）。两种
传输：``command`` 起一个本地子进程，``url`` 连一个远程 Streamable HTTP 服务端。
默认连接全部条目；``--mcp NAME`` 只启用指定的几个，``--no-mcp`` 一个都不连。

连接发生在装配之前：``--tools`` 白名单要能校验 ``mcp__<server>__<tool>`` 这样的名字，
就必须先知道服务端声明了哪些工具。连不上的服务器只在 stderr 留一行原因并跳过——
一个暂时起不来的外部进程不该让整个 CLI 退不出去。会话释放（``session_shutdown``）
时关闭全部连接；REPL 的 ``/clear`` 之后下一次工具调用会重连。

远程服务器的 OAuth 令牌由 ``braid mcp login <服务器名>`` 取得，存在
``~/.braid/mcp_oauth.json``（0600）。令牌过期时传输层在 401 上刷新一次；
刷新失败就把「运行 braid mcp login」写进 ``/mcp`` 的最近错误与工具结果。``braid mcp
status`` 看每个服务器的传输、信任与令牌状态，``logout`` 删掉本地令牌。

## 网络工具

``webfetch`` 抓一个 URL 并转成文本，``websearch`` 用 ``web.search_provider`` 指定的
来源搜索。两者都受 ``permission.domains`` 约束，结果按 ``<untrusted-content>`` 包裹；
``webfetch`` 默认拒绝回环与私有网段（``web.allow_private_hosts`` 可以打开）。
``web.enabled = false`` 把两个工具一起关掉。

## 模型目录

目录由 :mod:`braid_coding_agent.config` 提供：内置 DeepSeek 与 OpenAI 两组已验证条目，
再叠加全局、项目与 ``--config`` 三处 ``settings.json`` 的同名字段。凭证按
"环境变量 → 系统钥匙串 → 配置里的静态值" 解析（见 :mod:`braid_coding_agent.credentials`），
``uv run --env-file .env`` 只是把环境变量那一层填上。

``--model`` 接受三种写法：``provider/id`` 直接定位；裸 id 搭配 ``--provider``；
裸 id 单独给出时在整份目录里查找，命中多家就报错而不是猜。错误消息列出全部可选模型。

``--effort`` 只保存本次进程的显式选择；没给时由会话按配置与模型默认档位解析。
``--thinking`` 是它的兼容别名。
``--model`` 没给时取 ``default_model``，再没有就是 ``faux/faux-1``。

``--refresh-models`` 访问开了 ``discover`` 的端点的 ``GET /models``，把清单写进
``<agent dir>/models-cache.json`` 并标成"端点刷新"。不带这个参数时缓存照常读——
启动路径不联网，缓存读坏了也只是回到手写目录。

离线模式用 ``--model faux/faux-1 --script <脚本>`` 走 FauxProvider，脚本格式见
``fixtures/scripts/hello.json``。``faux`` 只由 ``--script`` 注册，配置文件里不能声明同名
provider；默认模型是 faux 且没有 ``--script`` 时得到一条指引用法的错误——离线回归与
真实实测因此都不会误发请求。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import io
import json
import os
import shutil
import signal
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, TextIO, cast
from urllib.parse import urlsplit

from braid_coding_agent.modes.lifecycle import (
    BROKEN_PIPE_EXIT_CODE,
    exit_process,
    silence_broken_pipe,
)
from braid_coding_agent.observability.settings import LOG_FORMATS, LOG_LEVELS
from braid_coding_agent.permissions.model import PERMISSION_MODES
from braid_coding_agent.render.theme import THEME_NAMES, resolve_theme
from braid_coding_agent.sandbox.policy import SANDBOX_MODES

#: 本模块开始执行的时刻。启动监控用它作为基准，``--version`` 不会为此导入
#: 监控模块；真正创建监控器时把这个值传进去。
_PROCESS_START = time.perf_counter()

if TYPE_CHECKING:
    from braid_ai import (
        FakeClock,
        FauxProvider,
        FauxProviderState,
        FauxResponse,
        Model,
        Models,
        RetryPolicy,
    )
    from braid_ai.types import (
        AssistantMessage,
        EffortSelection,
        ImageContent,
        JsonValue,
        StreamOptions,
        TextContent,
        ThinkingContent,
        ToolCall,
        TranscriptContext,
    )
    from braid_ai.utils.clock import Clock
    from braid_coding_agent.assembly import SessionAssembler
    from braid_coding_agent.config import AgentConfig, RetrySettings
    from braid_coding_agent.credentials import Credentials
    from braid_coding_agent.extensions import ExtensionError
    from braid_coding_agent.mcp import McpRuntime
    from braid_coding_agent.mcp.config import McpServerConfig
    from braid_coding_agent.modes import NewSessionFn, Stdout
    from braid_coding_agent.modes.repl import ReplInput
    from braid_coding_agent.observability.exporter import SpanExporter
    from braid_coding_agent.observability.settings import ObservabilitySettings
    from braid_coding_agent.permissions.engine import (
        ApprovalHandler,
        PermissionMode,
        PermissionRestriction,
    )
    from braid_coding_agent.questions import QuestionHandler
    from braid_coding_agent.sandbox import SandboxMode
    from braid_coding_agent.sandbox.operations import SandboxOperations
    from braid_coding_agent.session import AgentSession
    from braid_coding_agent.settings import McpSettings
    from braid_coding_agent.startup.monitor import StartupMonitor
    from braid_coding_agent.startup.scheduler import BackgroundScheduler
    from braid_coding_agent.subagents.definitions import DefinitionDiagnostic
    from braid_coding_agent.subagents.runtime import SubagentRuntime
    from braid_coding_agent.subagents.settings import SubagentSpec

APP_NAME = "braid"

#: 明确"这次运行走哪条通道"的选项。给过其中任何一个，就不再默认进交互界面。
_CHANNEL_OPTIONS: tuple[str, ...] = ("-p", "--print", "--repl", "--tui", "--simple", "--mode")

#: serve 专属选项。与主命令一起给出时报错，而不是静默忽略。
_SERVE_OPTIONS: tuple[str, ...] = ("--host", "--port", "--token", "--cors-origin")

#: 帮助文本的尾部：子命令、通道与常见用法。选项表由解析器自己生成。
_EPILOG = """\
子命令:
  braid models             列出模型目录、价格与凭证来源
  braid auth status        查看每个 provider 的凭证来源（login / logout 见 braid auth -h）
  braid mcp list           查看 MCP 服务器的传输、信任与令牌（add / login 见 braid mcp -h）
  braid doctor             检查本机安装：Python、配置、凭证、沙箱、MCP 与终端
  braid upgrade            检查最新版本，询问后升级（--check 只检查）
  braid config init        写一份默认配置模板（path / migrate 见 braid config -h）
  braid setup              创建 ~/.braid 的目录与默认配置（重复执行不会覆盖）
  braid uninstall          卸载工具并删除 ~/.braid（--keep-data 只卸载工具）
  braid serve              启动 HTTP 服务（默认 127.0.0.1:4096，OpenAPI 见 /openapi.json）

通道:
  不给 -p/--repl/--tui/--mode 时进入交互会话：有终端走全屏界面，stdin 是管道时走
  行式 REPL。带位置参数就是"启动时先执行这个任务"，之后继续接受输入。

示例:
  braid                                     交互会话
  braid "把 tests 里的失败修掉"              交互会话，先跑这个任务
  braid -p "用一句话介绍会话树"              非交互单发
  braid -p                                  从 stdin 读提示，非交互单发
  braid --mode json "你好"                  事件流，每行一条 JSON
  braid -c --model deepseek/deepseek-flash  续接当前目录最近的会话
  braid serve --port 4096 --token local-dev HTTP 服务，/openapi.json 是接口文档
  braid -p "你好" --model faux/faux-1 --script fixtures/scripts/hello.json
                                            离线回归：faux 端点 + 响应脚本
"""


class _ParseFailure(Exception):
    """参数解析失败。消息进 ``CliArgs.diagnostics``，由入口打印到 stderr。"""


class _CliParser(argparse.ArgumentParser):
    """不打印、不退出：解析错误变成异常，帮助文本由调用方自己输出。

    argparse 的默认行为是 ``error()`` 里打印用法并以 2 退出。库调用方（测试、
    嵌入式用法）不应该收到 ``SystemExit``，进程边界上的退出码也由 :func:`main` 统一决定。
    """

    def error(self, message: str) -> NoReturn:
        raise _ParseFailure(message)

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        raise _ParseFailure(message or "参数解析中止")


def _port_value(raw: str) -> int:
    """端口：0 到 65535。0 表示由系统分配。"""
    if not raw.isdigit() or int(raw) > 65_535:
        raise argparse.ArgumentTypeError(f"expected an integer between 0 and 65535, got {raw!r}")
    return int(raw)


def _positive_int_value(raw: str) -> int:
    if not raw.isdigit() or int(raw) <= 0:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {raw!r}")
    return int(raw)


def _non_negative_int_value(raw: str) -> int:
    """重试次数允许 0：0 等于关闭。"""
    if not raw.isdigit():
        raise argparse.ArgumentTypeError(f"expected a non-negative integer, got {raw!r}")
    return int(raw)


def build_parser() -> argparse.ArgumentParser:
    """主命令的解析器。选项、默认值与帮助文本只有这一处定义。"""
    parser = _CliParser(
        prog=APP_NAME,
        description=(
            "基于 Python 的 Agent Harness 客户端：交互会话、非交互单发、JSON 事件流与 RPC。"
        ),
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        add_help=False,
        allow_abbrev=False,
    )

    general = parser.add_argument_group("通用")
    general.add_argument("-h", "--help", dest="help", action="store_true", help="显示本帮助并退出")
    general.add_argument(
        "-v", "--version", dest="version", action="store_true", help="显示版本并退出"
    )
    general.add_argument("--cwd", dest="cwd", metavar="PATH", help="工作目录（默认当前目录）")

    channel = parser.add_argument_group("通道")
    channel.add_argument(
        "-p",
        "--print",
        dest="print_mode",
        action="store_true",
        help="非交互式单发：处理完提示后退出；不给提示时读 stdin",
    )
    channel.add_argument(
        "--repl", dest="repl", action="store_true", help="行式交互 REPL：连续对话 + slash 命令"
    )
    channel.add_argument(
        "--tui", dest="tui", action="store_true", help="全屏 TUI：历史区 + 卡片 + 底部输入框"
    )
    channel.add_argument(
        "--simple", dest="simple", action="store_true", help="强制行式 REPL（即使有真实终端）"
    )
    channel.add_argument(
        "--mode",
        dest="mode",
        choices=("text", "json", "rpc"),
        default="text",
        help="显式输出模式：text 单发最终回答；json 输出事件流；rpc 长驻，用 JSONL 协议驱动",
    )

    model = parser.add_argument_group("模型与生成")
    model.add_argument(
        "--model",
        dest="model",
        metavar="provider/model",
        help="模型；裸 id 在整份目录里查找，也可搭配 --provider",
    )
    model.add_argument(
        "--provider", dest="provider", metavar="NAME", help="提供商名（配合裸模型 id）"
    )
    model.add_argument(
        "--effort",
        "--thinking",
        dest="effort",
        choices=("auto", *THINKING_LEVELS),
        metavar="LEVEL",
        help=f"思考强度：auto 按优先级继续取值；也可指定 {', '.join(THINKING_LEVELS)}",
    )
    model.add_argument(
        "--max-tokens",
        dest="max_tokens",
        type=_positive_int_value,
        metavar="N",
        help="单次回答的输出 token 上限（默认取模型目录值）",
    )
    model.add_argument(
        "--max-turns",
        dest="max_turns",
        type=_positive_int_value,
        metavar="N",
        help="单次 run 的回合上限（默认 200，超限以错误结束）",
    )
    model.add_argument(
        "--no-retry", dest="no_retry", action="store_true", help="关闭自动重试（默认开启）"
    )
    model.add_argument(
        "--max-retries",
        dest="max_retries",
        type=_non_negative_int_value,
        metavar="N",
        help="自动重试次数上限（默认 3，0 等于关闭）",
    )

    session = parser.add_argument_group("会话与配置")
    session.add_argument("--session", dest="session", metavar="PATH", help="恢复指定会话文件并继续")
    session.add_argument(
        "-c",
        "--continue",
        dest="continue_session",
        action="store_true",
        help="续接当前目录最近活动的会话",
    )
    session.add_argument(
        "--no-session", dest="no_session", action="store_true", help="不写会话文件"
    )
    session.add_argument("--session-dir", dest="session_dir", metavar="DIR", help="会话存储目录")
    session.add_argument(
        "--config",
        dest="configs",
        action="append",
        default=[],
        metavar="PATH",
        help="额外配置文件（可重复，按给出顺序后者覆盖前者）",
    )
    session.add_argument(
        "--no-checkpoint",
        dest="no_checkpoint",
        action="store_true",
        help="不记录文件快照（/undo、/redo 与会话 diff 不可用）",
    )

    tools = parser.add_argument_group("工具与安全")
    tools.add_argument(
        "--tools",
        dest="tools",
        metavar="LIST",
        help="逗号分隔的工具白名单（也可写 mcp__<服务器>__<工具>）",
    )
    tools.add_argument(
        "--permission-mode",
        dest="permission_mode",
        choices=PERMISSION_MODES,
        metavar="MODE",
        help=f"运行模式：{', '.join(PERMISSION_MODES)}（默认取配置）",
    )
    tools.add_argument(
        "--sandbox",
        dest="sandbox",
        choices=SANDBOX_MODES,
        metavar="MODE",
        help=f"沙箱：{', '.join(SANDBOX_MODES)}（默认取配置）",
    )
    tools.add_argument(
        "--sandbox-allow-domain",
        dest="sandbox_allow_domains",
        action="append",
        default=[],
        metavar="HOST",
        help="额外放行的出站域名（可重复；模型 API 域名自动放行）",
    )
    tools.add_argument(
        "--keep-tool-output",
        dest="keep_tool_output",
        action="store_true",
        help="保留全部完整命令输出（默认每会话留最近 20 个、7 天后清扫）",
    )
    tools.add_argument(
        "--trust-project",
        dest="trust_project",
        action="store_true",
        help="信任当前项目的权限配置（写入项目信任记录）",
    )
    tools.add_argument(
        "--no-context-files",
        "-nc",
        "--no-project-context",
        dest="no_context_files",
        action="store_true",
        help="不加载 AGENTS.md / CLAUDE.md",
    )
    tools.add_argument(
        "--no-instructions",
        dest="no_instructions",
        action="store_true",
        help="不加载配置里的 instructions 额外指令文件",
    )
    tools.add_argument(
        "--no-memory",
        dest="no_memory",
        action="store_true",
        help="不加载也不写入 Core Memory",
    )
    tools.add_argument(
        "--append-system-prompt",
        dest="append_system_prompt",
        action="append",
        default=[],
        metavar="TEXT",
        help="追加一段系统提示词；TEXT 是已存在的文件时读它的正文，可重复",
    )

    integration = parser.add_argument_group("集成")
    integration.add_argument(
        "--extension",
        dest="extensions",
        action="append",
        default=[],
        metavar="PATH",
        help="加载一个扩展文件（Python 模块，需定义 activate(api)），可重复",
    )
    integration.add_argument(
        "--mcp",
        dest="mcp",
        action="append",
        default=[],
        metavar="NAME",
        help="只启用指定的 MCP 服务器（配置文件里定义），可重复",
    )
    integration.add_argument(
        "--no-mcp", dest="no_mcp", action="store_true", help="不连接任何 MCP 服务器"
    )
    integration.add_argument(
        "--trust-mcp",
        dest="trust_mcp",
        action="store_true",
        help="信任全部 MCP 服务器，跳过首次连接的风险确认",
    )
    integration.add_argument(
        "--refresh-models",
        dest="refresh_models",
        action="store_true",
        help="拉取 discover 端点的最新模型清单并写入缓存",
    )
    integration.add_argument(
        "--script",
        dest="script",
        metavar="PATH",
        help="testing-only：faux 响应脚本，只对 faux/* 模型有效",
    )

    server = parser.add_argument_group("服务（braid serve）")
    server.add_argument(
        "--host",
        dest="host",
        default="127.0.0.1",
        metavar="ADDR",
        help="监听地址（默认 127.0.0.1）",
    )
    server.add_argument(
        "--port",
        dest="port",
        type=_port_value,
        default=4096,
        metavar="N",
        help="监听端口（默认 4096，0 由系统分配）",
    )
    server.add_argument(
        "--token",
        dest="token",
        metavar="TOKEN",
        help="Bearer Token（也可用环境变量 BRAID_SERVER_TOKEN）",
    )
    server.add_argument(
        "--cors-origin",
        dest="cors_origins",
        action="append",
        default=[],
        metavar="ORIGIN",
        help="允许的浏览器来源（可重复；* 表示任意来源）",
    )

    interface = parser.add_argument_group("界面与日志")
    interface.add_argument(
        "--theme",
        dest="theme",
        choices=THEME_NAMES,
        default="auto",
        metavar="NAME",
        help=f"界面主题（默认 auto 按终端背景探测）：{', '.join(THEME_NAMES)}",
    )
    interface.add_argument(
        "--log-format",
        dest="log_format",
        choices=LOG_FORMATS,
        metavar="FORMAT",
        help=f"结构化日志格式（日志走 stderr）：{', '.join(LOG_FORMATS)}",
    )
    interface.add_argument(
        "--log-level",
        dest="log_level",
        type=str.upper,
        choices=LOG_LEVELS,
        metavar="LEVEL",
        help=f"日志级别：{', '.join(LOG_LEVELS)}（默认 WARNING）",
    )

    positional = parser.add_argument_group("位置参数")
    positional.add_argument(
        "items",
        nargs="*",
        metavar="PROMPT",
        help="@ 开头的是文件（图片作为附件），其余按顺序拼成提示；``--`` 之后一律按提示处理",
    )
    return parser


THINKING_LEVELS: tuple[str, ...] = ("off", "minimal", "low", "medium", "high", "xhigh", "max")

#: 全局配置目录的环境变量名。
AGENT_DIR_ENV = "BRAID_AGENT_DIR"

SIGINT_EXIT_CODE = 130
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


class CliError(Exception):
    """用户可修正的错误（参数、模型名、脚本路径）。打印到 stderr，退出码 1。"""


@dataclass(slots=True)
class CliArgs:
    """解析结果。``diagnostics`` 里的 error 让入口在装配前失败退出。"""

    print_mode: bool = False
    repl: bool = False
    tui: bool = False
    simple: bool = False
    serve: bool = False
    host: str = "127.0.0.1"
    port: int = 4096
    token: str | None = None
    cors_origins: list[str] = field(default_factory=list[str])
    serve_option_used: bool = False
    mode: str = "text"
    mode_explicit: bool = False
    model: str | None = None
    provider: str | None = None
    effort: EffortSelection | None = None
    max_tokens: int | None = None
    max_turns: int | None = None
    no_retry: bool = False
    max_retries: int | None = None
    configs: list[str] = field(default_factory=list[str])
    session: str | None = None
    continue_session: bool = False
    no_session: bool = False
    session_dir: str | None = None
    tools: str | None = None
    permission_mode: PermissionMode | None = None
    sandbox: SandboxMode | None = None
    sandbox_allow_domains: list[str] = field(default_factory=list[str])
    no_checkpoint: bool = False
    keep_tool_output: bool = False
    extensions: list[str] = field(default_factory=list[str])
    mcp: list[str] = field(default_factory=list[str])
    no_mcp: bool = False
    trust_mcp: bool = False
    trust_project: bool = False
    refresh_models: bool = False
    cwd: str | None = None
    no_context_files: bool = False
    no_instructions: bool = False
    no_memory: bool = False
    append_system_prompt: list[str] = field(default_factory=list[str])
    script: str | None = None
    theme: str = "auto"
    log_format: str | None = None
    log_level: str | None = None
    help: bool = False
    version: bool = False
    messages: list[str] = field(default_factory=list[str])
    file_args: list[str] = field(default_factory=list[str])
    diagnostics: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])

    def error(self, message: str) -> None:
        self.diagnostics.append(("error", message))


def parse_args(argv: Sequence[str]) -> CliArgs:
    """解析命令行。失败收集进 ``diagnostics``，不抛 ``SystemExit``。

    位置参数与选项可以交错（``braid "任务" --model x``）；``--`` 之后的 token 一律
    按位置参数处理；``@`` 开头的归入 ``file_args``，其余按顺序进 ``messages``。
    """
    values = list(argv)
    try:
        namespace, extras = build_parser().parse_known_intermixed_args(values)
    except _ParseFailure as failure:
        args = CliArgs()
        args.error(str(failure))
        return args
    data = vars(namespace)
    items: list[str] = data.pop("items")
    args = CliArgs(**data)
    for item in items:
        if item.startswith("@"):
            args.file_args.append(item[1:])
        else:
            args.messages.append(item)
    for extra in extras:
        args.error(f"Unknown option: {extra}")
    # 这两个"出现过没有"的判定要看原始 argv：argparse 只保留最后一次赋值，
    # 而"给过 --mode"与"mode 的值是 text"是两件事。
    args.mode_explicit = _used(values, _CHANNEL_OPTIONS)
    args.serve_option_used = _used(values, _SERVE_OPTIONS)
    return args


def _used(values: Sequence[str], names: Sequence[str]) -> bool:
    """argv 里是否出现过这些选项（含 ``--name=value``）。``--`` 之后的不算。"""
    for token in values:
        if token == "--":
            return False
        if token in names:
            return True
        if any(token.startswith(f"{name}=") for name in names):
            return True
    return False


# ---------------------------------------------------------------------- 装配


def _echo_max_tokens(
    context: TranscriptContext,
    options: StreamOptions | None,
    state: FauxProviderState,
    model: Model,
) -> AssistantMessage:
    """把这次请求的输出预算原样写进回答——离线验证 ``--max-tokens`` 的接线。

    输出预算是请求参数，不出现在事件流里，所以只能让它绕一圈回到回答文本上：
    ``max_tokens=<值>``。``None`` 表示 CLI 没设上限，Provider 会用模型目录的值。
    """
    from braid_ai import faux_message

    del context, state, model
    budget = options.max_tokens if options is not None else None
    return faux_message(f"max_tokens={budget}")


def _faux_provider(script_path: str, clock: FakeClock) -> FauxProvider:
    """读 faux 脚本并造出 provider（脚本格式见 fixtures/scripts/hello.json）。

    测试专用入口：只在这里把 JSON 翻译成 ``FauxProvider`` 的响应队列，
    不渗进 Provider 或 Agent。步骤有三种形态：

    - ``{"text": ..., "tool_calls": [...]}``：既定助手消息；
    - ``{"text": [第一段, 第二段], ...}``：同一条消息里的多个文本块；
    - ``{"thinking": "推理内容", ...}``：推理块，后跟可选的 ``text``；
    - ``{"echo_max_tokens": true}``：把收到的输出预算写进回答（见 :func:`_echo_max_tokens`）。
    """
    from braid_ai import (
        FauxProvider,
        faux_message,
        faux_thinking,
        faux_tool_call,
    )
    from braid_ai.types import TextContent

    try:
        data: dict[str, JsonValue] = json.loads(Path(script_path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise CliError(f"无法读取脚本 {script_path}: {exc}") from exc
    provider_spec = data.get("provider") or {}
    assert isinstance(provider_spec, dict)
    chunk = provider_spec.get("chunk_size", [4, 4])
    assert isinstance(chunk, list) and len(chunk) == 2
    faux = FauxProvider(
        seed=int(provider_spec.get("seed", 0)),  # type: ignore[arg-type]
        chunk_size=(int(chunk[0]), int(chunk[1])),  # type: ignore[index]
        chunk_delay_ms=float(provider_spec.get("delay_ms", 0)),  # type: ignore[arg-type]
        clock=clock,
    )
    responses: list[FauxResponse] = []
    script_steps = data.get("script", [])
    assert isinstance(script_steps, list)
    for step in script_steps:
        assert isinstance(step, dict)
        if step.get("echo_max_tokens"):
            responses.append(_echo_max_tokens)
            continue
        # 助手消息的内容块只有两种：工具调用与文本。``text`` 给列表就是同一条
        # 消息里的多个文本块——真实端点很少这么回，但协议允许，渲染必须分开。
        blocks: list[TextContent | ToolCall | ThinkingContent] = []
        thinking = step.get("thinking")
        if isinstance(thinking, str) and thinking:
            blocks.append(faux_thinking(thinking))
        tool_calls = step.get("tool_calls") or []
        assert isinstance(tool_calls, list)
        for raw_call in tool_calls:
            assert isinstance(raw_call, dict)
            arguments = raw_call.get("arguments") or {}
            assert isinstance(arguments, dict)
            blocks.append(faux_tool_call(str(raw_call["name"]), arguments, id=str(raw_call["id"])))
        text = step.get("text")
        texts = [text] if isinstance(text, str) else text if isinstance(text, list) else []
        for piece in texts:
            assert isinstance(piece, str)
            if piece:
                blocks.append(TextContent(text=piece))
        error_message = step.get("error_message")
        stop_reason = str(step.get("stop_reason", "stop"))
        if error_message is not None and stop_reason in ("error", "aborted"):
            responses.append(
                faux_message(blocks, stop_reason=stop_reason, error_message=str(error_message))  # type: ignore[arg-type]
            )
        else:
            responses.append(faux_message(blocks, stop_reason=stop_reason))  # type: ignore[arg-type]
    faux.set_responses(responses)
    return faux


def _select_model(models: Models, spec: str, provider: str | None) -> Model:
    """把 ``--model`` / ``--provider`` 解析成目录里的一个模型。

    三种写法：``provider/id`` 直接定位；裸 id 搭配 ``--provider``；裸 id 单独给出时在
    整份目录里找。最后一种命中多家就报错——同一个 id 出现在两家端点下时，猜错的那家
    用的是别人的额度和别人的价目表。
    """
    if "/" in spec:
        provider_id, _, model_id = spec.partition("/")
        return _require_model(models, provider_id, model_id)
    if provider is not None:
        return _require_model(models, provider, spec)

    matches = [model for model in models.list_models() if model.id == spec]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise CliError(f"未知模型: {spec}（可用: {_model_specs(models)}）")
    known = ", ".join(f"{model.provider}/{model.id}" for model in matches)
    raise CliError(f"模型 {spec} 在多家 provider 下都有：{known}；请写成 provider/id")


def _require_model(models: Models, provider_id: str, model_id: str) -> Model:
    if models.get_provider(provider_id) is None:
        known = ", ".join(_provider_ids(models)) or "（目录为空）"
        raise CliError(f"未知 provider: {provider_id}（可用: {known}）")
    model = models.get_model(provider_id, model_id)
    if model is None:
        known = ", ".join(f"{m.provider}/{m.id}" for m in models.list_models(provider_id))
        raise CliError(f"未知模型: {provider_id}/{model_id}（可用: {known}）")
    return model


def _provider_ids(models: Models) -> list[str]:
    """注册表里的 provider 名，按目录顺序去重。"""
    seen: dict[str, None] = {}
    for model in models.list_models():
        seen.setdefault(model.provider, None)
    return list(seen)


def _provider_hosts(config: AgentConfig) -> tuple[str, ...]:
    """模型 API 的域名。沙箱网络策略的默认允许列表就是它。

    沙箱开启后 ``bash`` 里唯一"必须能通"的出站目标是模型端点（例如一个调用模型的
    脚本）。把它自动并进允许列表，用户就不必为了跑通自己的工具再抄一遍域名；
    其余域名仍然要显式放行。
    """
    hosts: list[str] = []
    for entry in config.providers:
        host = urlsplit(entry.base_url).hostname
        if host and host not in hosts:
            hosts.append(host)
    return tuple(hosts)


def _sandbox_mode_for(
    permission_mode: PermissionMode,
    restriction: PermissionRestriction,
    explicit: SandboxMode | None,
    configured: SandboxMode,
) -> SandboxMode:
    """审批模式决定必须存在的执行边界。

    ``default`` 与 ``auto`` 要求工作区沙箱；``read-only`` 限制把它收紧到只读。
    ``full`` 关闭沙箱；只有显式的 ``--sandbox`` 能在这次运行里重新加上边界。
    配置里的 ``sandbox.mode`` 是常驻默认值，不能把用户显式选择的 ``full`` 变成
    一个仍然受内核沙箱限制的会话。
    """
    if restriction == "read-only":
        return "read-only"
    if restriction == "plan":
        return "workspace-write"
    if permission_mode == "full":
        return explicit if explicit is not None else "off"
    if explicit in ("off", "network-only"):
        raise CliError(
            f"--permission-mode {permission_mode} 需要工作区沙箱，"
            f"不能使用 --sandbox {explicit}；要关闭沙箱请切换到 --permission-mode full"
        )
    if explicit == "read-only" or configured == "read-only":
        return "read-only"
    return "workspace-write"


def _names_faux(spec: str, provider: str | None) -> bool:
    """``--model`` / ``--provider`` 是否指名了 faux。

    faux 只有在给了 ``--script`` 时才注册；这里单独判断是为了在"用户以为 faux 一直可用"
    这种最常见的用法上给出指引，而不是一句"未知 provider: faux"。
    """
    if "/" in spec:
        return spec.partition("/")[0] == "faux"
    return provider == "faux"


def _model_specs(models: Models) -> str:
    return ", ".join(f"{model.provider}/{model.id}" for model in models.list_models())


def infer_model_spec(config: AgentConfig, credentials: Credentials) -> str | None:
    """没有显式默认时，从凭证可用的 provider 里挑一个 ``provider/id``。

    用户 ``braid auth login`` 之后裸跑 ``braid`` 应当直接用那家端点启动。按配置里的
    声明顺序找第一个「凭证可用且名下有模型」的 provider，取它的第一个模型。免密端点
    也算可用。没有任何可用 provider 时返回 ``None``，调用方保留原来的 faux 兜底与
    引导错误。
    """
    for entry in config.providers:
        if not entry.models:
            continue
        if credentials.status(entry.id).available:
            return f"{entry.id}/{entry.models[0].id}"
    return None


def _load_file_args(paths: Sequence[str], cwd: str) -> tuple[str, list[ImageContent]]:
    """``@file`` → 文本拼进首条提示；图片转 base64 附件（相对 --cwd 解析）。"""
    from braid_ai.types import ImageContent

    texts: list[str] = []
    images: list[ImageContent] = []
    for raw in paths:
        path = Path(raw)
        if not path.is_absolute():
            path = Path(cwd) / path
        if not path.exists():
            raise CliError(f"文件不存在: {raw}")
        if path.suffix.lower() in _IMAGE_SUFFIXES:
            images.append(
                ImageContent(
                    data=base64.b64encode(path.read_bytes()).decode("ascii"),
                    mime_type=f"image/{path.suffix.lstrip('.').lower()}",
                )
            )
        else:
            texts.append(path.read_text(encoding="utf-8"))
    return "\n\n".join(texts), images


def _prompt_input(value: str) -> str:
    """``--append-system-prompt`` 的一个取值：存在的文件读正文，否则当作字面文本。

    文件读不出来时直接报错，而不是退回原字符串：把一段提示词静默换成一段文件名，
    用户看到的是模型行为莫名变化，查不到原因。
    """
    from braid_coding_agent.prompt.context_files import strip_bom

    path = Path(value).expanduser()
    if not path.is_file():
        return value
    try:
        return strip_bom(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise CliError(f"无法读取 --append-system-prompt 文件 {value}: {exc}") from exc


def _observability_settings(
    settings: ObservabilitySettings, args: CliArgs
) -> ObservabilitySettings:
    """CLI 的 --log-format / --log-level 覆盖配置文件。"""
    from dataclasses import replace

    result = settings
    if args.log_format is not None:
        result = replace(result, log_format=args.log_format)  # type: ignore[arg-type]
    if args.log_level is not None:
        result = replace(result, log_level=args.log_level)
    return result


def _collect_secret_values(config: AgentConfig) -> tuple[str, ...]:
    """装配时收集已知秘密值，交给日志过滤器。只读环境变量名，不记录整表。"""
    secrets: list[str] = []
    for entry in config.providers:
        env_name = entry.env_key
        if env_name and env_name in os.environ and os.environ[env_name]:
            secrets.append(os.environ[env_name])
        if entry.api_key:
            secrets.append(entry.api_key)
    return tuple(dict.fromkeys(secrets))


def _build_span_exporter(
    settings: ObservabilitySettings, *, agent_dir: Path
) -> SpanExporter | None:
    """按配置选择导出器。OTel 关闭且不落 JSONL 时返回 None（收集器用 noop）。"""
    from braid_coding_agent.observability.exporter import (
        JsonFileSpanExporter,
        NoopSpanExporter,
    )

    if not settings.enabled:
        return None
    if settings.export_jsonl:
        return JsonFileSpanExporter(Path(settings.export_jsonl).expanduser())
    if settings.otel_enabled:
        # 没有注入外部 OTel exporter 时保持 noop：观测不得悄悄外发数据。
        return NoopSpanExporter()
    return None


def _resolve_retry_policy(args: CliArgs, settings: RetrySettings) -> RetryPolicy:
    """把配置与命令行参数合成会话层的重试策略。

    这一层只存在于产品装配：``AgentSession`` 缺省 ``None`` 仍表示不重试，编程调用方
    必须自己选策略。``--no-retry`` 直接关掉开关，``--max-retries`` 只改次数；
    其余数值来自配置，四个字段都在装配点一次定好，三种模式共用同一个对象。
    """
    from braid_ai import RetryPolicy

    return RetryPolicy(
        enabled=settings.enabled and not args.no_retry,
        max_retries=settings.max_retries if args.max_retries is None else args.max_retries,
        base_delay_ms=settings.base_delay_ms,
        max_agent_delay_ms=settings.max_agent_delay_ms,
    )


def _stdin_text() -> str | None:
    """管道 stdin：不是 tty 且有内容时读入，前置到第一条提示。"""
    if sys.stdin.isatty():
        return None
    try:
        data = sys.stdin.read()
    except OSError:
        return None
    return data if data.strip() else None


def _print_extension_error(error: ExtensionError) -> None:
    """装载期的扩展诊断：写 stderr。

    运行期的扩展失败走会话事件（渲染器或 JSON 协议），装载期还没有会话可挂，
    所以直接写 stderr——stdout 是协议通道，诊断不能混进去。
    """
    print(
        f"{APP_NAME}: 扩展 {error.extension} 在 {error.event} 上失败：{error.error}",
        file=sys.stderr,
    )


def _terminal_width() -> int:
    """REPL 的折行列数：TTY 取真实宽度并夹到 40–120，非 TTY 固定 80。

    夹上界是因为超过 120 列的行没人读得舒服；夹下界是因为 30 列的终端里
    折出来的碎片比读原文还累。
    """
    if not sys.stdout.isatty():
        return 80
    columns = shutil.get_terminal_size((80, 24)).columns
    return max(40, min(columns, 120))


def _agent_dir() -> Path:
    """全局配置目录 ``~/.braid``：规则、技能、设置、会话、REPL 历史、MCP 与模型目录都在这里。

    ``BRAID_AGENT_DIR`` 可以整目录换掉：
    容器与测试需要一份隔离的全局配置，而改 ``HOME`` 会连带影响别的工具。
    """
    override = os.environ.get(AGENT_DIR_ENV)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".braid"


def _history_path() -> Path | None:
    """REPL 历史文件。目录建不出来时返回 ``None``（退回内存历史）。

    交互入口不该因为一个历史文件起不来——只读的 HOME、容器里的临时用户都会
    让 ``mkdir`` 失败。
    """
    path = _agent_dir() / "repl_history.txt"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    return path


# ---------------------------------------------------------------------- 运行


#: 子命令名。出现在第一个位置时不由主解析器处理——``braid models`` 后面的东西
#: 永远不是提示文本。``serve`` 不在这里：它要走完整的装配流程。
SUBCOMMANDS = frozenset(
    {"models", "auth", "mcp", "doctor", "upgrade", "config", "setup", "uninstall"}
)


async def _run_subcommand(argv: Sequence[str]) -> int:
    """跑一个子命令。``CommandError`` 翻成 ``CliError``，退出码约定只有一份。"""
    from braid_coding_agent.commands import CommandError
    from braid_coding_agent.commands.auth import run as run_auth_command
    from braid_coding_agent.commands.config import run as run_config_command
    from braid_coding_agent.commands.doctor import run as run_doctor_command
    from braid_coding_agent.commands.mcp import run as run_mcp_command
    from braid_coding_agent.commands.models import run as run_models_command
    from braid_coding_agent.commands.setup import run as run_setup_command
    from braid_coding_agent.commands.uninstall import run as run_uninstall_command
    from braid_coding_agent.commands.upgrade import run as run_upgrade_command

    name = argv[0]
    rest = list(argv[1:])
    cwd = os.getcwd()
    try:
        if name == "models":
            return await run_models_command(rest, agent_dir=_agent_dir(), cwd=cwd)
        if name == "mcp":
            return await run_mcp_command(rest, agent_dir=_agent_dir(), cwd=cwd)
        if name == "doctor":
            return run_doctor_command(rest, agent_dir=_agent_dir(), cwd=cwd)
        if name == "upgrade":
            return await run_upgrade_command(rest, agent_dir=_agent_dir(), cwd=cwd)
        if name == "config":
            return run_config_command(rest, agent_dir=_agent_dir(), cwd=cwd)
        if name == "setup":
            return run_setup_command(rest, agent_dir=_agent_dir(), cwd=cwd)
        if name == "uninstall":
            return run_uninstall_command(rest, agent_dir=_agent_dir(), cwd=cwd)
        return run_auth_command(rest, agent_dir=_agent_dir(), cwd=cwd)
    except CommandError as exc:
        raise CliError(str(exc)) from exc


#: 一次从 stdin 读多少字节。管道上 ``read1`` 有多少给多少，这个值只是上限。
_STDIN_CHUNK = 65536


async def _stdin_chunks() -> AsyncIterator[bytes]:
    """stdin 的字节块，供 RPC 的行切分消费。

    读放在守护线程里：``read1`` 在管道上会一直阻塞到有数据，丢进默认线程池会让
    进程退出卡在 ``shutdown_default_executor``（Python 3.12 等 300 秒）。守护线程
    随进程消失，事件循环关掉之后它发不出东西也不影响退出。
    """
    loop = asyncio.get_running_loop()
    stream = cast(io.BufferedReader, sys.stdin.buffer)
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    closed = threading.Event()

    def put(chunk: bytes | None) -> None:
        if closed.is_set():
            return
        queue.put_nowait(chunk)

    def pump() -> None:
        while True:
            chunk = stream.read1(_STDIN_CHUNK)
            if closed.is_set():
                return
            try:
                loop.call_soon_threadsafe(put, chunk or None)
            except RuntimeError:  # 循环已关闭：没有消费者了，安静退出
                closed.set()
                return
            if not chunk:
                return

    threading.Thread(target=pump, name="braid-rpc-stdin", daemon=True).start()
    try:
        while (chunk := await queue.get()) is not None:
            yield chunk
    finally:
        closed.set()


async def _run_serve(
    *,
    assembler: SessionAssembler,
    models: Models,
    mcp: McpRuntime | None,
    cwd: str,
    clock: Clock,
    args: CliArgs,
) -> int:
    """启动 HTTP 服务。参数从主命令解析结果里来，装配复用同一个 assembler。

    ``--no-session`` 时服务只保留内存会话：请求之间共享，进程退出即消失。默认落盘
    到 ``--session-dir`` 或按 cwd 编码的目录，重启后仍能从列表里找到。
    """
    from braid_coding_agent import __version__
    from braid_coding_agent.server import ServerConfigError, ServerOptions, serve
    from braid_coding_agent.session.manager import default_session_dir

    session_dir = (
        None
        if args.no_session
        else (args.session_dir or default_session_dir(cwd, str(_agent_dir())))
    )
    options = ServerOptions(
        host=args.host,
        port=args.port,
        token=args.token,
        cors_origins=tuple(args.cors_origins),
    )
    try:
        return await serve(
            assembler=assembler,
            models=models,
            mcp=mcp,
            cwd=cwd,
            session_dir=session_dir,
            clock=clock,
            version=__version__,
            options=options,
        )
    except ServerConfigError as exc:
        raise CliError(str(exc)) from exc


def _record_writer(stream: TextIO) -> Stdout:
    """把"写一条记录"绑到一个具体的流上。

    绑流而不是用 ``sys.stdout``：RPC 期间 ``sys.stdout`` 会被指向 stderr（见
    :func:`_run_rpc`），协议写出不能跟着一起被重定向。
    """

    async def write(record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False)
        await asyncio.to_thread(_write_line, stream, line)

    return write


def _write_line(stream: TextIO, line: str) -> None:
    print(line, file=stream, flush=True)


async def _run_rpc(
    *,
    session: AgentSession,
    new_session: NewSessionFn,
    bind_approval: Callable[[ApprovalHandler], None],
    bind_question: Callable[[QuestionHandler], None],
    mcp: McpRuntime | None = None,
    subagents: SubagentRuntime | None = None,
    monitor: StartupMonitor | None = None,
    scheduler: BackgroundScheduler | None = None,
) -> int:
    """跑到 stdin 关闭或收到终止信号。协议内的失败都是响应，不是进程失败。

    ``redirect_stdout`` 期间，任何"顺手 print 一句"的代码
    （将来的扩展、某个依赖的调试输出）会写到 stderr，而不是把一行非 JSON 混进
    协议流。协议自己的写出绑定在进入重定向之前抓到的 ``sys.stdout`` 上。

    退出码只在信号驱动的退出上非零（143 / 129），见
    :class:`~braid_coding_agent.modes.lifecycle.TerminationHandler`。那种情况下函数
    不返回，收尾后直接结束进程：stdin 的读泵是一个阻塞在管道上的守护线程，
    解释器收尾会卡在它的缓冲锁上（``Fatal Python error: _enter_buffered_busy``）。
    MCP 子进程已经由 ``dispose`` 里的 ``session_shutdown`` 关掉，跳过外层
    ``finally`` 不会留下孤儿。
    """
    from braid_coding_agent.modes.rpc import RpcServer

    stdout = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        server = RpcServer(
            session=session,
            new_session=new_session,
            mcp=mcp,
            subagents=subagents,
            monitor=monitor,
            scheduler=scheduler,
        )
        bind_approval(server.request_approval)
        bind_question(server.request_question)
        code = await server.run(
            _stdin_chunks(), _record_writer(stdout), flush=lambda: stdout.flush()
        )
    if code != 0:
        stdout.flush()
        exit_process(code)
    return code


async def _connect_mcp(
    args: CliArgs,
    cwd: str,
    settings: McpSettings,
    *,
    monitor: StartupMonitor | None = None,
    defer: bool = False,
) -> McpRuntime | None:
    """读 MCP 配置、完成信任确认并装入工具目录。没有服务器时返回 ``None``。

    配置错误写 stderr 后继续：一条写坏的条目不该让整个进程起不来。``--mcp`` 指名的
    服务器不存在则是用法错误——用户明确要的东西给不出来，退出比"少了一个工具"清楚。

    连接之前先过一道信任确认：MCP 服务器是外部进程，不经过操作系统沙箱。首次连接
    要么在终端里回答一次（记进 ``~/.braid/mcp_trust.json``），要么用
    ``--trust-mcp`` / 条目上的 ``"trusted": true`` 显式表达。无终端又不确认的服务器
    直接跳过——「悄悄启动一个不受保护的进程」不该是默认行为。

    ``defer`` 为真时这里不建立连接：缓存里的工具元信息先注册给界面与模型，服务器
    由后台调度器逐个启动，慢服务器不会挡住首次界面。缓存缺失时工具在第一次调用或
    后台连接完成后出现。全屏 TUI 与真实终端里的行式 REPL 使用这条路径；批量模式与
    管道 stdin 在第一次提问或命令之前就把服务器接好，脚本里点名的 MCP 工具不会因为
    连接还没完成而报错。
    """
    from braid_coding_agent.mcp.config import load_mcp_config

    if args.no_mcp:
        return None
    loaded = load_mcp_config(_agent_dir(), cwd)
    for message in loaded.errors:
        print(f"{APP_NAME}: {message}", file=sys.stderr)
    if args.mcp:
        missing = [name for name in args.mcp if name not in loaded.servers]
        if missing:
            known = ", ".join(sorted(loaded.servers)) or "（配置里没有服务器）"
            raise CliError(f"未知 MCP 服务器: {', '.join(missing)}（可用: {known}）")
        selected = [loaded.servers[name] for name in dict.fromkeys(args.mcp)]
    else:
        selected = list(loaded.servers.values())
    if not selected:
        return None
    approved = _mcp_trust_gate(selected, trust_all=args.trust_mcp)
    if not approved:
        return None
    from braid_coding_agent.mcp.runtime import McpRuntime

    runtime = McpRuntime(
        approved,
        cwd=cwd,
        agent_dir=_agent_dir(),
        settings=settings,
        # 服务端一个进程多个会话共用这份运行时：一个会话结束不该关掉别人的工具。
        close_on_session_shutdown=not args.serve,
    )
    hydrated = runtime.hydrate_cache()
    if monitor is not None:
        total = len(runtime.connections)
        monitor.increment("mcp_servers_total", total)
        monitor.increment("mcp_servers_cached", hydrated)
        if total:
            monitor.metric("mcp_cache_hit_rate", hydrated / total)
        monitor.mark("mcp_catalog_cached", detail=f"{hydrated}/{total} 个服务器命中缓存")
    if not defer:
        await runtime.connect()
        for status in runtime.statuses():
            if status.error is not None:
                print(
                    f"{APP_NAME}: MCP 服务器 {status.name} 连接失败：{status.error}",
                    file=sys.stderr,
                )
        if monitor is not None:
            monitor.mark("mcp_servers_ready")
    return runtime


def _mcp_trust_gate(
    servers: Sequence[McpServerConfig], *, trust_all: bool
) -> list[McpServerConfig]:
    """逐个确认 MCP 服务器的信任，返回允许连接的子集。

    :param trust_all: ``--trust-mcp``。一次命令行里的显式批准，只对本次运行有效；
        想跨进程记住就回答一次交互提问，或写进配置。
    """
    from braid_coding_agent.mcp.trust import (
        is_trusted,
        load_trust,
        remember,
        risk_notice,
        save_trust,
    )

    agent_dir = _agent_dir()
    records = load_trust(agent_dir)
    interactive = sys.stdin.isatty()
    approved: list[McpServerConfig] = []
    changed = False
    for server in servers:
        if trust_all or server.trusted or is_trusted(records, server):
            approved.append(server)
            continue
        print(f"{APP_NAME}: {risk_notice(server)}", file=sys.stderr)
        if interactive and _ask_yes_no(f"{APP_NAME}: 仍然连接服务器 {server.name}？[y/N] "):
            remember(records, server)
            changed = True
            approved.append(server)
            continue
        print(
            f"{APP_NAME}: 已跳过 MCP 服务器 {server.name}（未确认信任）。"
            '确认方式：加 --trust-mcp，或在 mcp.json 的该条目里写 "trusted": true',
            file=sys.stderr,
        )
    if changed:
        save_trust(agent_dir, records)
    return approved


def _ask_yes_no(prompt: str) -> bool:
    """在终端问一次是/否。读不到输入按否处理——失败关闭。"""
    print(prompt, end="", file=sys.stderr, flush=True)
    try:
        answer = sys.stdin.readline()
    except (OSError, KeyboardInterrupt):
        return False
    return answer.strip().lower() in ("y", "yes")


def session_uses_compaction(args: CliArgs) -> bool:
    """长驻会话（TUI、行式 REPL、RPC）需要自动压缩；一次性 print 用不上。"""
    return bool(args.tui or args.repl or args.mode == "rpc")


def _latest_session_path(args: CliArgs, cwd: str) -> str:
    """``--continue`` 的目标：当前工作目录会话目录里最近活动的那一份。

    会话目录按工作目录编码，所以"续接"在这个目录里只可能指同一个项目的历史；
    排序按最后一条条目的时间戳，跨天再回来也拿得到真正在用的那份。

    :raises CliError: 目录里没有任何会话。
    """
    from braid_coding_agent.session.discovery import list_sessions
    from braid_coding_agent.session.manager import default_session_dir

    session_dir = args.session_dir or default_session_dir(cwd, str(_agent_dir()))
    listing = list_sessions(session_dir, limit=1)
    if not listing.sessions:
        hint = f"（另有 {len(listing.skipped)} 个文件读不出来）" if listing.skipped else ""
        raise CliError(f"--continue 没有可续接的会话：{session_dir} 下没有会话文件{hint}")
    return listing.sessions[0].path


async def run_cli(argv: Sequence[str]) -> int:
    """解析 → 装配 → 按模式跑。返回进程退出码。"""
    # ``braid serve`` 是独立通道：选项与主命令共用同一套解析器，只有"监听在哪里"
    # 是它独有的。放在子命令分流之前，因为服务端需要全部装配参数（模型、工具、
    # 权限、MCP），不应该另写一份。
    if argv and argv[0] == "serve":
        args = parse_args(argv[1:])
        args.serve = True
        args.mode_explicit = True
    elif argv and argv[0] in SUBCOMMANDS:
        # 子命令分流：``braid models`` 后面的东西永远不是提示文本。
        return await _run_subcommand(argv)
    else:
        args = parse_args(argv)
    if args.help:
        print(build_parser().format_help(), end="")
        return 0
    if args.version:
        from braid_coding_agent import __version__

        print(f"{APP_NAME} {__version__}")
        return 0
    for _, message in args.diagnostics:
        print(message, file=sys.stderr)
        return 1
    from braid_coding_agent.startup.monitor import StartupMonitor

    monitor = StartupMonitor(process_start=_PROCESS_START)
    monitor.begin()
    monitor.mark("args_parsed")
    # 模式互斥在装配之前判定：这几种组合都不该先建出一个会话文件再报错。
    interactive_flags = (args.repl, args.tui, args.simple)
    if any(interactive_flags) and args.print_mode:
        raise CliError("交互模式（--repl/--tui/--simple）与 -p/--print 互斥")
    if any(interactive_flags) and args.mode != "text":
        raise CliError(f"交互模式不支持 --mode {args.mode}：交互画面不是协议流")
    if sum(1 for flag in interactive_flags if flag) > 1:
        raise CliError("--repl、--tui、--simple 三者互斥")
    # 续接与指定文件是同一件事的两种说法，同时给出说明用户没想清楚要哪一份；
    # 与 --no-session 一起则自相矛盾（续接的对象就是会话文件）。
    if args.continue_session:
        if args.session is not None:
            raise CliError("--continue 与 --session 互斥：一个取最近的会话，一个指定文件")
        if args.no_session:
            raise CliError("--continue 需要会话文件，与 --no-session 互斥")
    # serve 是长驻服务：交互画面、单发与 RPC 都与它互斥；它自己的选项也不能
    # 被无声明地忽略。这一段排在 --tui 的终端检查之前，"serve 不接受 --tui"
    # 比"管道里不能用 --tui"更贴近用户真正问的问题。
    if args.serve:
        if any(interactive_flags) or args.print_mode:
            raise CliError("serve 不接受 -p/--repl/--tui/--simple：它是长驻服务")
        if args.mode != "text":
            raise CliError("serve 不接受 --mode：HTTP 是它自己的通道")
        if args.session is not None:
            raise CliError("serve 不接受 --session：会话在服务运行期间按需打开")
        if args.continue_session:
            raise CliError("serve 不接受 --continue：会话在服务运行期间按需打开")
        if args.messages or args.file_args:
            raise CliError("serve 不接受位置参数与 @file：请求从 HTTP 进来")
    elif args.serve_option_used:
        raise CliError("--host/--port/--token/--cors-origin 只用于 braid serve")
    if args.tui and not sys.stdin.isatty():
        raise CliError("--tui 需要真实终端：管道 stdin 请用行式 REPL（--simple）")
    # 没有显式给出 -p / --repl / --tui / --simple / --mode 时默认开启交互会话。
    # 有真实终端用全屏 TUI；stdin 是管道（测试、低带宽终端）时用行式 REPL。
    # ``--simple`` 强制行式，``--tui`` 强制全屏。带位置参数就是"启动时先跑一个任务"。
    if not args.mode_explicit:
        if sys.stdin.isatty() and not args.simple:
            args.tui = True
        else:
            args.repl = True
    elif args.simple:
        # --simple 显式要求行式 REPL，映射到同一个交互分支。
        args.repl = True
    if args.mode == "rpc":
        if args.print_mode:
            raise CliError("--mode rpc 与 -p/--print 互斥：RPC 是长驻进程，不由命令行给提示")
        if args.messages or args.file_args:
            raise CliError("--mode rpc 不接受位置参数与 @file：提示要通过 prompt 命令从 stdin 发送")

    # 到这里才加载装配链路：``--version``、``--help`` 与参数错误都在上面结束，
    # 不必为打印一行版本号导入模型、工具、终端渲染与 HTTP 服务。
    import_started = time.perf_counter()
    from braid_ai import FakeClock, SystemClock
    from braid_coding_agent.assembly import AssemblyOptions, Channels, SessionAssembler
    from braid_coding_agent.config import (
        ConfigError,
        create_models,
        load_config,
        merge_mcp_permissions,
        replace_permission,
        replace_sandbox,
    )
    from braid_coding_agent.credentials import Credentials
    from braid_coding_agent.discovery import merge_cached, refresh_catalog
    from braid_coding_agent.extensions import ExtensionLoadError, ExtensionRunner
    from braid_coding_agent.lsp import LspManager
    from braid_coding_agent.memory import MemoryOptions, resolve_project_root
    from braid_coding_agent.modes import PrintModeOptions, run_print_mode
    from braid_coding_agent.modes.repl import (
        PromptToolkitInput,
        Repl,
        ReplOptions,
        StdinInput,
    )
    from braid_coding_agent.permissions.store import (
        PermissionStore,
        PermissionStoreError,
    )
    from braid_coding_agent.prompt import InstructionFileError, ProjectContext
    from braid_coding_agent.render.stream import RenderStyle, StreamRenderer
    from braid_coding_agent.sandbox import SandboxUnavailableError, build_sandbox_operations
    from braid_coding_agent.session import SessionLockedError, SessionManager
    from braid_coding_agent.skills.loader import SkillsLoader
    from braid_coding_agent.startup.project import ProjectCache
    from braid_coding_agent.startup.scheduler import BackgroundScheduler, TaskPriority
    from braid_coding_agent.subagents.definitions import BUILTIN_SPECS, load_definitions
    from braid_coding_agent.tools import BUILTIN_TOOL_NAMES

    monitor.metric("import_ms", (time.perf_counter() - import_started) * 1000.0)
    cwd = os.path.abspath(args.cwd) if args.cwd else os.getcwd()

    # ---- 配置：内置默认值 + 全局 + 项目 + --config + 环境变量，在这里一次定稿。
    # 配置写错在装配之前停下：一条写错的 base_url 不该等到第一次提问才变成 404。
    # --trust-project 既是本次运行的信任，也写入项目信任记录；写不进去时只在
    # stderr 说明，本次仍按显式信任运行。
    if args.trust_project:
        try:
            PermissionStore(agent_dir=_agent_dir(), cwd=cwd).remember_project()
        except PermissionStoreError as exc:
            print(f"{APP_NAME}: 无法写入项目信任记录：{exc}", file=sys.stderr)
    config_started = time.perf_counter()
    try:
        config = load_config(
            agent_dir=_agent_dir(),
            cwd=cwd,
            extra_files=tuple(Path(value) for value in args.configs),
            trust_project=args.trust_project,
        )
    except ConfigError as exc:
        raise CliError(str(exc)) from exc
    monitor.metric("config_load_ms", (time.perf_counter() - config_started) * 1000.0)
    monitor.mark("config_loaded", detail=f"{len(config.sources)} 层配置")
    credentials = Credentials(config)

    # ---- 可观测性：配置 + CLI 覆盖，一次定稿。日志走 stderr，不动协议通道。
    observability_settings = _observability_settings(config.observability, args)
    secret_values = _collect_secret_values(config)
    span_exporter = _build_span_exporter(observability_settings, agent_dir=_agent_dir())

    # ---- 端点刷新：缓存是离线数据，启动时先并进来；--refresh-models 才联网。
    # 摘要写 stderr：stdout 是协议通道（JSON / RPC 模式）。
    config = merge_cached(config, agent_dir=_agent_dir())
    if args.refresh_models:
        config, report = await refresh_catalog(
            config, agent_dir=_agent_dir(), credentials=credentials
        )
        for line in report.lines():
            print(line, file=sys.stderr)

    # ---- 自动重试：默认开启，配置与命令行参数在这里一次定稿。
    # 装配器把同一个策略对象发给每个会话，/clear 与 new_session 也复用它。
    retry_policy = _resolve_retry_policy(args, config.retry)

    # ---- 权限：规则来自配置，运行模式可由命令行覆盖。批准通道在模式对象构造
    # 之后绑定，所以这里留一个分派点：装配器每次造的引擎都读它，
    # /clear 与 new_session 换会话时不会把通道一起换掉。print / json 没有交互
    # 通道，ask 在这两种模式下按拒绝处理。
    permission_settings = replace_permission(config.permission, mode=args.permission_mode)
    channels = Channels()

    # ---- 沙箱：权限回答「要不要问用户」，沙箱回答「放行之后最多能做到什么」。
    # 请求了内核沙箱而后端不可用时直接失败：静默退回无沙箱执行会让用户以为自己在
    # 笼子里。network-only 不需要后端，只需要出口代理。
    sandbox_mode = _sandbox_mode_for(
        permission_settings.mode,
        permission_settings.restriction,
        args.sandbox,
        config.sandbox.mode,
    )
    sandbox_settings = replace_sandbox(
        config.sandbox,
        mode=sandbox_mode,
        allow_domains=tuple(args.sandbox_allow_domains) if args.sandbox_allow_domains else None,
    )
    try:
        sandbox_operations = await build_sandbox_operations(
            sandbox_settings,
            workspace=cwd,
            model_hosts=_provider_hosts(config),
            lazy=permission_settings.mode == "full",
        )
    except SandboxUnavailableError as exc:
        raise CliError(exc.message()) from exc
    sandbox_sessions: list[SandboxOperations] = []
    if sandbox_operations is not None:
        info = sandbox_operations.info
        # 生效的边界与被削弱的边界都写在 stderr：stdout 是协议通道，但"你现在其实
        # 没有文件边界"这种话必须让人看到。非交互运行把 stderr 留给诊断，
        # 沙箱状态由工具结果与 ``/sandbox`` 提供。
        if info.mode != "off" and sys.stderr.isatty():
            print(f"{APP_NAME}: 沙箱 {info.summary()}", file=sys.stderr)
            if info.note is not None:
                print(f"{APP_NAME}: 注意：{info.note}", file=sys.stderr)

    # ---- 检查点：每个会话一个影子仓库（``<session_dir>/<id>/snapshots``）。
    # 没有 git 就没有影子仓库，这时明确说一句并关掉：静默失败会让 /undo 变成
    # 一条永远没有效果的命令。内存会话（--no-session）没有会话目录，同样不启用。
    checkpointing = config.checkpoint.enabled and not args.no_checkpoint
    if checkpointing and shutil.which("git") is None:
        print(
            f"{APP_NAME}: 检查点不可用（找不到 git）；/undo 与 /redo 本次不可用",
            file=sys.stderr,
        )
        checkpointing = False

    # ---- 语言服务器：进程内共享一份，按扩展名路由、按根复用、第一次用到才启动。
    # 没有配置 ``lsp`` 时它什么也不做，``lsp`` 工具也不会出现。
    lsp_manager = LspManager(config.lsp, cwd=cwd)

    # ---- 恢复的会话要先打开：它记录的模型是"这次该用哪个"的最后一条依据。
    # 顺序是 --model → 会话记录 → 配置默认 → faux：命令行最优先，会话记录压过配置默认，
    # 否则"配了个默认模型"会把每个恢复的旧会话悄悄换掉。
    resumed: SessionManager | None = None
    recorded_spec: str | None = None
    resume_path = args.session
    if args.continue_session:
        resume_path = _latest_session_path(args, cwd)
        # stdout 是协议通道（JSON / RPC）：续接了哪一份必须写在 stderr。
        print(f"{APP_NAME}: 续接会话 {resume_path}", file=sys.stderr)
    if resume_path is not None:
        try:
            resumed = SessionManager.open(resume_path)
        except SessionLockedError as exc:
            # 另一个进程正写着这份会话：并发追加会造出恢复不了的树。
            raise CliError(str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise CliError(f"无法打开会话 {resume_path}: {exc}") from exc
        recorded = resumed.build_context().model
        if recorded is not None:
            recorded_spec = f"{recorded.provider}/{recorded.model_id}"

    # 没有显式模型时，先看配置默认；再按凭证推断一家可用端点。只有两者都没有时才
    # 落 faux。faux 是测试入口，需要 --script；把已登录的真实端点放在它前面，裸跑
    # braid 才不会一启动就撞上「faux 需要脚本」的报错。
    # 给了 --script 就是明确要用 faux 做确定性测试，跳过凭证推断，保留 faux 兜底。
    inferred_spec = (
        None
        if config.default_model is not None or args.script is not None
        else infer_model_spec(config, credentials)
    )
    spec = args.model or recorded_spec or config.default_model or inferred_spec or "faux/faux-1"
    # faux 走固定时钟：会话头与消息时间戳可复现。
    faux_clock = FakeClock(now=1760000000000, monotonic=0)
    clock: Clock = (
        faux_clock if args.script is not None or spec.startswith("faux/") else SystemClock()
    )
    models = create_models(config, clock=clock, auth=credentials.resolver())
    if args.script is not None:
        models.set_provider(_faux_provider(args.script, faux_clock))

    if args.script is None and _names_faux(spec, args.provider):
        raise CliError(
            "faux 模型需要 --script 提供响应脚本；真实端点请用 --model <provider>/<模型>"
            f"（当前目录: {_model_specs(models)}）"
        )
    agent_model = _select_model(models, spec, args.provider)
    if agent_model.provider != "faux" and args.script is not None:
        raise CliError(
            f"--script 只对 faux/* 模型有效，收到了 {agent_model.provider}/{agent_model.id}"
        )
    # 启动参数只保存 --effort。配置文件与模型默认档位由 AgentSession 按当前模型
    # 动态解析，切换模型后才能读到新模型自己的 effort 条目。会话里的 /effort
    # 记录由 AgentSession 在恢复时压过这里。
    effort: EffortSelection = args.effort if args.effort is not None else "auto"

    # ---- MCP 服务器：信任确认与缓存目录先完成，连接交给后台调度。
    # 从这里往后所有路径都在 try/finally 里：装配中途的配置错误也要把子进程收掉，
    # 否则一个写错的 --tools 会留下一个没人管的 MCP 服务端。
    subagent_runtime: SubagentRuntime | None = None
    scheduler: BackgroundScheduler | None = None
    background_waiters: list[asyncio.Task[None]] = []
    # 交互画面把 MCP 连接放到首帧之后；批量与服务模式在第一次提问或请求之前接好。
    # 全屏 TUI 的首帧之后才启动后台任务。行式 REPL 只有在真实终端里这样安排：
    # stdin 是管道时没有"用户等待首帧"这回事，脚本化的下一条命令必须看到已就绪的
    # MCP 与子代理目录，所以在处理第一条命令之前同步完成同一批初始化。
    defer_background = bool(args.tui or (args.repl and sys.stdin.isatty()))
    from braid_coding_agent.startup.diagnostics import RuntimeDiagnostics

    background_diagnostics = RuntimeDiagnostics()
    mcp_runtime = await _connect_mcp(args, cwd, config.mcp, monitor=monitor, defer=defer_background)
    if mcp_runtime is not None:
        permission_settings = merge_mcp_permissions(
            permission_settings, mcp_runtime.permission_rules()
        )
    monitor.mark("security_ready")
    monitor.set_phase("first_render")
    try:
        # ---- 工具白名单（内建工具 + MCP 工具）。只校验名字，工具实例在
        # ``build_session`` 里按会话重建：``bash`` 的完整输出目录与计划 store 属于会话。
        mcp_names = set(mcp_runtime.tool_names()) if mcp_runtime is not None else set[str]()
        wanted = (
            None
            if args.tools is None
            else {name.strip() for name in args.tools.split(",") if name.strip()}
        )
        # ``--tools`` 点名 MCP 工具属于任务明确要求：缓存缺失时无法只靠元信息校验，
        # 这一种情况在首次界面之前把服务器连上。没有点名 MCP 工具的运行照常走后台。
        if (
            wanted is not None
            and mcp_runtime is not None
            and any(
                name.startswith("mcp__") or name.startswith("mcp_")
                for name in wanted - set(BUILTIN_TOOL_NAMES)
            )
            and not (wanted - set(BUILTIN_TOOL_NAMES)).issubset(mcp_names)
        ):
            await mcp_runtime.connect()
            mcp_names = set(mcp_runtime.tool_names())
            for status in mcp_runtime.statuses():
                if status.error is not None:
                    print(
                        f"{APP_NAME}: MCP 服务器 {status.name} 连接失败：{status.error}",
                        file=sys.stderr,
                    )
            monitor.mark("mcp_tools_required", detail="--tools 点名了 MCP 工具")
        # 子代理定义里的工具名要含本次运行接上的 MCP 工具，因此可用工具集在缓存
        # 目录装好之后就确定。交互模式先装内置三份，全局与项目定义交给后台扫描；
        # 批量模式在第一次提问之前扫完，脚本里按名字派出的子代理不会缺席。
        known_tools = (*BUILTIN_TOOL_NAMES, *sorted(mcp_names))
        agent_specs: Sequence[SubagentSpec]
        definition_diagnostics: tuple[DefinitionDiagnostic, ...]
        if defer_background:
            agent_specs = BUILTIN_SPECS
            definition_diagnostics = ()
        else:
            agent_scan = load_definitions(agent_dir=_agent_dir(), cwd=cwd, known_tools=known_tools)
            agent_specs = agent_scan.specs
            definition_diagnostics = agent_scan.diagnostics
            # RPC 客户端的 stderr 属于进程诊断通道，协议里已经有 get_agents 的
            # definitionDiagnostics；只有人在终端里直接跑 RPC 时才往 stderr 打提示。
            if args.mode != "rpc" or sys.stderr.isatty():
                for diagnostic in definition_diagnostics:
                    print(
                        f"[agents] {diagnostic.kind}: {diagnostic.message} ({diagnostic.path})",
                        file=sys.stderr,
                    )
        if wanted is not None:
            known = set(BUILTIN_TOOL_NAMES) | mcp_names
            unknown = wanted - known
            if unknown:
                raise CliError(
                    f"未知工具: {', '.join(sorted(unknown))}（可用: {', '.join(sorted(known))}）"
                )
            selected = tuple(name for name in BUILTIN_TOOL_NAMES if name in wanted)
            if mcp_runtime is not None:
                mcp_runtime.set_tool_filter(wanted)
        else:
            selected = BUILTIN_TOOL_NAMES

        # ---- 项目规则：自动发现的 AGENTS.md 家族 + 配置里的 instructions。
        # ProjectContext 保存加载参数，每次 prompt 之前重读磁盘并比较原文哈希；
        # 变化时由既有的提示词分节差分写出 project_context 补丁。
        try:
            project_context = ProjectContext(
                cwd=cwd,
                agent_dir=_agent_dir(),
                instructions=config.instructions,
                project_files=not args.no_context_files,
                extra_instructions=not args.no_instructions,
                clock=clock,
            )
        except InstructionFileError as exc:
            raise CliError(str(exc)) from exc
        context_files = project_context.files
        appended = [_prompt_input(value) for value in args.append_system_prompt]
        append_prompt = "\n\n".join(text for text in appended if text.strip())

        # ---- Core Memory：项目根按 Git 或项目清单向上解析，仓库子目录与仓库根共用
        # 同一份项目记忆。--no-memory 完全不装配，会话与工具照常工作。
        memory_root = resolve_project_root(cwd)
        memory_options = (
            None
            if args.no_memory
            else MemoryOptions(
                enabled=config.memory.enabled,
                agent_dir=Path(_agent_dir()),
                project_root=memory_root,
                project_dir=memory_root / ".braid" / "memory",
                max_injected_chars=config.memory.max_injected_chars,
                baseline_limit=config.memory.baseline_limit,
                retrieval_limit=config.memory.retrieval_limit,
                baseline_importance=config.memory.baseline_importance,
                settings=config.memory,
            )
        )

        # ---- Skills：三类目录的清单进提示词，正文按需加载。
        # 扫描参数做成一个可刷新对象，与 ProjectContext 同样在每次 prompt 前按哈希比对；
        # 同名冲突与坏 frontmatter 的诊断经 stderr 报出，用户能看出某个技能为何没生效。
        skills_loader = SkillsLoader(
            cwd=cwd,
            agent_dir=_agent_dir(),
            known_tools=list(BUILTIN_TOOL_NAMES) + list(mcp_names),
            monitor=monitor,
        )
        monitor.mark("skills_metadata_ready", detail=f"{len(skills_loader.documents)} 个技能")
        for diagnostic in skills_loader.diagnostics:
            print(
                f"[skills] {diagnostic.kind}: {diagnostic.message} ({diagnostic.path})",
                file=sys.stderr,
            )

        # ---- 扩展：装载期失败直接退出（配置错了就该停下），运行期失败由会话隔离。
        # MCP 运行时也是一个扩展（见 mcp/runtime.py），排在文件扩展之前：它的工具名带
        # mcp__ 前缀，重名的机会只来自另一个 MCP 服务器。
        extension_runner: ExtensionRunner | None = None
        if args.extensions or mcp_runtime is not None:
            runner = ExtensionRunner()
            unsubscribe_load_errors = runner.on_error(_print_extension_error)
            try:
                if mcp_runtime is not None:
                    await runner.load(mcp_runtime)
                for path in args.extensions:
                    try:
                        await runner.load_module(path)
                    except ExtensionLoadError as exc:
                        raise CliError(str(exc)) from exc
            finally:
                unsubscribe_load_errors()
            extension_runner = runner

        # ---- 装配：终端里的四种通道与 HTTP 服务共用同一个装配器。
        # SessionAssembler 拥有工具、权限、提示词与子代理运行时；这里只把"这一次
        # 进程用哪些参数"交给它，之后 /clear、new_session 与子代理派生都复用它。
        assembler = SessionAssembler(
            AssemblyOptions(
                cwd=cwd,
                agent_dir=str(_agent_dir()),
                config=config,
                models=models,
                model=agent_model,
                effort=effort,
                clock=clock,
                retry_policy=retry_policy,
                permission=permission_settings,
                sandbox=sandbox_operations,
                checkpointing=checkpointing,
                project_context=project_context,
                context_files=context_files,
                skills=skills_loader,
                extensions=extension_runner,
                lsp=lsp_manager,
                tools=selected,
                keep_tool_output=args.keep_tool_output,
                max_tokens=args.max_tokens,
                max_turns=args.max_turns,
                append_prompt=append_prompt,
                credentials=credentials,
                subagents=agent_specs,
                known_tools=known_tools,
                definition_diagnostics=definition_diagnostics,
                channels=channels,
                sandbox_sessions=sandbox_sessions,
                observability=observability_settings,
                span_exporter=span_exporter,
                secret_values=secret_values,
                memory=memory_options,
            )
        )
        build_session = assembler.build
        subagent_runtime = assembler.subagents

        # ---- 后台初始化：先是必需的安全与配置，之后才轮到可延后的能力。
        # 只有交互画面需要这条路径：任务在首帧画完之后才提交，MCP 连接、子代理
        # 目录与项目信息并发执行，慢服务器不会挡住输入框。批量与服务模式已经在
        # 第一次提问或请求之前完成了同一批初始化。
        background_launcher: Callable[[], None] | None = None
        if defer_background:
            scheduler = BackgroundScheduler(
                monitor=monitor,
                on_failure=lambda task: background_diagnostics.emit(
                    f"{APP_NAME}: 后台任务 {task.name} 未完成（{task.state}）：{task.error}",
                    role="err",
                ),
            )
            await scheduler.start()
            background_started = False
            project_cache = ProjectCache(_agent_dir())

            async def connect_one_mcp(name: str) -> None:
                assert mcp_runtime is not None
                status = await mcp_runtime.connect_server(name)
                if status.error is not None:
                    background_diagnostics.emit(
                        f"{APP_NAME}: MCP 服务器 {name} 连接失败：{status.error}",
                        role="err",
                    )

            async def reload_subagents() -> None:
                scan = await asyncio.to_thread(subagent_runtime.reload)
                for diagnostic in scan.diagnostics:
                    background_diagnostics.emit(
                        f"[agents] {diagnostic.kind}: {diagnostic.message} ({diagnostic.path})",
                        role="err" if diagnostic.kind == "skipped" else "warn",
                    )

            async def scan_project() -> None:
                info = await project_cache.scan(cwd)
                monitor.mark(
                    "project_ready",
                    detail=f"{info.kind} · {info.git_branch or '没有 Git 仓库'}",
                )

            async def mark_background_ready() -> None:
                await scheduler.wait_idle()
                monitor.set_phase("on_demand")
                monitor.mark("background_ready")

            def launch_background() -> None:
                nonlocal background_started
                if background_started:
                    return
                background_started = True
                monitor.set_phase("background")
                monitor.mark("background_started")
                if mcp_runtime is not None:
                    for connection in mcp_runtime.connections:
                        if not connection.config.enabled:
                            continue
                        scheduler.submit(
                            f"mcp.{connection.name}",
                            lambda name=connection.name: connect_one_mcp(name),
                            priority=TaskPriority.EAGER,
                            # 连接超时由每个服务器自己的 connect_timeout_s 负责，
                            # 调度器再套一层会把配置得更长的超时截短。
                            timeout_s=None,
                        )
                scheduler.submit(
                    "subagents.metadata",
                    reload_subagents,
                    priority=TaskPriority.EAGER,
                )
                scheduler.submit(
                    "project.info",
                    scan_project,
                    priority=TaskPriority.NORMAL,
                )
                background_waiters.append(asyncio.create_task(mark_background_ready()))

            background_launcher = launch_background

        # ---- HTTP 服务：会话按需创建，不在启动时先建一个。
        if args.serve:
            return await _run_serve(
                assembler=assembler,
                models=models,
                mcp=mcp_runtime,
                cwd=cwd,
                clock=clock,
                args=args,
            )

        # ---- 会话：--session 恢复（上面已经打开）；--no-session 内存；默认按 cwd
        # 编码目录新建。clock 与 Agent 同源：faux 模式下 header 时间戳也可复现。
        if resumed is not None:
            manager = resumed
        elif args.no_session:
            manager = SessionManager.in_memory(cwd, clock=clock)
        else:
            manager = SessionManager.create(cwd, args.session_dir, clock=clock)

        # TUI、REPL 与 RPC 的会话活得更久，需要 compact 与自动压缩；print 模式
        # 一次性往返用不上，故不启用。
        session = build_session(manager, compaction=session_uses_compaction(args))
        monitor.mark("session_created")

        # 显式给了 --model 时把选择写进会话：恢复旧会话意味着它的 model_change 条目
        # 可能指着另一个模型，只改内存里的 Agent 会让"这次用的哪个模型"在进程退出后消失。
        # 没给 --model 时配置默认值不覆盖会话记录的选择。
        if args.model is not None:
            await session.set_model(agent_model.provider, agent_model.id)

        # ---- RPC：长驻进程，stdin 是命令通道，不能走下面的"管道内容前置"。
        if args.mode == "rpc":

            async def new_session(current: AgentSession, parent: str | None) -> AgentSession:
                return assembler.new_session(current, parent)

            def bind_approval(handler: ApprovalHandler) -> None:
                channels.approval = handler

            def bind_question(handler: QuestionHandler) -> None:
                channels.question = handler

            return await _run_rpc(
                session=session,
                new_session=new_session,
                bind_approval=bind_approval,
                bind_question=bind_question,
                mcp=mcp_runtime,
                subagents=subagent_runtime,
                monitor=monitor,
                scheduler=scheduler,
            )

        # ---- 全屏 TUI：历史区 + 思考/工具小卡 + 状态栏 + 底部输入框。
        # 需要真实终端（管道已在参数校验处拒绝）。与行式 REPL 共用同一个会话装配。
        if args.tui:
            from braid_coding_agent.modes.tui import Tui, TuiOptions

            color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
            theme = resolve_theme(args.theme)
            options = TuiOptions(theme=theme, color=color)

            tui = Tui(
                session=session,
                # 与行式 REPL 同一契约：给一个会话树，还一个装配好的会话。
                build_session=lambda target: build_session(target, compaction=True),
                models=models,
                options=options,
                clock=clock,
                mcp=mcp_runtime,
                subagents=subagent_runtime,
                monitor=monitor,
                scheduler=scheduler,
                on_ready=background_launcher,
                statusline_fields=config.statusline.fields,
            )
            if scheduler is not None:
                background_diagnostics.bind(tui.notify)
            # 全屏界面提供审批与提问通道：浮层里裁决，失败关闭的默认值不再生效。
            channels.approval = tui.request_approval
            channels.question = tui.request_question
            file_text, _ = _load_file_args(args.file_args, cwd)
            parts = [part for part in (file_text, *args.messages) if part]
            return await tui.run("\n\n".join(parts) if parts else None)

        # ---- 行式 REPL：与 -p / --repl 之外的模式互斥，且这里不能碰 stdin 的
        # "管道内容前置"逻辑——stdin 是 REPL 的输入源，读走一行就少一行。
        if args.repl:
            color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
            theme = resolve_theme(args.theme)
            style = RenderStyle(width=_terminal_width(), color=color, theme=theme)
            renderer = StreamRenderer(style=style, live=style.color)
            repl_input: ReplInput
            if sys.stdin.isatty():
                # 补全候选由 Repl 在构造时绑定：内建命令、扩展命令与技能要在同一处
                # 聚合，而技能清单随会话刷新，静态列表跟不上。
                repl_input = PromptToolkitInput(history_path=_history_path())
            else:
                repl_input = StdinInput(sys.stdin, renderer)
            repl = Repl(
                session=session,
                build_session=lambda target: build_session(target, compaction=True),
                models=models,
                input=repl_input,
                renderer=renderer,
                options=ReplOptions(width=style.width, color=style.color, theme=theme),
                clock=clock,
                mcp=mcp_runtime,
                subagents=subagent_runtime,
                monitor=monitor,
                scheduler=scheduler,
                on_ready=background_launcher,
                statusline_fields=config.statusline.fields,
            )
            channels.approval = repl.request_approval
            channels.question = repl.request_question
            file_text, _ = _load_file_args(args.file_args, cwd)
            parts = [part for part in (file_text, *args.messages) if part]
            return await repl.run("\n\n".join(parts) if parts else None)

        # ---- SIGINT：第一次取消当前 run（退出码 130）；第二次强制退出。
        # abort 任务保存在列表里：asyncio 只持弱引用，无人引用的任务可能被 GC。
        loop = asyncio.get_running_loop()
        interrupted = [0]
        abort_task: list[asyncio.Task[None]] = []

        def on_sigint() -> None:
            interrupted[0] += 1
            if interrupted[0] >= 2:
                os._exit(SIGINT_EXIT_CODE)
            abort_task.append(loop.create_task(session.abort()))

        loop.add_signal_handler(signal.SIGINT, on_sigint)

        # ---- 提示组装：stdin 前置、@file 拼接、位置参数按序
        initial: str | None = None
        images: list[ImageContent] = []
        file_text, file_images = _load_file_args(args.file_args, cwd)
        images.extend(file_images)
        stdin_text = _stdin_text()
        prompts = list(args.messages)
        head_parts = [part for part in (stdin_text, file_text) if part]
        if prompts:
            initial = "\n\n".join([*head_parts, prompts[0]]) if head_parts else prompts[0]
            prompts = prompts[1:]
        elif head_parts:
            initial = "\n\n".join(head_parts)

        if initial is None and not prompts:
            print(
                '没有提供提示。用法: python -m braid_coding_agent.cli -p "问题" [选项]',
                file=sys.stderr,
            )
            await session.dispose()
            return 1

        try:
            options = PrintModeOptions(
                mode=args.mode, messages=prompts, initial_message=initial, initial_images=images
            )
            monitor.mark("print_ready")
            exit_code = await run_print_mode(session, options)
            if interrupted[0]:
                exit_code = SIGINT_EXIT_CODE
            return exit_code
        finally:
            loop.remove_signal_handler(signal.SIGINT)
    finally:
        if scheduler is not None:
            await scheduler.shutdown()
        for waiter in background_waiters:
            if not waiter.done():
                waiter.cancel()
        if background_waiters:
            await asyncio.gather(*background_waiters, return_exceptions=True)
        if subagent_runtime is not None:
            # 后台子代理要写自己的会话文件与工作树；进程退出前等齐它们，
            # 顺序排在关沙箱与关 MCP 之前，否则它们手里的资源会先被收走。
            await subagent_runtime.wait_background()
        # 语言服务器是子进程：先关它，再关沙箱代理与 MCP 服务端。
        await lsp_manager.close()
        if mcp_runtime is not None:
            await mcp_runtime.close()
        for session_sandbox in sandbox_sessions:
            await session_sandbox.close()
        if sandbox_operations is not None:
            # 代理端口随进程结束一起收；显式关掉是为了让测试不必等事件循环退出。
            await sandbox_operations.close()


def main(argv: Sequence[str] | None = None) -> int:
    """进程入口：CLI 错误打印 stderr 返回 1；Ctrl+C 返回 130；管道断开返回 141。"""
    values = list(sys.argv[1:]) if argv is None else list(argv)

    async def guarded() -> int:
        try:
            return await run_cli(values)
        except CliError as exc:
            print(f"{APP_NAME}: {exc}", file=sys.stderr)
            return 1
        except BrokenPipeError:
            silence_broken_pipe(sys.stdout)
            return BROKEN_PIPE_EXIT_CODE
        except KeyboardInterrupt:
            return SIGINT_EXIT_CODE

    try:
        return asyncio.run(guarded())
    except BrokenPipeError:
        # 事件循环收尾时的刷写也可能撞上已经关闭的管道。
        silence_broken_pipe(sys.stdout)
        return BROKEN_PIPE_EXIT_CODE
    except KeyboardInterrupt:
        return SIGINT_EXIT_CODE


if __name__ == "__main__":
    sys.exit(main())
