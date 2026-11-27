"""braid 命令行入口：交互会话、print、JSON、RPC 与 HTTP 服务。

```text
braid                            开启交互会话
braid "任务"                     开启交互会话，启动时先执行任务
braid -p ["任务"]                非交互式单发（不给任务时从 stdin 读取）
braid serve [options]            启动 HTTP 服务（默认 127.0.0.1:4096）
braid models [--refresh]         列出模型目录、价格与凭证来源
braid auth status|login|logout   管理系统钥匙串里的 API Key
braid mcp status|login|logout    管理 MCP 服务器与远程服务器的 OAuth 令牌
braid doctor                     检查安装、配置、凭证、沙箱后端与终端能力
braid upgrade [--check]          检查（并询问后执行）版本升级
braid config path|init|migrate   查看、创建与迁移配置文件
braid [options] [--] [@files...] [message...]
  -p, --print                  非交互式单发：处理完提示就退出
  --repl                       行式交互 REPL（显式指定）
  --tui                        全屏 TUI：历史区 + 思考/工具卡 + 底部输入框
  --simple                     强制行式 REPL（即使有真实终端）
  --mode text|json|rpc         输出模式（text 默认；json 输出事件流；rpc 长驻协议）
  --model provider/model       模型（"provider/id" 或裸 id）
  --provider NAME              提供商（与 --model 裸 id 搭配）
  --thinking LEVEL             思考级别：off/minimal/low/medium/high/xhigh/max
  --max-tokens N               单次回答的输出 token 上限（默认取模型目录值）
  --no-retry                   关闭自动重试（默认开启，最多 3 次）
  --max-retries N              自动重试次数上限（默认 3，0 等于关闭）
  --config PATH                额外配置文件（可重复，后者覆盖前者）
  --session PATH               恢复指定会话文件
  --no-session                 不落盘（内存会话）
  --session-dir DIR            会话目录（默认 ~/.braid/sessions/--cwd编码--）
  --tools LIST                 逗号分隔的工具白名单（默认全部内建工具）
  --permission-mode MODE       运行模式：read-only/plan/accept-edits/full（默认取配置）
  --sandbox MODE               沙箱：off/network-only/workspace-write/read-only（默认取配置）
  --sandbox-allow-domain HOST  额外放行的出站域名（可重复；模型 API 域名自动放行）
  --no-checkpoint              不记录文件快照（/undo、/redo 与会话 diff 不可用）
  --extension PATH             加载一个扩展文件（Python，模块级 activate(api)），可重复
  --mcp NAME                   只启用指定的 MCP 服务器（配置文件里定义），可重复
  --no-mcp                     不连接任何 MCP 服务器
  --trust-mcp                  信任全部 MCP 服务器，跳过首次连接的风险确认
  --trust-project              信任当前项目的权限配置（写入项目信任记录）
  --refresh-models             拉取 discover 端点的最新模型清单并写入缓存
  --theme auto|light|dark  界面主题（默认 auto：按终端背景探测；NO_COLOR 或非 TTY 输出纯文本）
  --log-format text|json       结构化日志格式（默认 text；日志走 stderr）
  --log-level LEVEL            日志级别 DEBUG/INFO/WARNING/ERROR/CRITICAL（默认 WARNING）
  --cwd PATH                   工作目录（工具与 @file 的基准）
  --no-context-files           不加载 AGENTS.md / CLAUDE.md
  --append-system-prompt TEXT  追加系统提示词（存在的文件读正文），可重复
  --script PATH                testing-only：faux 响应脚本（非 faux 模型报错）
```

## 参数解析为什么不用 argparse

手写单遍扫描，有三条 argparse 给不了的行为：

- ``-p`` 后面的位置参数直接吞作提示（``-p "hello"`` 一条搞定）；
- ``--`` 之后全部按位置参数处理，支持以 ``-`` 开头的提示文本；
- ``@`` 前缀收集文件参数，其余按提示。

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
内置默认值 → ~/.braid/config.toml → <cwd>/.braid/config.toml
           → --config PATH（可重复）→ 环境变量 → 命令行
```

合并由 :func:`braid_coding_agent.config.load_config` 一次完成，产物
:class:`~braid_coding_agent.config.AgentConfig` 在启动时构造一次，之后五种模式都读
同一个对象（``AgentSession.config``）。运行中不重读文件：中途改过的配置会让两个
回合的压缩阈值与重试次数互相矛盾，而用户看到的只是"回答突然变了"。

配置写错一律停在装配之前：未知字段、非法的数字、默认模型不在目录里，都会以退出码 1
和一条带文件路径与键名的消息结束。命令行参数与环境的完整说明见
:mod:`braid_coding_agent.config` 的模块文档。

## 安装面：doctor、upgrade 与 config

三个子命令都只做"检查或修改安装状态"，不发提示、不建会话：

```text
braid doctor            Python 版本、配置文件、凭证、沙箱后端、MCP 服务器与终端能力
braid upgrade           查索引最新版本，询问后执行 uv tool install；--check 只查
braid config            配置路径、默认模板与旧版本迁移
```

``doctor`` 不联网：它读配置文件、环境变量、钥匙串、``PATH``，再起一个最小
``/bin/true`` 探测沙箱后端。``upgrade`` 是唯一会访问包索引的命令，退出码 ``10``
表示"有新版但没装"，脚本据此区分"查不到"与"确实该升级"。配置文件的版本戳
（``config_version``）在读取时就地迁移，磁盘上的写回由 ``braid config migrate``
完成并留 ``.bak``。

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

设置来自 ``config.toml`` 的 ``[retry]`` 节（全局 → 项目，逐字段覆盖），命令行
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

``webfetch`` 抓一个 URL 并转成文本，``websearch`` 用 ``[web] search_provider`` 指定的
来源搜索。两者都受 ``[permission.domains]`` 约束，结果按 ``<untrusted-content>`` 包裹；
``webfetch`` 默认拒绝回环与私有网段（``[web] allow_private_hosts`` 可以打开）。
``[web] enabled = false`` 把两个工具一起关掉。

## 模型目录

目录由 :mod:`braid_coding_agent.config` 提供：内置 DeepSeek 与 OpenAI 两组已验证条目，
再叠加全局、项目与 ``--config`` 三处 ``config.toml`` 的同名字段。凭证按
"环境变量 → 系统钥匙串 → 配置里的静态值" 解析（见 :mod:`braid_coding_agent.credentials`），
``uv run --env-file .env`` 只是把环境变量那一层填上。

``--model`` 接受三种写法：``provider/id`` 直接定位；裸 id 搭配 ``--provider``；
裸 id 单独给出时在整份目录里查找，命中多家就报错而不是猜。错误消息列出全部可选模型。

``--thinking`` 没给时取配置里的 ``default_thinking``，再没有就是 ``off``；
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
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO, cast
from urllib.parse import urlsplit

from braid_ai import (
    FakeClock,
    FauxProvider,
    FauxProviderState,
    FauxResponse,
    Model,
    Models,
    RetryPolicy,
    SystemClock,
    faux_message,
    faux_thinking,
    faux_tool_call,
)
from braid_ai.types import (
    AssistantMessage,
    ImageContent,
    JsonValue,
    ModelThinkingLevel,
    StreamOptions,
    TextContent,
    ThinkingContent,
    ToolCall,
    TranscriptContext,
)
from braid_ai.utils.clock import Clock
from braid_coding_agent.assembly import AssemblyOptions, Channels, SessionAssembler
from braid_coding_agent.commands import CommandError
from braid_coding_agent.commands.auth import run as run_auth_command
from braid_coding_agent.commands.config import run as run_config_command
from braid_coding_agent.commands.doctor import run as run_doctor_command
from braid_coding_agent.commands.mcp import run as run_mcp_command
from braid_coding_agent.commands.models import run as run_models_command
from braid_coding_agent.commands.upgrade import run as run_upgrade_command
from braid_coding_agent.config import (
    AgentConfig,
    ConfigError,
    RetrySettings,
    create_models,
    load_config,
    replace_permission,
    replace_sandbox,
)
from braid_coding_agent.credentials import Credentials
from braid_coding_agent.discovery import merge_cached, refresh_catalog
from braid_coding_agent.extensions import ExtensionError, ExtensionLoadError, ExtensionRunner
from braid_coding_agent.lsp import LspManager
from braid_coding_agent.mcp import McpRuntime, load_mcp_config
from braid_coding_agent.mcp.config import McpServerConfig
from braid_coding_agent.mcp.trust import (
    is_trusted,
    load_trust,
    remember,
    risk_notice,
    save_trust,
)
from braid_coding_agent.modes import (
    NewSessionFn,
    PrintModeOptions,
    RpcServer,
    Stdout,
    run_print_mode,
)
from braid_coding_agent.modes.lifecycle import (
    BROKEN_PIPE_EXIT_CODE,
    exit_process,
    silence_broken_pipe,
)
from braid_coding_agent.modes.repl import (
    PromptToolkitInput,
    Repl,
    ReplInput,
    ReplOptions,
    StdinInput,
)
from braid_coding_agent.modes.repl_commands import SPECS
from braid_coding_agent.observability.exporter import (
    JsonFileSpanExporter,
    NoopSpanExporter,
    SpanExporter,
)
from braid_coding_agent.observability.settings import (
    LOG_FORMATS,
    LOG_LEVELS,
    ObservabilitySettings,
)
from braid_coding_agent.permissions.engine import (
    PERMISSION_MODES,
    ApprovalHandler,
    PermissionMode,
)
from braid_coding_agent.permissions.store import (
    PermissionStore,
    PermissionStoreError,
)
from braid_coding_agent.prompt import InstructionFileError, ProjectContext, strip_bom
from braid_coding_agent.questions import QuestionHandler
from braid_coding_agent.render.stream import RenderStyle, StreamRenderer
from braid_coding_agent.render.theme import THEME_NAMES, resolve_theme
from braid_coding_agent.sandbox import (
    SANDBOX_MODES,
    SandboxMode,
    SandboxUnavailableError,
    build_sandbox_operations,
)
from braid_coding_agent.server import ServerConfigError, ServerOptions, serve
from braid_coding_agent.session import AgentSession, SessionLockedError, SessionManager
from braid_coding_agent.session.discovery import list_sessions
from braid_coding_agent.session.manager import default_session_dir
from braid_coding_agent.skills.loader import SkillsLoader
from braid_coding_agent.subagents.definitions import DefinitionError, load_definitions
from braid_coding_agent.subagents.runtime import SubagentRuntime
from braid_coding_agent.tools import (
    BUILTIN_TOOL_NAMES,
    ENCODING_TOOL_NAMES,
    FORMAT_TOOL_NAMES,
    LSP_TOOL_NAMES,
    NETWORK_TOOL_NAMES,
    TASK_TOOL_NAMES,
    VERIFY_TOOL_NAMES,
)

APP_NAME = "braid"
USAGE = f"""{APP_NAME} - 基于 Python 的 Agent Harness 客户端
  支持交互会话、非交互式单发、JSON 事件流与 RPC

