# CLI 终端指令扩展与启动方式改造（第一阶段）

日期：2026-11-12
分支：`refactor/optimize-tui`
范围：终端启动方式与 slash 命令。TUI 界面美化属于第二阶段，本阶段没有开始。

## 1. 任务范围与暂停点

用户要求参考 Claude Code CLI、Codex CLI、Gemini CLI 的终端交互方式，在保留现有终端指令的前提下补齐启动方式、slash 命令，并美化 TUI 界面。执行顺序由用户指定：先完成指令添加并暂停接受审查；审查通过后再设计美化后的界面，先给出可预览的 demo，再次审查通过后才集成到项目。

本次交付只覆盖第一阶段。用户给出的约束有两条：

- 本次改动只涉及 TUI 的指令与界面，不新增 agent 执行层面的功能。
- 某条指令的实现需要修改 agent 执行层代码时，只保留指令接口，并把原因写进任务执行记录。

第 4.3 节逐条记录了仅保留接口的指令，第 5 节记录本次改动的全部 Python 文件。所有改动都落在 `braid_coding_agent` 的 `cli.py`、`modes/repl.py`、`modes/repl_commands.py` 与测试里，`braid_ai`、`braid_agent`、`session/`、`mcp/`、`render/` 的实现没有改动。

## 2. 改动前的实现与流程

### 2.1 启动通道

`cli.py` 用单遍扫描解析参数，`-p/--print`、`--repl`、`--mode text|json|rpc` 三种显式通道两两互斥。没有给出任何模式参数时，进程按 `--mode text` 的单发语义运行：`stdin` 管道内容、位置参数与 `@file` 拼成一条提示，发完回答就退出；既没有提示也没有管道内容时打印「没有提供提示」并返回退出码 1。`braid` 这个命令本身不会打开会话界面。

位置参数在未指定模式时是单发提示，`--repl "任务"` 才把位置参数交给 `Repl.run(initial)` 作为启动后的第一轮提问。

### 2.2 REPL 的三层结构

`modes/repl.py` 把交互循环拆成输入（`ReplInput`）、分发（`Repl`）与渲染（`StreamRenderer`）。`Repl` 不实现回合循环，只订阅会话事件、转发输入、执行命令。命令解析是 `modes/repl_commands.py` 里的纯函数 `parse_slash_command`，命令表 `SPECS` 同时驱动 `/help` 输出、`prompt_toolkit` 的补全候选与 `_handle_command` 的 `match` 分发。

命令不进入模型上下文。唯一可能写入会话条目的命令动作是 `/compact` 调用 `session.compact()`，那是会话操作的结果。

### 2.3 原有命令表

原有 9 条：`/help`、`/model`、`/mcp`、`/status`、`/context`、`/compact`、`/resume`、`/clear`、`/quit`。别名 7 个：`?`、`h`、`q`、`exit`、`new`、`models`、`ctx`。`/model` 通过 `AgentSession.set_model` 切换模型，`/mcp` 读取 `McpRuntime.statuses()`，`/status` 与 `/context` 读取 `AgentSession.context_status()`。

### 2.4 可复用的公开能力

本次新增命令用到的能力都已存在，改动没有扩充这些接口：

| 接口 | 所在文件 | 用途 |
|---|---|---|
| `AgentSession.set_thinking_level` | `session/agent_session.py` | 设置思考级别，按模型声明的档位钳制并写入会话条目 |
| `SessionManager.get_branch` / `fork` | `session/manager.py` | 列出当前分支条目、从指定条目分叉出新会话 |
| `ExtensionRunner.names` | `extensions/runner.py` | 已装载扩展名 |
| `content_text` | `braid_ai/wire.py` | 提取消息内容里的文本块 |
| `StreamRenderer.write_line` / `notice` / `error` | `render/stream.py` | 命令输出的三档行 |

## 3. 启动方式改造

| 命令 | 行为 |
|---|---|
| `braid` | 开启交互会话，显示 banner，读取一行问一句 |
| `braid "任务"` | 开启交互会话，把任务作为第一轮提示发出，之后继续接受输入 |
| `braid -p` | 非交互式启动，任务从 `stdin` 管道读取，输出后退出 |
| `braid -p "任务"` | 非交互式执行任务，输出后退出 |

