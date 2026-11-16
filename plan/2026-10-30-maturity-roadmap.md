# 成熟 Agent Harness 能力差距与后续开发方案

> 检查日期：2026-10-30  
> 对比对象：Claude Code、OpenAI Codex CLI、OpenCode  
> 当前基线：重构计划与缺陷修复计划已完成，`make verify` 结果为 1348 passed、40 deselected  
> 输出性质：方案设计，未修改任何项目代码

## 对比来源

本文只使用以下官方文档与官方工程文章，检索日期为 2026-10-30：

| 产品 | 来源 |
|---|---|
| Claude Code | [官方概述](https://code.claude.com/docs/zh-CN/overview) |
| Claude Agent SDK | [配置参考](https://code.claude.com/docs/zh-CN/agent-sdk/configuration) |
| Codex CLI | [OpenAI 帮助中心：在 ChatGPT 套餐中使用 Codex](https://help.openai.com/zh-hans-cn/articles/11369540-%E5%9C%A8%E4%BD%A0%E7%9A%84-ChatGPT-%E5%A5%97%E9%A4%90%E4%B8%AD%E4%BD%BF%E7%94%A8-Codex) |
| Codex 智能体循环 | [深入解析 Codex 智能体循环](https://openai.com/zh-CN/index/unrolling-the-codex-agent-loop/) |
| Codex 安全机制 | [Running Codex safely at OpenAI](https://openai.com/zh-CN/index/running-codex-safely/) |
| OpenCode 权限 | [Permissions](https://opencode.ai/docs/permissions/) |
| OpenCode 代理 | [Agents](https://opencode.ai/docs/agents/) |
| OpenCode 规则 | [Rules](https://opencode.ai/docs/rules/) |
| OpenCode 配置 | [Config](https://opencode.ai/docs/config/) |
| OpenCode MCP | [MCP 服务器](https://opencode.ai/zh/docs/mcp-servers) |
| OpenCode 安全边界 | [SECURITY.md](https://github.com/anomalyco/opencode/blob/dev/SECURITY.md) |
| OpenCode LSP | [LSP Servers](https://opencode.ai/docs/lsp/) |
| OpenCode 终端界面 | [TUI](https://opencode.ai/docs/tui/) |
| OpenCode 服务端 | [Server](https://opencode.ai/docs/server/) |
| OpenCode CLI | [CLI](https://opencode.ai/docs/cli/) |

本文不引用基准排行榜、厂商宣传数字或第三方评测。产品能力以官方文档明确写出的功能为准。

## 当前可复用基础

项目已经具备七个可以继续扩展的基础：

1. **事件协议**：`braid_ai` 的 `EventStream`、`AssistantMessageEvent` 与 `AgentEvent` 把流式文本、思考、工具调用统一成可订阅事件，JSON/RPC 共用同一套 wire 映射。
2. **会话树**：`SessionManager` 使用追加式 JSONL，支持分支、恢复、压缩与上下文编辑。位置：`packages/braid-coding-agent/src/braid_coding_agent/session/manager.py`。
3. **上下文压缩**：安全切点、摘要、溢出恢复与 token 估算已经形成完整链路。位置：`packages/braid-coding-agent/src/braid_coding_agent/compaction/`。
4. **扩展钩子**：`before_agent_start`、`context`、`before_tool_call`、`after_tool_call`、`session_before_compact` 等七类事件已经可以在不改内核的情况下介入会话。
5. **工具 I/O 抽象**：`FileOperations` 与 `ShellOperations` 让工具可以换成本机、内存或远端实现，为沙箱与容器执行留下接缝。
6. **MCP 客户端**：stdio 握手、工具发现、调用、超时、取消与子进程清理已经通过真实子进程测试。
7. **差分渲染库**：`braid_tui` 已经具备宽度测量、折行、差分渲染、光标定位与组件。位置：`packages/braid-tui/src/braid_tui/`。

这些基础决定了后续工作以“接线、策略与产品面”为主，不需要重写内核。

切片编号按能力主题组织，实际执行顺序由文末依赖图决定。

## 能力矩阵

| 能力 | Claude Code | Codex CLI | OpenCode | 当前 Braid |
|---|---|---|---|---|
| 项目规则 | 读取 `CLAUDE.md`，无该文件时可读取 `AGENTS.md`；支持自动记忆 | 从 Git 根到 cwd 聚合 `AGENTS.override.md`、`AGENTS.md`，默认 32 KiB 上限 | 项目与全局 `AGENTS.md`，支持 `CLAUDE.md` 兼容与 `/init` | 有加载器，CLI 未接线 |
| 需求澄清 | 权限模式中的 Plan 模式；SDK 支持工具批准回调 | 内置 `update_plan` 工具；支持引导与排队 | Build/Plan 双主代理；`question` 工具 | 无计划模式、无澄清工具 |
| 任务清单 | 计划与代理团队 | 计划工具与多智能体任务 | `todowrite` 权限、todo API、任务列表 | 无任务清单 |
| 子代理 | 子代理、代理团队、后台代理 | 多智能体工具，可打开、读取、派生任务 | General、Explore、Scout 子代理与 Task 权限 | 无子代理 |
| 权限 | 权限模式、工具预批准、批准回调 | 沙箱与审批双轴；自动审核子代理 | allow/ask/deny，支持路径与命令模式 | 无权限系统 |
| 沙箱 | 可开启 Bash 沙箱，覆盖范围限于 shell | 提供 workspace-write 等沙箱模式，网络按策略控制 | 官方说明不做沙箱，建议容器隔离 | 无沙箱，bash 以当前用户权限运行 |
| 检查点与撤销 | 文件检查点、`/rewind` | 依赖 Git 与补丁原子性 | Git 快照，`/undo`、`/redo` | 无检查点与撤销 |
| 模型目录 | Claude 为主，终端支持第三方提供商 | OpenAI 为主，支持自定义 provider | 多种 provider，Models.dev 目录 | 仅 faux 与 DeepSeek |
| MCP | 支持，含工具批准 | 支持，MCP 工具需自行执行防护 | 本地与远程，OAuth，动态启停 | 客户端可用，产品未接线 |
| Skills | 支持，按需加载 | 支持，注入技能元数据 | 支持，含 Claude Skills 兼容 | 只有提示词渲染，没有发现与加载 |
| LSP | 通过工具与编辑器集成 | 主要依赖命令与搜索 | 内置多种 LSP，诊断回流 | 无 |
| 交互界面 | 终端、IDE、桌面、Web、移动端 | 终端、IDE、桌面、云 | 全屏 TUI、桌面、IDE、Web | 行式 REPL 与未接入的 TUI 库 |
| 无头服务 | Agent SDK、CI 集成 | CLI、云任务、SDK | HTTP server、OpenAPI、SDK | stdin/stdout RPC |
| 可观测性 | 会话日志、Hooks 生命周期 | OpenTelemetry、合规日志 | 服务端事件、会话库、插件 | JSON 事件与会话文件 |
| 评测体系 | 产品内建与外部评测 | 产品内建与外部评测 | 仓库测试与外部评测 | 1002 项单元与契约测试，无行为评测集 |

## 配置与项目上下文

### 配置能力

Claude Code 通过设置文件、权限模式与 SDK 配置控制模型、工具、Hooks 与沙箱。Codex 使用 `~/.codex/config.toml` 管理模型与 MCP，沙箱与审批，以及遥测。OpenCode 支持远程、全局、项目、自定义目录与管理员配置，后加载的配置覆盖先加载的配置。

当前 Braid 的所有行为都由 CLI 参数决定：

- `packages/braid-coding-agent/src/braid_coding_agent/cli.py:234-339`
- `cli.py:589-727`

模型目录硬编码在 `cli.py` 中，重试、压缩、工具集合与扩展路径都没有持久配置。用户每次启动都要重复输入相同参数。

### 项目规则

Claude Code 在每个会话读取 `CLAUDE.md`，仓库存在 `AGENTS.md` 时可读取它。Codex 从 Git 根到 cwd 聚合 `AGENTS.override.md` 与 `AGENTS.md`，默认上限 32 KiB。OpenCode 支持项目与全局 `AGENTS.md`，并提供 `/init` 扫描仓库生成规则文件。

当前 Braid 的加载器已经实现，CLI 没有接线。S22 只修复接线，本节补齐配置、额外指令文件、变化刷新与 `/init`。

### 后续切片

#### S34 配置层级与模型目录

目标：把 CLI 参数、项目配置与用户配置统一成一套可验证的配置模型，并让模型、凭证、重试与压缩都由配置驱动。

实施内容：

1. 配置文件：
   - 全局 `~/.braid/agent/config.toml`
   - 项目 `<cwd>/.braid/config.toml`
   - `--config PATH` 指定额外文件
2. 优先级从低到高：内置默认值、全局配置、项目配置、`--config`、环境变量、CLI 参数。
3. 使用标准库 `tomllib` 解析，未知字段直接报错并指出文件与键名。
4. 配置结构：

```toml
default_model = "deepseek/deepseek-chat"
default_thinking = "off"

[retry]
enabled = true
max_retries = 3
base_delay_ms = 2000

[compaction]
enabled = true
reserve_tokens = 16384
keep_recent_tokens = 20000

[providers.deepseek]
base_url = "https://api.deepseek.com/v1"
env_key = "DEEPSEEK_API_KEY"

[models."deepseek/deepseek-chat"]
name = "DeepSeek Chat"
context_window = 64000
max_tokens = 8192
input = ["text"]
reasoning = false
cost_input = 0.27
cost_output = 1.1
```

5. 凭证解析顺序：CLI 参数、环境变量、操作系统钥匙串、配置文件中的静态值。静态值只允许本地无鉴权端点使用。
6. 新增 `braid auth login <provider>`，把 API Key 写入系统钥匙串；`braid auth logout` 删除。
7. 新增 `braid models`，列出 provider、模型、上下文窗口、输入能力、价格与当前默认项；`--refresh` 重新读取配置文件与内置目录。
8. `/models` 使用同一个目录对象，显示当前选中项与不可用原因。
9. 配置对象在启动时构造一次，后续通过 `AgentSession` 读取，避免运行中重新解析文件导致状态漂移。

验收场景：

1. 全局配置 `default_model=deepseek/chat`，项目配置覆盖为 `openai/gpt-4o`，启动后 `/models` 标记后者。
2. 配置文件写错键名时进程退出码为 1，stderr 包含文件路径与键名。
3. 环境变量中的 API Key 优先于钥匙串。
4. `--max-tokens` 覆盖模型目录值。
5. `braid models` 与 `/models` 输出同一组模型。

依赖：S26 的模型目录实现、S28 的重试装配。

#### S35 项目规则、额外指令与 `/init`

目标：让模型在每个会话稳定获得项目规则，并能在规则变化后看到更新。

实施内容：

1. 完成 S22 的上下文文件接线。
2. 配置增加 `instructions` 数组，支持相对路径、绝对路径与 glob：

```toml
instructions = ["CONTRIBUTING.md", "docs/guidelines.md", "packages/*/AGENTS.md"]
```

3. 额外指令文件与 `AGENTS.md` 合并，按全局、外层、当前目录、`instructions` 的顺序渲染，总预算沿用 32k 字符。
4. 每次 `prompt()` 前比较规则文件的内容哈希；变化时通过系统消息分节补丁更新 `project_context`。
5. `/context` 显示已加载文件、字符数、截断情况与变化时间。
6. 新增 `/init`：
   - 扫描仓库结构、构建文件、测试配置与已有规则文件
   - 识别测试、lint、类型检查命令
   - 生成 `AGENTS.md` 草稿
   - 在 REPL 中展示 diff，用户确认后写入
   - 已有 `AGENTS.md` 时增量修改，禁止整篇覆盖
7. `/init` 使用独立模型请求，不进入主会话转录；生成结果作为自定义条目保存，便于恢复。
8. 增加 `--no-project-context` 与 `--no-instructions`，用于调试与隔离场景。

验收场景：

1. 项目根与子目录同时存在 `AGENTS.md`，请求中包含两份内容，子目录规则在后。
2. 修改 `AGENTS.md` 后下一回合出现系统消息补丁，模型看到新规则。
3. `instructions` 中的 glob 命中多个文件时按路径排序并去重。
4. `/init` 生成的草稿包含实际测试命令，用户拒绝写入时磁盘不变。
5. `/context` 显示每个文件的字符数与截断标记。

依赖：S22、S34。

## 需求理解与任务规划

### 缺少计划模式与计划工具

Codex 在工具列表中包含内置 `update_plan` 工具。OpenCode 提供 Build 与 Plan 两个主代理，Plan 默认拒绝编辑，只允许写计划文件。Claude Code 的 Plan 权限模式先探索并提出计划，不修改源码。

当前系统提示词只有一段编码助手开场白与少量工具规则：

- `packages/braid-coding-agent/src/braid_coding_agent/prompt/system_prompt.py:54-62`
- `system_prompt.py:291-321`

它没有要求模型先复述需求与识别歧义，再列出步骤，等待确认，最后运行验证。REPL 也没有 `/plan` 命令。

这会带来三类行为问题：

1. 多步骤任务直接进入编辑，模型容易漏掉探索与验证。
2. 用户无法在执行前审阅计划。
3. 计划无法持久化，压缩或恢复后模型丢失“做到哪一步”。

### 缺少澄清工具

Claude Agent SDK 提供工具批准回调，OpenCode 提供 `question` 工具与对应权限，Codex 支持在运行中发送引导消息。当前 Braid 只有 `steer` 与 `follow_up`，模型不能主动向用户提出结构化问题。

### 后续切片

#### S39 计划、任务清单与澄清工具

目标：让模型可以把多步骤任务变成可审阅、可恢复的计划，并在关键歧义处向用户提问。

实施内容：

1. 新增 `update_plan` 工具，参数是步骤数组，每步包含 `step` 与 `status`（`pending`、`in_progress`、`completed`）。
2. 计划写入会话树的自定义条目，不进入模型上下文；每次变更用工具结果返回当前计划摘要。
3. REPL 在状态区显示计划进度，`/plan` 显示完整计划。
4. 新增 `question` 工具，参数包含问题、候选选项与是否允许多选；REPL 与 RPC 通过交互事件请求用户回答。
5. 新增 `plan` 权限模式：拒绝 `write`、`edit`、`bash` 中的写操作，允许 `read`、`grep`、`find`、`ls` 与计划文件写入。
6. 系统提示词增加任务执行规则：先读取相关文件，再给计划，执行中更新计划，完成后运行验证命令并报告结果。
7. RPC 增加 `plan_update`、`question_request`、`question_response` 三类记录。

验收场景：

1. 输入“为认证模块补测试并运行”，模型先调用 `update_plan`，再读文件，再编辑，最后运行测试。
2. `plan` 模式下模型尝试 `write` 被拒绝，用户看到拒绝原因。
3. 压缩后恢复会话，`/plan` 仍显示原计划与完成状态。
4. 用户取消 `question` 时模型收到 `is_error` 结果并可以改用默认假设。

依赖：S22、S34 配置、S36 权限引擎。

## 安全边界与可恢复性

### 权限系统

OpenCode 的权限规则覆盖 `read`、`edit`、`bash`、`task`、`skill`、`lsp`、`webfetch`、`websearch`、`external_directory` 与 `doom_loop`，支持工具级、路径级与命令模式级规则。Claude Code 提供权限模式、允许工具列表与批准回调。Codex 把沙箱与审批分成两条独立的轴，工作区写入与网络访问分别受沙箱和网络策略控制，跨边界动作需要审批。

当前 Braid 的 `bash` 工具直接以当前用户权限执行任意命令：

- `packages/braid-coding-agent/src/braid_coding_agent/tools/operations.py:177-233`
- `packages/braid-coding-agent/src/braid_coding_agent/tools/bash.py:160-171`

`read`、`write`、`edit`、`grep`、`find`、`ls` 可以访问工作目录之外的绝对路径。扩展的 `before_tool_call` 可以阻断调用，但权限规则需要用户自己写 Python 扩展。

### 沙箱

Claude Code 的 Bash 沙箱需要显式开启，且只覆盖 shell 命令。Codex 默认使用操作系统级沙箱，macOS 使用 Seatbelt，Linux 使用命名空间与系统调用限制，网络默认关闭。OpenCode 官方说明不对代理做沙箱，权限系统用于提示，建议在容器或虚拟机中运行。

当前项目在 README 中明确写到“本项目不内置沙箱”。这适合学习项目，离成熟编码工具还差一层执行边界。

### 检查点与撤销

Claude Code 在编辑前建立文件快照，支持 `/rewind`。OpenCode 使用 Git 快照支持 `/undo`、`/redo`。Codex 没有独立检查点，依赖补丁原子性与 Git 工作流。

当前 Braid 只有会话树，可以回退对话分支，不能回退文件改动。用户误删或误改文件后只能依靠 Git 或外部备份。

### 后续切片

#### S36 权限引擎与运行模式

目标：在工具执行前建立统一的 allow/ask/deny 判定，REPL、RPC、print 三种模式共用。

实施内容：

1. 新增 `braid_coding_agent/permissions/engine.py`，规则结构：

```toml
[permission]
default = "ask"

[permission.tools]
read = "allow"
write = "ask"
edit = "ask"

[permission.bash]
"*" = "ask"
"git status*" = "allow"
"rm -rf *" = "deny"

[permission.paths]
"~/.ssh/**" = "deny"
"**/.env" = "ask"
```

2. 规则判定顺序：deny 优先，其次 ask，最后 allow。最后匹配的具体规则覆盖通配规则。
3. 运行模式：
   - `read-only`：拒绝全部写操作与命令执行
   - `plan`：拒绝写操作，允许只读工具与计划文件
   - `accept-edits`：文件修改自动允许，命令执行仍需批准
   - `full`：按规则执行，不再额外询问
4. `before_tool_call` 之前调用权限引擎；权限引擎返回 `ask` 时，通过交互回调请求批准。
5. 批准结果可以保存到当前会话，支持“一次”“本会话同类操作”“拒绝”。
6. 增加 `external_directory` 检查，工作目录外的路径默认询问。
7. 增加 `.env` 与常见凭证文件的默认拒绝规则。
8. RPC 增加 `permission_request` 与 `permission_response` 记录，客户端不在线时按拒绝处理。

验收场景：

1. `read-only` 模式下 `write`、`edit`、`bash` 全部被拒绝。
2. `accept-edits` 模式下 `edit` 直接执行，`bash` 请求批准。
3. `rm -rf` 命中拒绝规则，模型收到 `is_error` 结果。
4. 批准“本会话同类操作”后，后续 `git status` 不再询问。
5. 规则文件损坏时启动失败并指出行号。

#### S37 操作系统沙箱与网络边界

目标：给 `bash` 与工具执行建立可验证的技术边界，权限规则负责“何时询问”，沙箱负责“最多能做什么”。

实施内容：

1. 在 `ShellOperations` 之外新增 `SandboxOperations`，包装现有 `LocalShellOperations`。
2. macOS 使用 `sandbox-exec` 配置只读系统路径、工作区可写、临时目录可写、网络默认关闭。
3. Linux 使用 `bubblewrap` 绑定工作区与必要系统目录，使用 `unshare` 关闭网络。
4. Windows 首版要求 WSL，Windows 原生沙箱进入后续切片。
5. 沙箱不可用时启动失败，错误文本说明安装命令；禁止静默退回无沙箱执行。
6. 网络策略支持 allow/deny 域名列表，通过本地代理执行；默认只允许模型 API 域名。
7. `bash` 工具结果增加 `sandbox` 字段，显示模式与拒绝原因。
8. 对 MCP 服务器单独标注“外部进程，不受沙箱保护”，首次连接需要用户确认。

验收场景：

1. 沙箱内写入工作区成功，写入 `~/.ssh` 失败。
2. 沙箱内 `curl https://example.com` 在默认网络策略下失败。
3. 把工作区目录加入 allow 列表后写入成功。
4. `sandbox-exec` 或 `bwrap` 不存在时 CLI 拒绝启动并给出安装说明。
5. MCP 服务器首次连接显示风险确认。

#### S38 检查点、撤销与 Git 集成

目标：让文件修改可逆，并让 Git 操作成为一等能力。

实施内容：

1. 会话启动时创建影子 Git 仓库，位置在 `<session_dir>/<session_id>/snapshots`。
2. 每次 `write`、`edit` 前记录目标文件快照；每次 `bash` 前后记录工作区已跟踪文件的状态。
3. 快照以内容哈希存储，重复内容只存一份。
4. REPL 增加 `/undo`、`/redo`、`/diff`：
   - `/undo` 恢复最近一次用户回合之前的文件状态
   - `/redo` 恢复被撤销的修改
   - `/diff` 显示当前会话产生的文件差异
5. RPC 增加 `undo`、`redo`、`get_diff` 命令。
6. 新增 Git 工具或斜杠命令：`/status`、`/commit`、`/branch`、`/worktree`。
7. 提交前展示 diff 与提交消息，用户确认后执行 `git commit`。
8. 非 Git 仓库仍可使用文件检查点，`/commit` 明确报错。

验收场景：

1. 编辑文件后 `/undo` 恢复原内容，`/redo` 再次应用。
2. 压缩或恢复会话后检查点仍可用。
3. `git diff` 与 `/diff` 显示同一组改动。
4. 两个会话同时修改同一仓库时，检查点互不覆盖。
5. 符号链接与硬链接文件在检查点中被跳过并给出提示。

依赖：S36 权限引擎、S37 沙箱。

## 子代理与并行任务

Claude Code 支持子代理、代理团队与后台代理。Codex CLI 提供多智能体工具，可以打开、读取或派生其他任务，并支持独立 Git 工作树。OpenCode 提供 General、Explore、Scout 子代理，主代理通过 Task 工具调用，子代理拥有独立会话。

当前 Braid 的 `Agent` 与 `AgentSession` 已经支持多实例与独立转录，缺少产品层的 `task` 工具、代理配置与结果汇总。

### 后续切片

#### S40 子代理与工作树

目标：把长任务拆成多个独立上下文，减少主会话上下文膨胀，并支持并行只读探索。

实施内容：

1. 新增子代理配置：
   - 名称、描述、系统提示词、模型、工具白名单、权限模式
   - 全局目录 `~/.braid/agent/agents/`
   - 项目目录 `.braid/agents/`
2. 新增 `task` 工具，参数包含 `agent`、`prompt`、`run_in_background`。
3. 子代理使用独立 `AgentSession` 与独立会话文件，父会话只接收摘要与关键文件路径。
4. 子代理不能修改父会话转录；结果以 `AgentToolResult` 返回。
5. 支持只读探索代理，默认工具为 `read`、`grep`、`find`、`ls`。
6. 支持 Git 工作树隔离：后台子代理在独立工作树中执行，完成后返回 diff。
7. REPL 增加 `/agents` 查看可用代理与运行状态，增加子会话切换。
8. 子代理深度默认 1，禁止无限嵌套；配置可调整到 2。

验收场景：

1. 主代理调用 `explore` 子代理查找认证代码，主会话只增加一条工具结果。
2. 子代理上下文 usage 独立记录，不进入父会话 token 统计。
3. 只读子代理尝试编辑时被权限引擎拒绝。
4. 两个后台子代理在独立工作树中修改不同文件，完成后主代理汇总 diff。
5. 子代理失败时父会话收到 `is_error` 结果，主任务继续。

依赖：S36 权限、S38 检查点与工作树。

## 外部能力与上下文

### MCP

OpenCode 支持本地与远程 MCP，远程支持 OAuth 与动态客户端注册，工具名称带服务器前缀，支持动态启停与超时。Codex 从 `config.toml` 读取 MCP 服务器，工具名形如 `mcp__weather__get-forecast`。Claude Code 支持 MCP 工具批准。

当前 `braid_mcp` 的客户端能力完整，CLI 没有接入。修复切片见 S25。

### Skills

Claude Code 支持按需加载 Skills，Codex 把技能元数据注入提示词，OpenCode 支持 `.claude/skills` 兼容。当前 `Skill` 数据类与 `format_skills_for_prompt()` 已经存在：

- `packages/braid-coding-agent/src/braid_coding_agent/prompt/system_prompt.py:77-90`
- `system_prompt.py:229-268`

没有目录发现、解析 `SKILL.md`、按需加载或斜杠命令。

### 网络工具

OpenCode 提供 `webfetch` 与 `websearch` 权限。Codex 在 Responses API 工具中包含 `web_search`。Claude Code 的工具集包含网页搜索。当前 Braid 没有网络工具，模型只能通过 `bash curl` 访问网络，权限与内容清洗都不可控。

### LSP 与验证

OpenCode 内置多种 LSP，文件打开时启动语言服务器，把诊断作为反馈交给模型。它同时说明 LSP 会占用内存、可能失步，很多项目直接运行 lint 或类型检查更稳。当前 Braid 没有 LSP，也没有把项目验证命令纳入固定流程。

### 后续切片

#### S41 MCP 与网络工具完整接入

目标：让 MCP 与网络能力成为可配置、可审计、可取消的正式工具。

实施内容：

1. 完成 S25 的本地 stdio 接入。
2. 新增 Streamable HTTP 传输，支持请求头、OAuth、动态客户端注册与 Token 存储。
3. 配置结构支持 `enabled`、`timeout`、`headers`、`oauth`、`env`。
4. 工具名统一为 `mcp__<server>__<tool>`，工具描述长度上限 2048 字符。
5. 监听 `notifications/tools/list_changed`，刷新工具表并写入系统工具声明补丁。
6. 新增 `webfetch` 工具，支持 HTML 转文本、内容长度上限、域名权限与缓存。
7. 新增 `websearch` 工具，provider 通过配置选择，结果包含标题、URL 与摘要。
8. 所有网络工具默认需要批准，批准的域名可在会话内记住。
9. 对 MCP 与网页内容加入提示注入警告，工具结果用 `<untrusted-content>` 包裹。

验收场景：

1. 本地 MCP 工具与内建工具同时出现在模型工具表。
2. 远程 MCP 通过 OAuth 连接，Token 过期后自动刷新。
3. 服务端发送 `tools/list_changed` 后，模型下一回合看到新工具。
4. `webfetch` 访问拒绝域名时返回错误结果。
5. MCP 工具调用取消后服务端收到 `notifications/cancelled`。

#### S42 Skills 发现与加载

目标：让团队可以把重复工作流写成技能，模型按需读取。

实施内容：

1. 发现路径：
   - 项目 `.braid/skills/*/SKILL.md`
   - 全局 `~/.braid/agent/skills/*/SKILL.md`
   - 兼容 `.claude/skills/*/SKILL.md`
2. 解析 frontmatter 中的 `name`、`description`、`disable-model-invocation`。
3. 技能清单进入系统提示词，正文只在模型调用 `read` 或 `skill` 工具时加载。
4. 新增 `/skills` 命令列出技能，`/skill <name>` 显式加载。
5. 技能可以声明所需工具与权限，加载时由权限引擎检查。
6. 技能文件变化时重新扫描，并在下一回合更新提示词分节。

验收场景：

1. 项目内新增技能后 `/skills` 显示它。
2. 模型根据描述读取 `SKILL.md`，正文进入上下文。
3. `disable-model-invocation` 的技能不进入模型清单，只能由用户显式加载。
4. 技能名冲突时项目技能优先，并显示警告。

#### S43 LSP、格式化与验证闭环

目标：让模型获得编译器与静态检查的反馈，并在完成任务前自动运行项目验证。

实施内容：

1. 新增 `lsp` 工具，支持 `diagnostics`、`definition`、`references`、`symbols`。
2. 配置启用语言服务器，支持命令、扩展名、初始化参数与环境变量。
3. 文件修改后按需请求诊断，把错误位置与消息作为工具结果返回。
4. 新增 `format` 工具或保存后格式化钩子，支持项目配置的格式化命令。
5. 在系统提示词中加入验证规则：完成任务前运行项目已有的测试、lint、类型检查命令。
6. 新增 `verify` 工具，按配置顺序运行验证命令，汇总退出码与关键输出。
7. 验证失败时把错误摘要返回模型，由模型继续修复，最多重试 3 次。

验收场景：

1. 修改 Python 文件后 `lsp` 返回 pyright 诊断。
2. `verify` 按 `ruff check`、`pyright`、`pytest` 顺序执行并汇总。
3. 验证失败时模型收到可定位的错误摘要。
4. 连续 3 次验证失败后停止并报告剩余错误。

## 交互与输出

### 当前终端体验

REPL 使用行式渲染：

- `packages/braid-coding-agent/src/braid_coding_agent/modes/repl.py`
- `packages/braid-coding-agent/src/braid_coding_agent/render/stream.py`

`braid_tui` 已有差分渲染、滚动区、输入组件与光标管理，CLI 没有使用它。当前 REPL 缺少：

- 固定状态栏
- 可滚动历史
- 模型与上下文选择器
- 工具详情展开
- diff 查看
- 计划与任务进度
- 会话列表
- 终端宽度变化后的重排
- 主题与快捷键配置

OpenCode 的 TUI 提供 `/models`、`/sessions`、`/undo`、`/redo`、`/diff`、`/thinking`、`/editor`、`/export` 等命令，并支持鼠标、主题、通知与自定义快捷键。Claude Code 的终端界面提供计划审阅、差异查看与多会话。Codex CLI 提供智能体视图、用量统计、工作树与多智能体任务。

### 后续切片

#### S44 TUI 产品化与状态呈现

目标：把 `braid_tui` 接入 REPL，形成稳定的全屏终端界面。

实施内容：

1. 新增 `modes/tui.py`，组合 `Renderer`、`ScrollView`、`Input`、`Text`、`Loader`。
2. 布局分为历史区、状态栏、输入区：
   - 历史区显示用户消息、助手文本、思考折叠、工具卡片、diff
   - 状态栏显示模型、上下文占用、费用、计划进度、权限模式、后台任务
   - 输入区支持多行、斜杠命令补全、文件补全
3. 工具卡片支持展开与折叠，显示参数、耗时、结果大小与完整输出路径。
4. 增加 `/models` 选择器、`/sessions` 选择器、`/diff` 查看器。
5. 处理 `SIGWINCH`，宽度变化后重新折行并全量重绘。
6. 增加主题配置与快捷键配置。
7. 保留行式 REPL 作为 `--simple` 模式，供管道与低带宽终端使用。

验收场景：

1. 80 列与 36 列终端下中文、emoji、ANSI 颜色都不越界。
2. 调整窗口宽度后历史内容重新折行。
3. 并发工具显示独立卡片，不互相覆盖状态。
4. `/models` 选择器切换模型后状态栏立即更新。
5. 长会话滚动到顶部不丢失内容。

## 自动化与集成

### 无头服务

OpenCode 提供 `opencode serve`，暴露 OpenAPI 3.1 与 SDK，支持会话、消息、文件、MCP、LSP、权限响应与事件流。Claude Code 提供 Agent SDK 与 CI 集成。Codex 提供 CLI、云任务与 SDK。

当前 Braid 只有 stdin/stdout JSONL RPC。它可以被一个父进程驱动，不能远程连接，也没有类型化 SDK。

### 工作树与后台任务

Codex 支持在独立 Git 工作树中处理不同任务。Claude Code 支持后台代理与并行会话。OpenCode 支持多会话与服务端事件。

当前 Braid 没有工作树管理、后台任务面板或任务恢复。

### 后续切片

#### S45 HTTP 服务与 SDK

目标：让 Braid 可以被编辑器、Web 前端与其他程序稳定驱动。

实施内容：

1. 新增 `braid serve`，默认监听 `127.0.0.1:4096`。
2. 使用标准库 `http.server` 或现成 ASGI 依赖提供 HTTP API；OpenAPI 文档从路由与 dataclass 生成。
3. API 覆盖：
   - 会话创建、列表、恢复、分叉、删除
   - 消息发送、异步发送、中止
   - 事件 SSE 流
   - 模型列表与切换
   - 权限请求与响应
   - 文件读取、搜索、diff
   - MCP 状态与启停
4. 认证使用 Bearer Token，默认只监听本机；监听其他地址时必须配置 Token。
5. 提供 Python SDK，封装请求、SSE 与事件类型。
6. 保留 stdin/stdout RPC，作为嵌入式与测试通道。
7. 服务端与 CLI 共用同一个 `AgentSession` 装配函数，避免行为分叉。

验收场景：

1. `braid serve` 启动后 `/openapi.json` 可读取。
2. Python SDK 创建会话、发送任务、接收事件流并读取最终消息。
3. 未带 Token 的远程请求返回 401。
4. 服务端收到 SIGTERM 后取消运行中的任务并写入会话文件。
5. RPC 与 HTTP 对同一会话产生相同事件序列。

## 可观测性、评测与分发

### 可观测性

Codex 支持 OpenTelemetry，记录用户提示、工具审批、工具结果、MCP 使用与网络策略决定。Claude Code 有完整会话日志与 Hooks 生命周期。OpenCode 有服务端事件与会话库。

当前 Braid 有 JSON 事件与会话文件，缺少：

- 结构化日志字段
- trace id 与 span
- 工具调用耗时与失败率统计
- 权限决策审计
- 每次请求的 token 与费用汇总
- 导出到 OpenTelemetry 的接口

### 评测

当前 1002 项测试覆盖协议、工具、会话、压缩与 CLI，缺少行为评测：

- 多步骤任务完成率
- 工具选择正确率
- 长任务上下文保持
- 重复调用与死循环拦截
- 权限拒绝后的恢复
- 压缩后任务继续
- 幻觉检测与文件证据引用

### 分发

`packages/braid-coding-agent/pyproject.toml` 提供 `braid = "braid_coding_agent.cli:main"` 入口，`uv sync` 之后生成 `braid` 命令，`braid --version` 可用。默认分发形态是本地 wheel 与 sdist。`make dist` 把五个包构建到 `dist/`，`make smoke` 在干净虚拟环境里离线安装并验证启动。五个包同版本同批构建，内部依赖带同版本区间约束，wheel 自带 MIT 许可证。发布到 PyPI 之前要核查包名占用情况并配置上传凭证。

### 后续切片

#### S46 可观测性与审计

目标：让每次运行都能回答“模型看到了什么、调用了什么、谁批准了什么、花了多少”。

实施内容：

1. 统一结构化日志字段：`session_id`、`run_id`、`turn_id`、`tool_call_id`、`model`、`duration_ms`。
2. 记录权限决策：规则命中、批准人、批准范围、拒绝原因。
3. 记录请求级 usage 与费用，写入会话文件。
4. 增加 `--log-format json` 与 `--log-level`。
5. 提供 OpenTelemetry exporter 接口，默认关闭。
6. REPL `/status` 显示当前运行 trace id 与最近错误。
7. 增加敏感信息过滤，日志不记录 API Key、完整环境变量与凭证文件内容。

验收场景：

1. 一次包含工具调用的运行产生完整 span 树。
2. 权限拒绝事件包含规则与路径。
3. 日志中搜索不到 API Key。
4. 会话文件中的 usage 与日志汇总一致。

#### S47 行为评测集

目标：用真实任务固定长任务能力，防止后续改动只保住单元测试。

实施内容：

1. 建立 `evals/` 目录，包含任务描述、初始仓库、验证脚本与期望结果。
2. 首批任务覆盖：
   - 修复一个失败测试
   - 增加一个小功能并运行测试
   - 重构一个模块并保持行为
   - 读取多文件后回答问题
   - 压缩后继续任务
   - 权限拒绝后改用只读方案
   - 重复工具调用触发护栏
3. 使用 faux provider 做确定性回归，使用真实 provider 做人工抽查。
4. 记录每个任务的请求数、token、费用、耗时、工具调用序列与最终验证结果。
5. 在 CI 中运行确定性评测，真实端点评测按手动触发。
6. 评测结果写入 `evals/reports/`，不与单元测试结果混在一起。

验收场景：

1. 新增功能导致任务完成率下降时 CI 失败。
2. 重复调用护栏在评测中触发并结束任务。
3. 压缩后任务完成率不低于压缩前。
4. 真实端点抽查报告包含完整工具轨迹。

#### S48 安装、入口与发布

目标：让用户可以用一条命令安装并启动。

实施内容：

1. `braid` 命令入口与 `braid --version` 已在位，缺的是升级检查，升级由用户确认后执行。
2. 增加 `braid doctor`，检查 Python 版本与配置文件，检查 API Key，检查沙箱工具与 MCP 服务器，再检查终端能力。
3. 提供 macOS、Linux、Windows 的安装说明。
4. 提供默认配置文件模板与迁移逻辑。
5. 发布前运行 `make verify`、确定性评测与安装烟雾测试。

验收场景：

1. 全新环境执行安装命令后 `braid --version` 可用。
2. `braid doctor` 能指出缺失的 API Key 与沙箱工具。
3. 旧配置版本可以自动迁移。
4. 安装包不包含测试缓存与临时文件。

## 实施依赖

```mermaid
flowchart LR
    S34[S34 配置与模型目录] --> S35[S35 项目规则与 /init]
    S34 --> S36[S36 权限引擎]
    S34 --> S41[S41 MCP 与网络工具]
    S35 --> S39[S39 计划与任务]
    S36 --> S37[S37 沙箱与网络边界]
    S36 --> S38[S38 检查点与 Git]
    S38 --> S40[S40 子代理与工作树]
    S39 --> S44[S44 TUI 产品化]
    S36 --> S44
    S41 --> S44
    S39 --> S43[S43 LSP 与验证]
    S44 --> S45[S45 HTTP 服务与 SDK]
    S45 --> S46[S46 可观测性]
    S39 --> S47[S47 行为评测]
    S40 --> S47
    S46 --> S48[S48 安装与发布]
```

图中的切片可以并行推进的条件：S34 先完成配置结构；S36 先完成权限判定接口；S44 在 S36、S41、S39 的事件面稳定后开始；S45 在 S44 的会话装配函数稳定后开始。

## 开发约束

1. 每个切片保持最小可验证范围，先补测试再改实现。
2. 涉及协议字段的改动先更新 `PARITY.md` 与学习文档，再改 wire 映射。
3. 新增依赖必须说明用途与替代方案；配置读取优先使用标准库 `tomllib`。
4. 所有外部命令、网络请求与 MCP 调用必须可取消、可超时、可审计。
5. 安全相关默认值必须失败关闭：规则损坏、沙箱不可用、权限服务离线时拒绝执行。
6. 真实 provider 测试使用显式预算，禁止把 API Key 写入仓库。
7. 每个切片完成后运行最小相关测试与 `make verify`，更新 `docs/learning/README.md`。

## 建议的首批交付

首批交付选择四个切片，原因是它们直接决定真实任务能否完成，且能复用现有基础：

1. S22 项目上下文接线
2. S23 输出预算修复
3. S24 长任务护栏
4. S25 MCP 接入

四个切片完成后，再开始 S34 配置与 S36 权限。这个顺序让 CLI 先具备“理解项目、保持输出完整、控制循环、接入外部工具”的基本能力，后续安全与交互建设才能建立在稳定的装配基础上。