启动:
  braid                    开启交互会话
  braid "任务"             开启交互会话，启动时先执行任务
  braid -p                 非交互式启动，任务从 stdin 读取
  braid -p "任务"          非交互式执行任务，输出后退出
  braid models             列出模型目录、价格与凭证来源
  braid serve              启动 HTTP 服务（默认 127.0.0.1:4096，OpenAPI 见 /openapi.json）
  braid auth status        查看每个 provider 的凭证来源（login / logout 见 braid auth -h）
  braid mcp status         查看 MCP 服务器的传输、信任与令牌（login / logout 见 braid mcp -h）
  braid doctor             检查本机安装：Python、配置、凭证、沙箱、MCP 与终端
  braid upgrade            检查最新版本，询问后升级（--check 只检查）
  braid config init        写一份带注释的默认配置模板（path / migrate 见 braid config -h）

用法:
  braid [options] [--] [@files...] [message...]

选项:
  -p, --print              非交互式单发：处理完提示后退出；不给提示时读 stdin
  --repl                   行式交互 REPL：连续对话 + slash 命令（/help 查看）
  --tui                    全屏 TUI：历史区 + 思考/工具卡 + 底部输入框（需真实终端）
  --simple                 强制行式 REPL（即使有真实终端）
  --mode text|json|rpc     显式输出模式：text 单发最终回答；json 输出事件流；
                           rpc 长驻，用 stdin/stdout 的 JSONL 协议驱动
  --model provider/model   模型；裸 id 在整份目录里查找，也可搭配 --provider
  --provider NAME          提供商名（配合裸模型 id）
  --thinking LEVEL         思考级别: off, minimal, low, medium, high, xhigh, max
  --max-tokens N           单次回答的输出 token 上限（默认取模型目录值）
  --max-turns N            单次 run 的回合上限（默认 200，超限以错误结束）
  --no-retry               关闭自动重试（默认开启，最多 3 次）
  --max-retries N          自动重试次数上限（默认 3，0 等于关闭）
  --config PATH            额外配置文件（可重复，按给出顺序后者覆盖前者）
  --session PATH           恢复指定会话文件并继续
  -c, --continue           续接当前目录最近活动的会话
  --no-session             不写会话文件
  --session-dir DIR        会话存储目录
  --tools LIST             逗号分隔的工具白名单（也可写 mcp__<服务器>__<工具>）
  --permission-mode MODE   运行模式: read-only, plan, accept-edits, full（默认取配置）
  --sandbox MODE           沙箱: off, network-only, workspace-write, read-only（默认取配置）
  --sandbox-allow-domain H 额外放行的出站域名（可重复；模型 API 域名自动放行）
  --keep-tool-output       保留全部完整命令输出（默认每会话留最近 20 个、7 天后清扫）
  --no-checkpoint          不记录文件快照（/undo、/redo 与会话 diff 不可用）
  --extension PATH         加载一个扩展文件（Python 模块，需定义 activate(api)），可重复
  --mcp NAME               只启用指定的 MCP 服务器（配置文件里定义），可重复
  --no-mcp                 不连接任何 MCP 服务器
  --trust-mcp              信任全部 MCP 服务器，跳过首次连接的风险确认
  --trust-project          信任当前项目的权限配置（写入项目信任记录）
  --refresh-models         拉取 discover 端点的最新模型清单并写入缓存
  --cwd PATH               工作目录（默认当前目录）
  --no-context-files       不加载 AGENTS.md / CLAUDE.md（别名 -nc、--no-project-context）
  --no-instructions        不加载配置里的 instructions 额外指令文件
  --append-system-prompt T 追加一段系统提示词；T 是已存在的文件时读它的正文，可重复
  --script PATH            testing-only: faux 响应脚本，只对 faux/* 模型有效
  --theme auto|light|dark  界面主题（默认 auto：按终端背景探测；NO_COLOR 或非 TTY 输出纯文本）
  --host ADDR               serve 监听地址（默认 127.0.0.1）
  --port N                 serve 监听端口（默认 4096，0 由系统分配）
  --token TOKEN            serve 的 Bearer Token（也可用 BRAID_SERVER_TOKEN）
  --cors-origin ORIGIN     允许的浏览器来源（可重复；* 表示任意来源）
  --help, -h               显示本帮助
  --version, -v            显示版本

示例:
  # 默认交互会话（管道 stdin 时逐行驱动）
  python -m braid_coding_agent.cli --model faux/faux-1 \\
      --script fixtures/scripts/hello.json --no-session

  # 开启会话时先执行一个任务，之后继续交互
  python -m braid_coding_agent.cli "你好" --model faux/faux-1 \\
      --script fixtures/scripts/hello.json --no-session

  # 离线（faux）单发
  python -m braid_coding_agent.cli -p "hello" --model faux/faux-1 \\
      --script fixtures/scripts/hello.json --no-session

  # 离线 JSON 事件流
  python -m braid_coding_agent.cli --mode json "hello" --model faux/faux-1 \\
      --script fixtures/scripts/hello.json --no-session

  # 真实端点（需要 DEEPSEEK_API_KEY，或先跑 braid auth login deepseek）
  python -m braid_coding_agent.cli -p "用一句话介绍会话树。" \\
      --model deepseek/deepseek-flash

  # 带扩展（扩展可以加工具、改提示词、拦工具调用）
  python -m braid_coding_agent.cli -p "现在几点？" --model deepseek/deepseek-flash \\
      --extension examples/extensions/clock_tool.py

  # 接 MCP 服务器（配置写在 ~/.braid/mcp.json 或 .braid/mcp.json）
  python -m braid_coding_agent.cli -p "用 add 算一下 3+4" --model deepseek/deepseek-flash \\
      --mcp fake

  # 交互式 REPL（离线 faux；stdin 是管道时逐行驱动）
  python -m braid_coding_agent.cli --repl --model faux/faux-1 \\
      --script fixtures/scripts/repl.json

  # 沙箱（写入限工作区、网络按代理策略）
  python -m braid_coding_agent.cli -p "跑一下测试" --model deepseek/deepseek-flash \\
      --sandbox workspace-write --sandbox-allow-domain pypi.org

  # 只做出口过滤（内核沙箱不可用时的中间档）
  python -m braid_coding_agent.cli -p "curl 一下这个接口" --model deepseek/deepseek-flash \\
      --sandbox network-only

  # 交互式 REPL（真实端点）
  python -m braid_coding_agent.cli --repl --model deepseek/deepseek-flash

  # RPC（长驻；每条命令一行 JSON）
  printf '%s\\n' '{{"id":"1","type":"get_state"}}' | \\
      python -m braid_coding_agent.cli --mode rpc --model faux/faux-1 \\
      --script fixtures/scripts/hello.json --no-session

  # HTTP 服务（另开一个终端用 curl 或 SDK 访问；/openapi.json 是接口文档）
  python -m braid_coding_agent.cli serve --port 4096 --token local-dev \\
      --model deepseek/deepseek-flash
"""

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
    thinking: ModelThinkingLevel | None = None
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
    """单遍扫描：``-p`` 吞提示、``--`` 停解析、``@`` 收文件。"""
    args = CliArgs()
    values = list(argv)
    i = 0
    while i < len(values):
        arg = values[i]
        if arg == "--":
            for rest in values[i + 1 :]:
                if rest.startswith("@"):
                    args.file_args.append(rest[1:])
                else:
                    args.messages.append(rest)
            break
        if arg in ("-h", "--help"):
            args.help = True
        elif arg in ("-v", "--version"):
            args.version = True
        elif arg in ("-p", "--print"):
            args.print_mode = True
            args.mode_explicit = True
            nxt = values[i + 1] if i + 1 < len(values) else None
            if (
                nxt is not None
                and not nxt.startswith("@")
                and (not nxt.startswith("-") or nxt.startswith("---"))
            ):
                args.messages.append(nxt)
                i += 1
        elif arg == "--repl":
            args.repl = True
            args.mode_explicit = True
        elif arg == "--tui":
            args.tui = True
            args.mode_explicit = True
        elif arg == "--simple":
            args.simple = True
            args.mode_explicit = True
        elif arg == "--mode":
            args.mode_explicit = True
            mode = values[i + 1] if i + 1 < len(values) else None
            if mode is None or mode.startswith("-"):
                args.error("--mode requires text, json or rpc")
            elif mode not in ("text", "json", "rpc"):
                args.error(f'Invalid mode "{mode}". Valid values: text, json, rpc')
            else:
                args.mode = mode
                i += 1
        elif arg == "--host":
            if i + 1 >= len(values):
                args.error("--host requires an address")
            else:
                args.host = values[i + 1]
                args.serve_option_used = True
                i += 1
        elif arg == "--port":
            raw = values[i + 1] if i + 1 < len(values) else None
            if raw is None:
                args.error("--port requires a value")
            elif not raw.isdigit() or int(raw) > 65535:
                args.error(f'--port requires an integer between 0 and 65535 (got "{raw}")')
            else:
                args.port = int(raw)
                args.serve_option_used = True
                i += 1
        elif arg == "--token":
            if i + 1 >= len(values):
                args.error("--token requires a value")
            else:
                args.token = values[i + 1]
                args.serve_option_used = True
                i += 1
        elif arg == "--cors-origin":
            if i + 1 >= len(values):
                args.error("--cors-origin requires an origin")
            else:
                args.cors_origins.append(values[i + 1])
                args.serve_option_used = True
                i += 1
        elif arg == "--model":
            if i + 1 >= len(values):
                args.error("--model requires a value")
            else:
                args.model = values[i + 1]
                i += 1
        elif arg == "--provider":
            if i + 1 >= len(values):
                args.error("--provider requires a value")
            else:
                args.provider = values[i + 1]
                i += 1
        elif arg == "--thinking":
            level = values[i + 1] if i + 1 < len(values) else ""
            if level in THINKING_LEVELS:
                args.thinking = level  # type: ignore[assignment]
                i += 1
            else:
                args.error(
                    f'Invalid thinking level "{level}". Valid values: {", ".join(THINKING_LEVELS)}'
                )
        elif arg == "--max-tokens":
            raw = values[i + 1] if i + 1 < len(values) else None
            if raw is None:
                args.error("--max-tokens requires a value")
            elif not raw.isdigit() or int(raw) <= 0:
                args.error(f'--max-tokens requires a positive integer (got "{raw}")')
            else:
                args.max_tokens = int(raw)
                i += 1
        elif arg == "--max-turns":
            raw = values[i + 1] if i + 1 < len(values) else None
            if raw is None:
                args.error("--max-turns requires a value")
            elif not raw.isdigit() or int(raw) <= 0:
                args.error(f'--max-turns requires a positive integer (got "{raw}")')
            else:
                args.max_turns = int(raw)
                i += 1
        elif arg == "--no-retry":
            args.no_retry = True
        elif arg == "--max-retries":
            raw = values[i + 1] if i + 1 < len(values) else None
            if raw is None:
                args.error("--max-retries requires a value")
            elif not raw.isdigit():
                args.error(f'--max-retries requires a non-negative integer (got "{raw}")')
            else:
                args.max_retries = int(raw)
                i += 1
        elif arg == "--config":
            if i + 1 >= len(values):
                args.error("--config requires a path")
            else:
                args.configs.append(values[i + 1])
                i += 1
        elif arg == "--session":
            if i + 1 >= len(values):
                args.error("--session requires a value")
            else:
                args.session = values[i + 1]
                i += 1
        elif arg == "--no-session":
            args.no_session = True
        elif arg in ("-c", "--continue"):
            args.continue_session = True
        elif arg == "--session-dir":
            if i + 1 >= len(values):
                args.error("--session-dir requires a value")
            else:
                args.session_dir = values[i + 1]
                i += 1
        elif arg == "--tools":
            if i + 1 >= len(values):
                args.error("--tools requires a value")
            else:
                args.tools = values[i + 1]
                i += 1
        elif arg == "--permission-mode":
            name = values[i + 1] if i + 1 < len(values) else ""
            if name in PERMISSION_MODES:
                args.permission_mode = name  # type: ignore[assignment]
                i += 1
            else:
                args.error(
                    f'Invalid permission mode "{name}". Valid values: {", ".join(PERMISSION_MODES)}'
                )
        elif arg == "--sandbox":
            name = values[i + 1] if i + 1 < len(values) else ""
            if name in SANDBOX_MODES:
                args.sandbox = name  # type: ignore[assignment]
                i += 1
            else:
                args.error(
                    f'Invalid sandbox mode "{name}". Valid values: {", ".join(SANDBOX_MODES)}'
                )
        elif arg == "--sandbox-allow-domain":
            if i + 1 >= len(values):
                args.error("--sandbox-allow-domain requires a host")
            else:
                args.sandbox_allow_domains.append(values[i + 1])
                i += 1
        elif arg == "--keep-tool-output":
            args.keep_tool_output = True
        elif arg == "--no-checkpoint":
            args.no_checkpoint = True
        elif arg == "--extension":
            if i + 1 >= len(values):
                args.error("--extension requires a path")
            else:
                args.extensions.append(values[i + 1])
                i += 1
        elif arg == "--mcp":
            if i + 1 >= len(values):
                args.error("--mcp requires a server name")
            else:
                args.mcp.append(values[i + 1])
                i += 1
        elif arg == "--no-mcp":
            args.no_mcp = True
        elif arg == "--trust-mcp":
            args.trust_mcp = True
        elif arg == "--trust-project":
            args.trust_project = True
        elif arg == "--refresh-models":
            args.refresh_models = True
        elif arg == "--cwd":
            if i + 1 >= len(values):
                args.error("--cwd requires a value")
            else:
                args.cwd = values[i + 1]
                i += 1
        elif arg in ("--no-context-files", "-nc", "--no-project-context"):
            args.no_context_files = True
        elif arg == "--no-instructions":
            args.no_instructions = True
        elif arg == "--append-system-prompt":
            if i + 1 >= len(values):
                args.error("--append-system-prompt requires a value")
            else:
                args.append_system_prompt.append(values[i + 1])
                i += 1
        elif arg == "--script":
            if i + 1 >= len(values):
                args.error("--script requires a value")
            else:
                args.script = values[i + 1]
                i += 1
        elif arg == "--theme":
            name = values[i + 1] if i + 1 < len(values) else ""
            if name in THEME_NAMES:
                args.theme = name
                i += 1
            else:
                args.error(f'Invalid theme "{name}". Valid values: {", ".join(THEME_NAMES)}')
        elif arg == "--log-format":
            name = values[i + 1] if i + 1 < len(values) else ""
            if name in LOG_FORMATS:
                args.log_format = name
                i += 1
            else:
                args.error(f'Invalid --log-format "{name}". Valid values: {", ".join(LOG_FORMATS)}')
        elif arg == "--log-level":
            name = values[i + 1] if i + 1 < len(values) else ""
            if name.upper() in LOG_LEVELS:
                args.log_level = name.upper()
                i += 1
            else:
                args.error(f'Invalid --log-level "{name}". Valid values: {", ".join(LOG_LEVELS)}')
        elif arg.startswith("@"):
            args.file_args.append(arg[1:])
        elif arg.startswith("-"):
            args.error(f"Unknown option: {arg}")
        else:
            args.messages.append(arg)
        i += 1
    return args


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
SUBCOMMANDS = frozenset({"models", "auth", "mcp", "doctor", "upgrade", "config"})


async def _run_subcommand(argv: Sequence[str]) -> int:
    """跑一个子命令。``CommandError`` 翻成 ``CliError``，退出码约定只有一份。"""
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
    stdout = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        server = RpcServer(session=session, new_session=new_session, mcp=mcp, subagents=subagents)
        bind_approval(server.request_approval)
        bind_question(server.request_question)
        code = await server.run(
            _stdin_chunks(), _record_writer(stdout), flush=lambda: stdout.flush()
        )
    if code != 0:
        stdout.flush()
        exit_process(code)
    return code


async def _connect_mcp(args: CliArgs, cwd: str) -> McpRuntime | None:
    """读 MCP 配置并连接选中的服务器。没有服务器时返回 ``None``。

    配置错误写 stderr 后继续：一条写坏的条目不该让整个进程起不来。``--mcp`` 指名的
    服务器不存在则是用法错误——用户明确要的东西给不出来，退出比"少了一个工具"清楚。

    连接之前先过一道信任确认：MCP 服务器是外部进程，不经过操作系统沙箱。首次连接
    要么在终端里回答一次（记进 ``~/.braid/mcp_trust.json``），要么用
    ``--trust-mcp`` / 条目上的 ``"trusted": true`` 显式表达。无终端又不确认的服务器
    直接跳过——「悄悄启动一个不受保护的进程」不该是默认行为。

    连接失败同样只写 stderr：服务器状态记在运行时里，``/mcp`` 与 ``mcp_status``
    能看到原因，模型只是少了那批工具。
    """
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
    runtime = McpRuntime(
        approved,
        cwd=cwd,
        agent_dir=_agent_dir(),
        # 服务端一个进程多个会话共用这份运行时：一个会话结束不该关掉别人的工具。
        close_on_session_shutdown=not args.serve,
    )
    await runtime.connect()
    for status in runtime.statuses():
        if status.error is not None:
            print(f"{APP_NAME}: MCP 服务器 {status.name} 连接失败：{status.error}", file=sys.stderr)
    return runtime


def _mcp_trust_gate(
    servers: Sequence[McpServerConfig], *, trust_all: bool
) -> list[McpServerConfig]:
    """逐个确认 MCP 服务器的信任，返回允许连接的子集。

    :param trust_all: ``--trust-mcp``。一次命令行里的显式批准，只对本次运行有效；
        想跨进程记住就回答一次交互提问，或写进配置。
    """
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
        print(USAGE)
        return 0
    if args.version:
        from braid_coding_agent import __version__

        print(f"{APP_NAME} {__version__}")
        return 0
    for _, message in args.diagnostics:
        print(message, file=sys.stderr)
        return 1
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

    cwd = os.path.abspath(args.cwd) if args.cwd else os.getcwd()

    # ---- 子代理定义：坏文件在连 MCP、建会话之前就停下，错误里带完整路径。
    try:
        agent_definitions = load_definitions(
            agent_dir=_agent_dir(),
            cwd=cwd,
            known_tools=(
                *ENCODING_TOOL_NAMES,
                *NETWORK_TOOL_NAMES,
                *LSP_TOOL_NAMES,
                *VERIFY_TOOL_NAMES,
                *FORMAT_TOOL_NAMES,
                *TASK_TOOL_NAMES,
            ),
        )
    except DefinitionError as exc:
        raise CliError(str(exc)) from exc

    # ---- 配置：内置默认值 + 全局 + 项目 + --config + 环境变量，在这里一次定稿。
    # 配置写错在装配之前停下：一条写错的 base_url 不该等到第一次提问才变成 404。
    # --trust-project 既是本次运行的信任，也写入项目信任记录；写不进去时只在
    # stderr 说明，本次仍按显式信任运行。
    if args.trust_project:
        try:
            PermissionStore(agent_dir=_agent_dir(), cwd=cwd).remember_project()
        except PermissionStoreError as exc:
            print(f"{APP_NAME}: 无法写入项目信任记录：{exc}", file=sys.stderr)
    try:
        config = load_config(
            agent_dir=_agent_dir(),
            cwd=cwd,
            extra_files=tuple(Path(value) for value in args.configs),
            trust_project=args.trust_project,
        )
    except ConfigError as exc:
        raise CliError(str(exc)) from exc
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
    sandbox_settings = replace_sandbox(
        config.sandbox,
        mode=args.sandbox,
        allow_domains=tuple(args.sandbox_allow_domains) if args.sandbox_allow_domains else None,
    )
    try:
        sandbox_operations = await build_sandbox_operations(
            sandbox_settings, workspace=cwd, model_hosts=_provider_hosts(config)
        )
    except SandboxUnavailableError as exc:
        raise CliError(exc.message()) from exc
    if sandbox_operations is not None:
        info = sandbox_operations.info
        # 生效的边界与被削弱的边界都写在 stderr：stdout 是协议通道，但"你现在其实
        # 没有文件边界"这种话必须让人看到。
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
    # 没有配置 ``[lsp.*]`` 时它什么也不做，``lsp`` 工具也不会出现。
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
    thinking: ModelThinkingLevel = (
        args.thinking if args.thinking is not None else (config.default_thinking or "off")
    )

    # ---- MCP 服务器：先连上，工具名才能进 --tools 白名单的校验。
    # 从这里往后所有路径都在 try/finally 里：装配中途的配置错误也要把子进程收掉，
    # 否则一个写错的 --tools 会留下一个没人管的 MCP 服务端。
    subagent_runtime: SubagentRuntime | None = None
    mcp_runtime = await _connect_mcp(args, cwd)
    try:
        # ---- 工具白名单（内建工具 + MCP 工具）。只校验名字，工具实例在
        # ``build_session`` 里按会话重建：``bash`` 的完整输出目录与计划 store 属于会话。
        mcp_names = set(mcp_runtime.tool_names()) if mcp_runtime is not None else set[str]()
        if args.tools is not None:
            wanted = {name.strip() for name in args.tools.split(",") if name.strip()}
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

        # ---- Skills：三类目录的清单进提示词，正文按需加载。
        # 扫描参数做成一个可刷新对象，与 ProjectContext 同样在每次 prompt 前按哈希比对；
        # 同名冲突与坏 frontmatter 的诊断经 stderr 报出，用户能看出某个技能为何没生效。
        skills_loader = SkillsLoader(
            cwd=cwd,
            agent_dir=_agent_dir(),
            known_tools=list(BUILTIN_TOOL_NAMES) + list(mcp_names),
        )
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
                thinking=thinking,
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
                subagents=agent_definitions,
                channels=channels,
                observability=observability_settings,
                span_exporter=span_exporter,
                secret_values=secret_values,
            )
        )
        build_session = assembler.build
        subagent_runtime = assembler.subagents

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
            )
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
                command_names = [spec.name for spec in SPECS]
                if extension_runner is not None:
                    command_names.extend(extension_runner.commands())
                repl_input = PromptToolkitInput(
                    commands=[f"/{name}" for name in command_names],
                    history_path=_history_path(),
                )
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
            exit_code = await run_print_mode(session, options)
            if interrupted[0]:
                exit_code = SIGINT_EXIT_CODE
            return exit_code
        finally:
            loop.remove_signal_handler(signal.SIGINT)
    finally:
        if subagent_runtime is not None:
            # 后台子代理要写自己的会话文件与工作树；进程退出前等齐它们，
            # 顺序排在关沙箱与关 MCP 之前，否则它们手里的资源会先被收走。
            await subagent_runtime.wait_background()
        # 语言服务器是子进程：先关它，再关沙箱代理与 MCP 服务端。
        await lsp_manager.close()
        if mcp_runtime is not None:
            await mcp_runtime.close()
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