`CliArgs` 新增 `mode_explicit` 字段。解析到 `-p/--print`、`--repl`、`--mode` 任意一个时设置为真；`run_cli` 在诊断检查之后、互斥检查之前判定，只有 `mode_explicit` 为假时才把 `repl` 设置为真。用户显式给出的通道保持原语义：

- `--mode text` 仍是单发通道，没有提示时保留「没有提供提示」的用法错误。
- `--mode json` 输出事件 JSONL，`--mode rpc` 由 `stdin` 上的 JSON 命令驱动。
- `-p` 与 `--repl` 互斥，`--mode rpc` 不接受位置参数与 `@file`。
- 管道 `stdin` 内容前置到第一条提示的行为不变。

`braid "任务"` 调用 `Repl.run(initial)`：banner 之后先跑一轮提示，随后进入输入循环。位置参数在默认交互通道与显式单发通道里的含义不同，判定点集中在 `mode_explicit`，没有第二套解析。

行为差异：不带任何参数启动不再返回退出码 1。`tests/cli/test_print_mode.py::test_no_prompt_reports_usage_error` 改为显式给出 `--mode text`，继续验证单发通道的用法错误；新文件 `tests/cli/test_cli_entry.py` 覆盖四种启动方式。

## 4. 指令表与实现深度

命令表从 9 条扩到 25 条。`CommandSpec` 新增两个字段：`status` 取 `ready` 或 `reserved`，`note` 记录 `reserved` 命令缺哪一层能力。`/help` 按这两组分别列出，`reserved_spec()` 供分发层查询。

### 4.1 全量清单

| 命令 | 用法 | 状态 | TUI 层动作 |
|---|---|---|---|
| `/help` | `/help` | 已有 | 按可用、预留、扩展三组列出命令 |
| `/model` | `/model [provider/id]` | 已有 | 列目录或切换模型 |
| `/mcp` | `/mcp` | 已有 | 列出服务器状态与工具数量 |
| `/status` | `/status` | 已有 | 会话状态、上下文占用、用量与费用 |
| `/context` | `/context` | 已有 | 上下文占用与自动压缩阈值 |
| `/compact` | `/compact [要求]` | 已有 | 手动压缩 |
| `/resume` | `/resume [会话文件]` | 已有 | 查看或切换会话文件 |
| `/clear` | `/clear` | 已有 | 开始新会话 |
| `/quit` | `/quit` | 已有 | 退出 REPL |
| `/branch` | `/branch [序号]` | 新增可用 | 列出分支点或从指定消息分叉 |
| `/export` | `/export [路径]` | 新增可用 | 把当前对话导出为 Markdown |
| `/effort` | `/effort [级别]` | 新增可用 | 查看或设置推理强度 |
| `/diff` | `/diff` | 新增可用 | 只读查看工作树改动 |
| `/hooks` | `/hooks` | 新增可用 | 查看 hook 配置说明与已装载扩展 |
| `/rewind` | `/rewind [检查点]` | 仅保留接口 | 输出依赖说明 |
| `/init` | `/init` | 仅保留接口 | 输出依赖说明 |
| `/memory` | `/memory [子命令]` | 仅保留接口 | 输出依赖说明 |
| `/btw` | `/btw <问题>` | 仅保留接口 | 输出依赖说明 |
| `/plan` | `/plan` | 仅保留接口 | 输出依赖说明 |
| `/review` | `/review [范围]` | 仅保留接口 | 输出依赖说明 |
| `/agents` | `/agents [子命令]` | 仅保留接口 | 输出依赖说明 |
| `/tasks` | `/tasks` | 仅保留接口 | 输出依赖说明 |
| `/skills` | `/skills [子命令]` | 仅保留接口 | 输出依赖说明 |
| `/plugin` | `/plugin [子命令]` | 仅保留接口 | 输出依赖说明 |
| `/permissions` | `/permissions [子命令]` | 仅保留接口 | 输出依赖说明 |

命令名大小写不敏感，别名归一成规范名，参数是第一个空格之后的原文。不接受参数的命令带参数时报 `CommandError`，未知命令打印后继续循环。新命令沿用这套解析契约。

