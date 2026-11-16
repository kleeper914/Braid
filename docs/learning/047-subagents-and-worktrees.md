# 子代理与工作树：把长任务拆成独立上下文（S40）

本切片对应 `plan/2026-10-30-maturity-roadmap.md` 的 S40。目标是把长任务拆成多个独立上下文，减少主会话上下文膨胀，并支持并行只读探索与后台工作树隔离。

---

## 1. 改动前的现状与流程

S40 之前，`Agent` 与 `AgentSession` 已经支持多实例与独立转录，产品层缺的是按名字查定义、`task` 工具、独立会话文件、结果汇总与任务登记表。已有基础来自前面四个切片：

| 切片 | 留下的能力 | 本切片用到的位置 |
|---|---|---|
| S34 | `AgentConfig` 六层合并、未知字段报错 | 新增 `[agents]` 表，沿用 `_merge_document` 的形状 |
| S36 | `PermissionEngine` 的四种模式与 `evaluate_rules` | 子会话独立引擎、权限模式钳制 |
| S38 | `GitWorkspace.add_worktree/remove_worktree/worktrees` | 后台任务的目录隔离 |
| S39 | `follow_up` 队列与 `_handle_post_agent_run()` 的续跑判定 | 后台结果的汇合点 |

三处对实现形状起了决定作用：

1. `cli.py:build_session(target, *, compaction=False)` 是唯一「给一个 `SessionManager`，还一个完整 `AgentSession`」的闭包。REPL 的 `/clear`、`/resume` 与 RPC 的 `new_session` 都复用它。子代理装配写进同一个闭包，参数分叉一次就会让父子行为悄悄不一致。
2. `session/agent_session.py:_handle_post_agent_run()` 的最后一行是 `return not self._abort_requested and self._agent.has_queued_messages()`，注释写着「`agent_end` 订阅者可能刚排了新消息」。S24 的未验证改动追问已经用过这条路径。
3. `AgentToolResult.usage` 的注释写着「工具自身的用量……不进主对话的 token 统计」，`SessionRecorder.record()` 也只对 `AssistantMessage` 累加用量。独立账单有现成的落点。

## 2. 对比来源

检索与读取日期 2026-11-15，全部为官方页面。标 † 的两页直接抓取返回 `Forbidden`，对应事实来自该页在检索结果里返回的正文摘录。