### 4.2 新增可用命令的实现

`/branch`：不带参数时读取 `SessionManager.get_branch()`，只列出消息条目，按时间顺序编号并显示角色与 60 字预览。带序号时校验范围，用 `SessionManager.fork(entry.id)` 造出新会话，再交给已有的 `_switch_session()` 退订旧会话、释放旧会话、装配新会话并重新订阅。原会话文件保留，新会话头的 `parentSession` 指回原文件。内存会话使用 `fork` 的内存分支，同样可以切换。

`/export`：从 `session.agent.state.messages` 读取转录，只导出 `UserMessage`、`AssistantMessage`、`ToolResultMessage` 三类，跳过系统提示词与自定义消息。文本用 `content_text()` 提取，文件头写入会话文件、工作目录、模型与消息数。给了路径就按会话 `cwd` 解析相对路径；没给路径时用 `<cwd>/braid-export-<日期>-<微秒>.md`，微秒避免同一秒内两次导出覆盖。写文件失败时打印错误行，不中断 REPL。

`/effort`：不带参数时显示当前思考级别与 `get_supported_thinking_levels()` 给出的模型档位。带参数时校验七档 `off/minimal/low/medium/high/xhigh/max`，调用 `AgentSession.set_thinking_level()`。该方法按模型声明钳制级别并写入 `thinking_level_change` 条目；命令读取实际生效值，钳制发生时说明原因。非法档位打印可选项，不改动会话。

`/diff`：执行只读命令 `git -C <cwd> diff --no-color`。命令文本先回显，外部进程用 `asyncio.create_subprocess_exec` 启动，`asyncio.timeout(10)` 约束耗时；超时或 `Ctrl+C` 时终止并等待子进程退出。退出码非 0 时把 `git` 的第一行错误打印出来。差异最多显示 200 行并说明总行数，没有改动时打印一行提示。这个动作没有改动 agent 执行层，差异数据来自工作树。

`/hooks`：当前版本没有独立的 hook 配置文件，命令打印这条事实、`ExtensionRunner.names` 给出的已装载扩展，以及与 `extensions/api.py` 的 `ExtensionEventName` 一致的七个事件名。属于只读展示。

`/mcp` 保持原来只读状态视图，新增一行说明：连接、断开与重连尚未接线，服务器由启动参数与 `mcp.json` 决定。

### 4.3 仅保留接口的指令

这 11 条命令全部登记在 `SPECS`，可以解析、补全、带参数，出现在 `/help` 的预留接口分组里。执行时调用 `_cmd_reserved()`，统一输出 `/<名字> 只保留指令接口：<note>`。参数不会被误当成提示发给模型，也不会产生会话条目。

| 命令 | 缺失的能力 | 需要改动 agent 执行层的原因 | 依赖 |
|---|---|---|---|
| `/rewind` | 检查点、文件快照、会话树回退 | 回滚要在编辑前后保存文件状态，并与会话分支切换合成一次原子操作 | S38 检查点与撤销 |
| `/init` | 生成项目规则文件的草稿 | 开发计划要求独立模型请求生成规则，结果作为自定义条目保存，不进入主会话转录 | S35 项目规则与 `/init` |
| `/memory` | 项目记忆文件读写与管理 | 用户明确说明项目未实现记忆相关功能，本次只保留管理入口 | 记忆功能 |
| `/btw` | 不写入会话历史的 side question | 需要一次独立模型请求，复用当前上下文又不写主会话转录，属于 `AgentSession` 的请求编排 | 独立请求通道 |
| `/plan` | 计划模式与计划审阅 | 进入计划需要改变 run 的执行策略与工具许可 | S39 计划与任务 |
| `/review` | 独立代码审查请求 | 审查请求或子代理会发起新的一轮 Agent run | S40 子代理 |
| `/agents` | 子代理清单与切换 | 需要子会话装配与运行状态 | S40 子代理 |
| `/tasks` | 后台任务注册与查看 | 需要后台 run 的注册表与生命周期 | S40 子代理 |
| `/skills` | Skills 发现、加载与列出 | 需要技能目录扫描与提示词注入 | S42 Skills |
| `/plugin` | 插件安装、启用与停用 | 需要插件注册表与生命周期 | 插件管理 |
| `/permissions` | 权限规则查看与修改 | 需要权限判定接口与失败关闭策略 | S36 权限引擎 |

`/context`、`/model`、`/mcp` 是用户清单里已经存在的命令，本次保留原实现；`/context` 的上下文占用查看、`/model` 的模型切换都由现有会话接口完成。

### 4.4 帮助与补全

`_cmd_help()` 按 `status` 分成「可用命令」「预留接口」「扩展命令」三组，组内顺序沿用 `SPECS` 顺序。`cli.py` 的补全候选直接读取 `SPECS` 的名字，新增命令自动进入 `prompt_toolkit` 的行首补全。扩展命令仍由 `_extension_specs()` 合并，内建命令与别名优先，冲突只提示一次。

## 5. Python 文件映射

| 文件 | 改动 |
|---|---|
| `packages/braid-coding-agent/src/braid_coding_agent/cli.py` | 新增 `mode_explicit` 与默认交互判定；更新模块说明、`USAGE` 与示例 |
| `packages/braid-coding-agent/src/braid_coding_agent/modes/repl_commands.py` | `CommandSpec` 增加 `status`、`note`；`SPECS` 扩到 25 条；新增 `reserved_spec()` |
| `packages/braid-coding-agent/src/braid_coding_agent/modes/repl.py` | 分发预留接口与 5 条新增可用命令；`/help` 分组；`/mcp` 补充管理边界说明 |
| `packages/braid-coding-agent/tests/repl/test_commands.py` | 更新命令表集合断言，新增 20 组解析用例与 `status`/`note` 契约 |
| `packages/braid-coding-agent/tests/repl/test_extended_commands.py` | 新增：帮助分组、11 条预留接口、`/effort`、`/export`、`/diff`、`/branch`、`/hooks` 的行为测试 |
| `tests/cli/test_cli_entry.py` | 新增：四种启动方式与显式 `--mode text` 的进程级测试 |
| `tests/cli/test_print_mode.py` | 无提示报错用例改为显式 `--mode text` |
| `README.md` | 命令行小节、功能现状表、命令分组说明 |
| `docs/learning/README.md` | 索引新增本任务文档 |

`braid_ai`、`braid_agent`、`session/`、`mcp/`、`render/`、`braid_tui` 的源码没有改动。

## 6. 提炼出的 Agent 知识

命令表是解析、补全、帮助与分发的单一事实源。`SPECS` 增加状态字段后，预留接口成为一等公民：它们有规范名、用法、参数规则与依赖说明，执行路径明确，不会退化成「把 `/xxx` 当提问发给模型」。命令表与分发分支的一致性由 `test_specs_cover_every_command_the_repl_dispatches` 约束。

默认通道的判定依据是「用户有没有显式选择」。`mode` 默认 `"text"` 既服务默认交互也服务显式单发，只看 `mode` 无法区分两者；`mode_explicit` 把用户意图变成一个独立事实，`--mode text` 的旧契约因此得以保留。

只读外部命令同样需要进程边界。`git diff` 在 REPL 里运行时，命令回显提供审计线索，超时与 `Ctrl+C` 都收掉子进程，输出行数设置上限。REPL 的命令不经过 `session.prompt()`，因此没有会话事件可以承载这些状态，命令自己负责把它们变成可读的行。

导出对话读取 `agent.state.messages` 这份权威转录。渲染器会折叠工具摘要、截断长输出、写状态行，从屏幕内容重建对话会丢信息。

预留接口的执行结果是一行说明，包含缺失能力与依赖切片。用户看到的是「这条命令现在能做什么、还缺什么」，后续切片接线时可以替换 `_cmd_reserved()` 的分发，命令名与参数契约保持不变。

## 7. 验证命令与真实结果

### 7.1 改动前的红色测试

先补充测试再改实现，第一次运行确认新增契约全部失败：

```bash
uv run pytest -q packages/braid-coding-agent/tests/repl/test_commands.py \
    packages/braid-coding-agent/tests/repl/test_extended_commands.py \
    tests/cli/test_cli_entry.py
```

输出：`43 failed, 33 passed in 2.09s`。

### 7.2 最小相关测试