| 产品 | 页面 | 借鉴的设计点 |
|---|---|---|
| Claude Code | [Create custom subagents](https://code.claude.com/docs/en/sub-agents) | 独立上下文窗口、Markdown + frontmatter、项目级覆盖用户级、内置 Explore 与 general-purpose 的工具分工 |
| OpenAI Codex | [Subagents](https://developers.openai.com/codex/subagents) † | `[agents] max_depth` 默认 1、`max_threads` 并发上限、自定义代理 TOML 必填字段、并行结果汇总、沙箱继承 |
| OpenAI Codex | [Worktrees](https://developers.openai.com/codex/app/worktrees) † | 工作树用于并行会话、要求 Git 仓库、分支只能在一处检出 |
| OpenCode | [Agents](https://opencode.ai/docs/agents/) | `mode` 三档、子会话全新上下文、`steps` 上限、`permissions` 顺序匹配、General 不能派生子代理 |
| Git | [git-worktree](https://git-scm.com/docs/git-worktree) | linked worktree 语义、`-b` 从 HEAD 建分支、`--porcelain` 稳定输出 |

三家共同点：定义放在目录里并有覆盖顺序；子代理作用域限制在独立上下文；嵌套深度与并发数量都有上界；并行任务需要文件隔离。本切片按这四条实现，并把「结果回传」做成一次确定性的汇合。

## 3. Python 文件映射

新增文件：

| 文件 | 职责 |
|---|---|
| `subagents/__init__.py` | 只有模块说明，不导入子模块，切断 `tools` 与 `session` 包之间的循环依赖 |
| `subagents/settings.py` | `SubagentSettings`（深度、并发、超时）、`SubagentSpec`、`clamp_permission_mode()` |
| `subagents/contract.py` | `task` 工具名、JSON Schema、工具描述模板与提示词常量，零 `braid_coding_agent` 依赖 |
| `subagents/definitions.py` | 两份内置定义、TOML frontmatter 解析、内置 → 全局 → 项目三层覆盖 |
| `subagents/registry.py` | `SubagentTask`、`SubagentRegistry`、并发上限、后台 `asyncio.Task` 句柄 |
| `subagents/worktree.py` | 工作树建立、`git add -A -N` + `git diff` 的 diff 收集 |
| `subagents/runtime.py` | `SubagentRuntime`：装配接线、执行、取消、超时、结果回传 |
| `tests/subagents/test_definitions.py` | 定义解析的三层覆盖与六类失败关闭 |
| `tests/subagents/test_registry.py` | 登记表状态、并发上限、等待与取消 |
| `tests/subagents/test_worktree.py` | 真实 git 命令下的两条工作树与 diff 隔离 |
| `tests/subagents/test_subagent_runtime.py` | 独立会话、用量隔离、权限拒绝、深度、失败、后台并行 |
| `tests/test_config_subagents.py` | `[agents]` 的默认值、逐字段覆盖与越界校验 |
| `tests/cli/test_subagents.py` | CLI 端到端：事件流、会话文件、`/agents`、`/tasks`、RPC `get_agents` |
| `tests/cli/test_subagents_live.py` | 真实端点实测，硬上限 5 次模型请求 |
| `fixtures/scripts/s40_*.json` | 四份 faux 响应脚本 |

修改文件：

| 文件 | 改动 |
|---|---|
| `config.py` | 新增 `_AGENTS_KEYS`、`_merge_subagents()`、`AgentConfig.subagents`，`_merge_document` 与 `_build_config` 各多一项 |
| `tools/__init__.py` | `TASK_TOOL_NAMES`，`BUILTIN_TOOL_NAMES` 从九个变十个，两张提示词表登记 `task` |
| `cli.py` | 启动期 `load_definitions()`；`build_session` 增加 `spec / child_cwd / depth`；新增 `spawn_child`、`SubagentRuntime` 装配；`Repl` 与 `RpcServer` 接运行时；外层 `finally` 等齐后台任务 |
| `modes/repl_commands.py` | `/agents` 与 `/tasks` 从 `reserved` 改成 `ready` |
| `modes/repl.py` | `subagents` 构造参数、`/agents`、`/tasks`、`/agents switch`、状态行的后台计数 |
| `modes/rpc.py` | `subagents` 构造参数与 `get_agents` 命令 |
| `modes/repl.py` 等既有测试 | 工具数量 9 → 10、reserved 集合去掉两条命令并补一条运行时缺失的断言 |
| `docs/user_docs/plan-and-questions.md` | 状态行示例里的工具数量同步 |

事件协议没有新增类型。`SessionEvent` 联合与 `session_event_to_wire()` 的穷举分支都没动，JSON / RPC / 终端三种界面的事件顺序保持原样。

## 4. 设计取舍

### 4.1 定义文件用 TOML frontmatter + Markdown 正文

系统提示词通常有多行。写进 TOML 的多行字符串，每改一段都要与引号和缩进较劲；正文原样保留更适合写提示词。frontmatter 用标准库 `tomllib` 解析，正文按 `+++` 分隔符取出，没有自己实现格式解析器。字段白名单、工具名合法性、权限模式、名称正则、正文非空全部在 `parse_definition()` 里就地报错，错误文本带文件路径。

### 4.2 一份装配闭包服务父子两种会话

`build_session` 只多三个可选参数：`spec`、`child_cwd`、`depth`。`spec` 为空按命令行参数装主会话；给了定义就按定义装子会话。子会话的差别集中在六处：工具白名单、`custom_prompt`、模型覆盖、`max_turns`、`permission_engine` 的模式与批准通道、没有检查点 / 压缩 / 扩展 / 计划。写在同一个函数里，是因为工具集、权限、提示词与时钟只要错开一次，子代理的行为就会悄悄和主会话不一致。

子代理的 `approval` 设为 `None`，`PermissionEngine._ask()` 在通道缺失时返回 `deny`。深度到上限时不追加 `task` 工具，模型连声明都看不到。

### 4.3 汇合点选在主会话的 `agent_end`

后台任务完成时逐个注入 `follow_up`，会让同一批结果分几次进入转录，顺序取决于网络快慢，测试无法复现。运行时给第 0 层会话订阅 `AgentEndWithRetryEvent`：等到 `will_retry=False` 的那一次，先 `wait_all()` 等齐全部后台任务，再把未通知过的结果一次注入。会话层的 `_handle_post_agent_run()` 读到队列非空就 `continue_()`，主代理在同一次 `prompt()` 里汇总所有 diff。

`bind()` 只订阅第 0 层会话。子会话若也订阅并在自己的 `agent_end` 里调 `wait_all()`，它会等到正在跑自己的那个后台任务，形成自等待死锁。所有后台结果统一在顶层父会话汇合，嵌套派生出来的任务也一样。

`_notified` 集合记录已注入的任务号，自动重试期间带 `will_retry=True` 的事件被跳过。

### 4.4 用量独立，不挂 `AgentToolResult.usage`

`AgentToolResult` 有 `usage` 字段可填，填上也不会进主对话统计。本切片仍然选择留空，把子代理用量放进 `details`、结果文本与登记表。理由是让四层边界都保持单向：子转录、子会话文件、子记录器、`toolResult` 消息本身都不携带能被引擎累加的用量对象。测试直接断言父会话 `agent_settled.usage.totalTokens` 等于父助手消息之和。

### 4.5 工作树目录放在全局 agent 目录

放进项目目录会让工作树出现在父仓库的 `git status` 里，等于把隔离产物混回被隔离的对象。目录固定在 `<agent_dir>/worktrees/<task_id>`，分支名 `braid/<task_id>`，每个任务独占一条分支。工作树不自动清理，任务结束后留给用户查看，`/worktree remove` 能收尾。

`collect_diff()` 先跑 `git add -A -N` 再取 `git diff`。只跑 `git diff` 会漏掉子代理新建的文件，父代理会以为子代理什么都没做。

### 4.6 失败关闭的分支

定义文件损坏在启动期报错退出；后台并发到上限返回 `is_error`；不是 Git 仓库、没有提交、分支名冲突都由 git 的错误变成 `is_error`，没有退回共享工作目录执行的分支；子代理超时先 `abort()` 再 `dispose()`；父 run 取消由 `_watch_cancel()` 轮询 `CancelToken` 传给子会话。`_execute_task()` 的 `finally` 一定退订、取消看守任务、释放子会话。

### 4.7 测试文件命名

包内测试目录 `tests/subagents/` 里最初用 `test_runtime.py`，与 `tests/mcp/test_runtime.py` 同名，`make verify` 收集时报 `import file mismatch`。改名成 `test_subagent_runtime.py` 后通过。这是本仓库 `pytest` 导入模式下的已知约束。

## 5. 提炼出的 Agent 知识

**上下文隔离是四件独立的事。** 独立的 `Agent.state.messages`、独立的 `SessionManager` 文件、独立的 `SessionUsage`、独立的工具集与权限引擎。只做第一件就能让模型看不到子代理的过程，账单、审计与权限边界仍然会混在一起。

**并行带来顺序问题，需要在协议里找汇合点。** 并发执行让耗时变短，也让完成顺序不确定。本切片把汇合点放在已有的 `agent_end` 事件上，用一次等待换回确定的转录顺序。队列、`queue_update` 事件与 `continue_()` 都是现成机制，内核因此不用新增「后台任务完成」事件类型。

**深度与权限都要防止逐级放大。** 深度上限挡住无限扇出，权限钳制挡住「只读父会话派生可写子代理」。两道闸门分别放在装配期与执行期，前者让模型看不到能力，后者挡住绕过工具层的直接调用。

**错误是数据。** 子代理的所有可预期失败都变成 `is_error` 工具结果，主循环保持直线逻辑。超时与取消的清理放在 `finally`，子会话也会写出 `aborted` 消息，失败过程可复盘。

**文件隔离的粒度由并发决定。** 同步任务跑在父工作目录里是安全的，父循环此刻停着。后台任务与父循环并发，两个后台任务之间也并发，需要工作树级别的目录隔离，`git diff` 同时充当交付物。

## 6. 验证命令与真实结果

本机 `pytest` 需要把 `TMPDIR` 指到项目外的目录，下面每条命令都用一个新的临时目录。

静态检查：

```text
$ uv run ruff check .
All checks passed!
$ uv run ruff format --check .
328 files already formatted
$ uv run pyright
0 errors, 0 warnings, 0 informations
```

本阶段单元测试：

```text
$ TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s40-final-unit-XXXXXX)" uv run pytest -q packages/braid-coding-agent/tests/subagents packages/braid-coding-agent/tests/test_config_subagents.py
........................................................................ [100%]
52 passed in 2.94s

$ TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s40-final-cli-XXXXXX)" uv run pytest -q tests/cli/test_subagents.py
.............                                                            [100%]
13 passed in 4.54s
```

旧契约更新后的回归：

```text
$ TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s40-regress-XXXXXX)" uv run pytest -q tests/cli/test_plan_mode.py tests/cli/test_session_status_protocol.py packages/braid-coding-agent/tests/repl/test_commands.py packages/braid-coding-agent/tests/repl/test_extended_commands.py
........................................................................ [ 83%]
..............                                                           [100%]
86 passed in 8.24s
```

全量验证：

```text
$ TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s40-final-XXXXXX)" make verify
uv run ruff check .
All checks passed!
uv run ruff format --check .
328 files already formatted
uv run pyright
0 errors, 0 warnings, 0 informations
uv run pytest -q
...........................................................ssss. [ 64%]
................................................................ [100%]
SKIPPED [1] packages/braid-coding-agent/tests/sandbox/test_sandbox_enforcement.py:51: 本机没有可用的内核沙箱后端：sandbox-exec 探测失败：sandbox-exec: sandbox_apply: Operation not permitted
SKIPPED [1] packages/braid-coding-agent/tests/sandbox/test_sandbox_enforcement.py:59: 本机没有可用的内核沙箱后端：sandbox-exec 探测失败：sandbox-exec: sandbox_apply: Operation not permitted
SKIPPED [1] packages/braid-coding-agent/tests/sandbox/test_sandbox_enforcement.py:68: 本机没有可用的内核沙箱后端：sandbox-exec 探测失败：sandbox-exec: sandbox_apply: Operation not permitted
SKIPPED [1] packages/braid-coding-agent/tests/sandbox/test_sandbox_enforcement.py:30: 本机没有可用的内核沙箱后端：sandbox-exec 探测失败：sandbox-exec: sandbox_apply: Operation not permitted
1903 passed, 4 skipped, 52 deselected in 194.99s (0:03:14)
```

四条 skip 来自本机没有可用的内核沙箱后端，52 条 deselected 是 `network` 标记的真实端点测试。

真实端点实测，使用 `.env` 里的 `DEEPSEEK_API_KEY`，模型 `deepseek/deepseek-flash`，`--max-tokens 300`，主代理 `--max-turns 2`，子代理 `max_turns = 3`，测试内 `MAX_REQUESTS = 5` 硬上限：

```text
$ TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s40-live2-XXXXXX)" uv run --env-file .env pytest tests/cli/test_subagents_live.py -m network -q -s
[live] 主代理 + 子代理共 4 次模型请求（上限 5）
[live] 子代理用量 {'input': 879, 'output': 285, 'totalTokens': 1804}
[live] 子会话文件 /Users/roy/Workspace/ppi-tmp/s40-live2-VUI1Pm/tmpwuwi6fmz/home/agent/subagents/task-1/2026-11-15T14-03-40-382Z_74a81f78-94bd-4bf2-9d9d-feb0be17078a.jsonl
[live] task 工具结果 [{'type': 'text', 'text': '子代理任务 task-1（explore）· 状态 completed\n摘要：我已读取 …/notes.txt，下面是文件内容和行数：…\n关键文件：notes.txt\n子代理用量：输入 879 · 输出 285 · 合计 1804 tokens（独立账单）\n子会话文件：…'}]
.
1 passed in 6.14s
```

四次请求分别是主代理的 `task` 调用、子代理的 `read` 调用、子代理的结论、主代理的最终回答。`totalTokens` 与 `input + output` 不相等，属于 DeepSeek 端点 usage 的口径，Braid 原样累加，不做二次推算。

实测第一次运行在模型选择阶段退出，错误是 `未知模型: deepseek/deepseek-chat（可用: deepseek/deepseek-flash, deepseek/deepseek-v4-pro）`。那次没有发出任何模型请求；改用目录里的 `deepseek-flash` 后通过。

## 7. 尚未覆盖的场景与已知限制

- 登记表只在进程内存活。进程退出后任务号与汇总结果消失，可查的是子会话文件与工作树目录。
- 后台任务要求当前目录是至少有一次提交的 Git 仓库。非 Git 目录直接返回 `is_error`，没有退化成共享目录执行的分支。
- 子代理不继承父会话的 MCP 工具与文件扩展，工具白名单是唯一边界。
- 子代理不装配检查点，也不启用自动压缩，靠 `max_turns` 与 `timeout_seconds` 收口。
- 同时启用操作系统沙箱时，沙箱的白名单工作区仍是主工作目录。子代理在工作树里通过 `bash` 写文件会被沙箱拒绝，文件工具的写操作走权限引擎那条判定链。
- `follow_up` 注入会让主代理在收尾时多一次模型请求，请求预算需要一并考虑。
- 工作树不自动清理，需要用户用 `/worktree remove <路径>` 收尾。
- 真实端点实测只覆盖同步前台任务一条链路。后台工作树的端到端回归用 faux 脚本与真实 git 命令完成，没有在真实端点上重复消耗请求。