```bash
uv run pytest -q packages/braid-coding-agent/tests/repl/ tests/cli/test_cli_entry.py
```

输出：`138 passed in 2.58s`。

```bash
uv run pytest -q tests/cli/test_cli_entry.py tests/cli/test_print_mode.py tests/cli/test_repl.py
```

输出：`32 passed in 9.75s`。

### 7.3 静态检查与图谱

```bash
uv run ruff check .            # All checks passed!
uv run ruff format --check .   # 242 files already formatted
uv run pyright                 # 0 errors, 0 warnings, 0 informations
graphify extract . --code-only # 6756 nodes, 19494 edges, 225 communities
```

`graphify update .` 在当前环境返回 `EEXIST: mkdir 'graphify-out'`，按索引约定换用 `graphify extract . --code-only` 重建成功。`tests/test_provenance.py` 随后通过。

### 7.4 完整验证

```bash
TMPDIR=/Users/roy/Workspace/.braid-verify-tmp make verify
```

输出：

```text
uv run ruff check .            -> All checks passed!
uv run ruff format --check .   -> 242 files already formatted
uv run pyright                 -> 0 errors, 0 warnings, 0 informations
uv run pytest -q               -> 1398 passed, 40 deselected in 65.89s
```

`40 deselected` 是默认排除的 `network` 标记用例。真实 provider 测试本次没有运行，全部验证使用 faux 脚本与临时 git 仓库，没有发出付费请求。

### 7.5 执行环境的临时目录限制

当前执行环境对系统临时目录的 `mkdir(exist_ok=True)` 会抛出 `EEXIST`（WorkBuddy 沙箱文件操作代理）。不带 `TMPDIR` 运行 `uv run pytest -q` 时，115 个使用 `tmp_path` 的用例在 fixture 阶段报错，另有 `test_provenance.py` 在重建图谱之前失败：`1 failed, 1282 passed, 40 deselected, 115 errors in 48.20s`。

把 `TMPDIR` 指向项目内 `.scratch/` 会让 `load_project_context_files` 向上遍历时读到仓库根的 `AGENTS.md`，也让 `git -C <临时目录> diff` 找到仓库根的 `.git`，对应 8 个用例失败。把 `TMPDIR` 指向项目外的 `/Users/roy/Workspace/.braid-verify-tmp` 后，上述两类干扰都消失，完整 `make verify` 通过。这些失败来自临时目录位置，与源码改动无关。

## 8. 尚未覆盖的场景与已知限制

- `/diff` 只显示已跟踪文件的未暂存改动，未跟踪文件与已暂存改动不在这条命令里。它读取的是整个工作树，包含在别的目录里产生的改动。
- `/export` 导出文本内容，图片附件、思考块与工具调用参数不写入 Markdown；系统提示词与自定义消息被跳过。
- `/branch` 的序号来自当前活动分支上的消息条目，切换会话或压缩上下文之后序号会重新计算。
- `/effort` 的请求级别会被模型声明的档位钳制，命令显示钳制后的实际值。
- `/mcp` 只有状态视图，连接、断开与重连没有接线。
- 11 条预留接口不产生任何执行动作，它们对应的能力落在 S35、S36、S38、S39、S40、S42 与记忆功能里。
- 默认交互启动改变了「`braid` 无参数」的旧行为：旧版本返回退出码 1 并提示缺少提示，新版本打开会话界面。显式 `--mode text` 保留旧行为。
- `/diff` 的 `Ctrl+C` 取消命令执行期间会终止 `git` 子进程，此时 REPL 继续接受输入；空闲时的 `Ctrl+C` 退出语义不变。
- `/help` 的列表按字符数填充，含中文的 usage 在等宽终端里会错列。命令列表的对齐属于第二阶段界面美化范围。

## 9. 第二阶段的接口约定

界面美化尚未开始。后续设计会复用现有的 `StreamRenderer`（`write_line`、`notice`、`warning`、`error`、`status_line`）、`ReplOptions` 与 `PromptToolkitInput`，命令展示从 `SPECS` 读取分组信息。设计稿与可预览 demo 会先给出，审查通过后再把渲染改动集成进项目，本阶段保留的命令名、参数与输出契约不变。
