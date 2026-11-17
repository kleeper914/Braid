# 子代理与工作树：上下文隔离、并行调度与结果回传

本文面向准备 Agent Harness 岗位面试的读者。它回答一组问题：**主代理派出子代理之后，系统里发生了什么；父会话为什么不会被子代理撑满；后台任务的结果怎么回到主代理；两个并行任务为什么不会互相覆盖文件。** 所有结论都对应本仓库 `packages/` 下的 Python 源码，文中给出具体文件、类名与函数名，方便对照阅读。

阅读本文需要知道 Agent Loop 的基本形状。第一次接触本仓库的读者先看 [Agent Loop 完整流程详解](./braid-agent-loop.md)，再回来读这一篇。

---

## 1. 对比来源

本文引用以下官方页面，检索与读取日期为 2026-11-15。表格里每条能力都来自页面里明确写出的描述，不含第三方评测与厂商宣传数字。

| 产品 | 页面 | 本文用到的内容 |
|---|---|---|
| Claude Code | [Create custom subagents](https://code.claude.com/docs/en/sub-agents) | 独立上下文窗口、Markdown + frontmatter 定义、文件层级、内置代理、工具限制 |
| OpenAI Codex | [Subagents](https://developers.openai.com/codex/subagents) † | `[agents]` 参数、内置代理、并行汇总、沙箱继承 |
| OpenAI Codex | [Worktrees](https://developers.openai.com/codex/app/worktrees) † | 工作树用于并行会话、分支只能在一处检出 |
| OpenCode | [Agents](https://opencode.ai/docs/agents/) | `mode` 三档、子会话、`steps` 上限、权限列表、内置代理 |
| Git | [git-worktree](https://git-scm.com/docs/git-worktree) | 主工作树与关联工作树、`-b` 语义、`--porcelain` 输出 |

† 这两页直接抓取返回 `Forbidden`。标了 † 的条目来自该页在检索结果里返回的正文摘录，引用时按摘录原文表述，未读到全文的部分不写入本文。

三家里反复出现同一组设计约束，本仓库的 S40 切片按这组约束实现：

- 子代理在**自己的上下文**里工作，主会话只拿到结论。Claude Code 原文是 "Each subagent runs in its own context window with a custom system prompt, specific tool access, and independent permissions"，并且 "Use one when a side task would flood your main conversation with search results, logs, or file contents you won't reference again"。
- 定义放在目录里，项目级覆盖用户级。Claude Code 把 `.claude/agents/` 排在 `~/.claude/agents/` 之前；OpenCode 把 `.opencode/agents/` 与 `~/.config/opencode/agents/` 并列；Codex 用 `.codex/agents/` 与 `~/.codex/agents/` 下的 TOML 文件。
- 嵌套深度与并发数量都有上界。Codex 的 `agents.max_depth` 默认 1，"root session starts at 0"，文档明确写着 "Raising this value can turn broad delegation instructions into repeated fan-out"；`agents.max_threads` 默认 6。
- 并行任务需要文件隔离。Codex 的 worktree 文档写着 "Worktrees let Codex run multiple independent chats in the same project without interfering with each other"，并说明 "Git only allows a branch to be checked out in one place at a time"。

---

## 2. 全景：子代理在五层结构里的位置

Braid 的五层依赖方向是 `braid-ai ← braid-agent ← braid-coding-agent ← 接口层`。子代理没有新增一层，它复用同一套 `Agent` 与 `AgentSession`，只是**重新装配一遍**。

```mermaid
flowchart TB
    subgraph L5["接口层"]
        A["REPL /agents /tasks<br/>RPC get_agents"]
    end
    subgraph L4["编排层"]
        B["主 AgentSession<br/>父会话文件 · 父用量账单"]
        C["SubagentRuntime<br/>登记表 · 汇合点"]
        D["子 AgentSession<br/>独立会话文件 · 独立用量"]
        E["GitWorkspace<br/>git worktree add -b"]
    end
    subgraph L3["Agent 内核"]
        F["主 Agent + run_agent_loop"]
        G["子 Agent + run_agent_loop"]
    end
    subgraph L2["模型边界"]
        H["Models / Provider<br/>父子共用同一份凭证与端点"]
    end
    subgraph L1["工具"]
        I["父工具集<br/>10 个内建工具"]
        J["子工具集<br/>由定义白名单给出"]
    end

    A -->|"读登记表"| C
    B -->|"task 工具调用"| C
    C -->|"spawn_child → build_session"| D
    C -->|"后台任务建工作树"| E
    B --> F
    D --> G
    F --> H
    G --> H
    F --> I
    G --> J
    C -->|"agent_end 等齐 → follow_up"| B
    D -->|"摘要 / 路径 / diff"| C
```

三个位置值得先记住。

- **装配闭包** `cli.py:build_session()` 同时负责主会话与子会话。给它一个 `SubagentSpec` 就装出独立上下文，不给就装主会话。
- **运行时** `subagents/runtime.py:SubagentRuntime` 管登记表、执行、取消与结果回传，不实现循环。
- **汇合点**是主会话的 `agent_end` 事件。后台任务在这里等齐，再以 `follow_up` 把结果送回主代理。

事件协议没有新增类型。JSON 模式、RPC 与终端三种界面继续消费同一套 `SessionEvent` 顺序，后台结果借用已有的 `follow_up` 队列与 `queue_update` 事件。

---

## 3. 先认识几个名词

### 3.1 父会话、子会话与深度

父会话是用户直接对话的那一个 `AgentSession`，深度为 0。`task` 工具派生的会话深度为 1。配置 `[agents] max_depth` 默认 1，最多允许调到 2。深度到上限的会话连 `task` 工具都不装配，模型看不到这条能力。

Codex 文档把根会话记作 0 层、`max_depth` 默认 1，含义与本仓库一致：默认允许一层派生，禁止更深的递归扇出。

### 3.2 独立转录与独立账单

每个子会话持有新的 `SessionManager`、`Agent`、`PromptBuilder`、`PermissionEngine` 与 `SessionUsage`。子会话文件落在 `<agent_dir>/subagents/<task_id>/`，文件头里的 `parentSession` 指向父会话文件。父转录里没有子代理的任何一条消息，父用量账单里没有子代理的任何一次请求。

### 3.3 前台任务与后台任务

`task` 的三个参数是 `agent`、`prompt`、`run_in_background`。缺省走前台：工具调用里等子代理跑完，`AgentToolResult` 直接带结论。设为 `true` 走后台：先建 Git 工作树，立刻返回任务号，子代理在独立工作树里跑，结果在本次运行收尾时回到主会话。

### 3.4 登记表

`subagents/registry.py:SubagentTask` 是一条任务记录，字段包括任务号、代理名、原始 prompt、状态、工作树路径、分支、子会话文件、摘要、关键文件、diff、独立用量、耗时与错误文本。`SubagentRegistry` 是这些记录的容器，同时保存后台任务的 `asyncio.Task` 句柄。

---

## 4. 定义文件与三层覆盖

一份代理定义是 Markdown 文件，TOML frontmatter 写参数，正文写系统提示词：

```markdown
+++
name = "reviewer"
description = "只读审阅：找出改动里的正确性问题"
tools = ["read", "grep", "find", "ls"]
permission_mode = "read-only"
max_turns = 12
+++

你是只读审阅者。只报告能在文件里指出的证据，不要修改任何文件。
```

字段表：

| 字段 | 必填 | 含义 |
|---|---|---|
| `name` | 是 | 小写字母、数字、下划线、连字符；`task` 工具按它查表 |
| `description` | 是 | 一句话用途，出现在 `/agents` 与工具描述里 |
| `tools` | 是 | 工具白名单，取值限于内建工具名（七个编码工具、两个网络工具、`lsp`、`verify`、`format`、`skill`、`task`） |
| `permission_mode` | 是 | `read-only` / `plan` / `accept-edits` / `full` |
| `model` | 否 | `provider/模型 id`；省略时继承父会话模型 |
| `max_turns` | 否 | 子代理的回合上限，缺省 20 |

读取顺序固定为内置定义 → 全局 `~/.braid/agent/agents/` → 项目 `.braid/agents/`，后加载的同名定义整体替换先加载的。`subagents/definitions.py:load_definitions()` 按文件名排序读取，任何一份文件写错都抛 `DefinitionError` 并指出路径，CLI 在连 MCP、建会话之前就转成 `CliError` 退出。

选择 TOML frontmatter 的理由是系统提示词通常有多行。把它塞进 TOML 的多行字符串，每改一段都要与引号和缩进较劲；正文原样保留更适合写提示词。解析 frontmatter 用标准库 `tomllib`，正文按分隔符取出，没有自己实现格式解析器。

内置两份定义写在 `BUILTIN_SPECS` 里：

| 名称 | 工具 | 权限模式 | 回合上限 |
|---|---|---|---|
| `explore` | `read`、`grep`、`find`、`ls` | `read-only` | 16 |
| `general` | 七个编码工具 | `full` | 24 |

这与 Claude Code 的 Explore（"read-only tools; Write and Edit are denied"）和 general-purpose（"every tool available to subagents"）、OpenCode 的 Explore 与 General 是同一组分工。OpenCode 还写明 General "cannot launch more subagents"，对应本仓库的深度闸门。内置定义只列编码工具；`lsp`、`verify`、`format` 也可以在自定义定义里写进 `tools`，但前提是本次运行的配置真的启用了它们（没配置时工具不会被创建，子代理拿到的是"工具不存在"）。

---

## 5. `task` 工具与前台执行路径

`subagents/runtime.py:make_task_tool()` 造出的 `AgentTool` 名字是 `task`，参数 JSON Schema 在 `subagents/contract.py`。它已经进入 `BUILTIN_TOOL_NAMES`，默认工具集从九个变成十个。`--tools` 白名单可以把它摘掉。

一次前台调用的完整顺序：

```mermaid
sequenceDiagram
    participant M as 主 Agent Loop
    participant T as task 工具
    participant R as SubagentRuntime
    participant S as 子 AgentSession
    participant P as Models / Provider

    M->>T: tool.execute(task 参数)
    T->>R: execute(agent, prompt, background=false)
    R->>R: 校验深度 / 定义 / prompt / 取消标志
    R->>R: registry.create 登记 running
    R->>S: spawn_child → build_session(spec, depth=1)
    R->>S: subscribe 收集 tool_execution_start 的路径
    R->>S: child.prompt(prompt) 带 timeout
    S->>P: 子会话自己的模型请求（可多轮）
    P-->>S: 流式事件写入子转录
    S-->>R: prompt 返回
    R->>R: 取最后一条助手文本作摘要
    R->>S: child.dispose()
    R->>R: registry.finish(completed)
    R-->>T: AgentToolResult(摘要 + 路径 + 用量 + 会话文件)
    T-->>M: 一条 toolResult 消息
```

父会话在这一整段里只增加一条 `toolResult` 消息。子代理读过的文件内容、调用过的工具、中途的思考块，全部留在子会话文件里。

结果文本的形状可以从真实端点实测里看到（见第 14 节）：状态、摘要、关键文件、子代理用量、子会话文件路径，五项各占一行。结构化版本放在 `AgentToolResult.details` 里，字段与 `SubagentTask.wire()` 一致。

---

## 6. 用量隔离的四条边界

面试里最常被追问的一条：**子代理的 token 会不会算进主会话的账单？** 本仓库用四条互相独立的边界挡住它。

1. **转录边界**：子会话有自己的 `Agent.state.messages`，父会话的 `state.messages` 从不被子会话写入。
2. **落盘边界**：子会话用自己的 `SessionRecorder` 写自己的 JSONL 文件。
3. **统计边界**：`session/agent_session.py:SessionRecorder.record()` 只在 `AssistantMessage` 到达时调用 `self.usage.add()`；子代理的助手消息根本不会到达父会话的记录器。
4. **工具结果边界**：`AgentToolResult` 有一个 `usage` 字段，文档注释写着「工具自身的用量……不进主对话的 token 统计」。本仓库刻意**不设置**这个字段，把子代理用量放进 `details` 与结果文本，避免任何一处把两笔账合起来。`session/status.py` 累计用量时也只读 `AssistantMessage` 与压缩条目。

父会话的 `agent_settled` 事件里的 `totalTokens`，等于父会话自己所有助手消息 `usage.totalTokens` 之和。`tests/cli/test_subagents.py:test_parent_usage_excludes_the_child_usage()` 直接断言这个等式。

---

## 7. 权限与深度：两道闸门和一次钳制

### 7.1 深度双闸门

- **装配期**：`cli.py:build_session()` 只在 `depth < config.subagents.max_depth` 时把 `task` 工具追加进子会话工具表。深度到上限时，模型连工具声明都看不到。
- **执行期**：`SubagentRuntime.execute()` 再判一次 `owner.depth >= max_depth`，命中就返回 `is_error` 结果。这道闸门服务直接调用运行时的代码路径。

两处都挡住，模型就无法通过提示词把嵌套套出来。Codex 文档对提高 `max_depth` 的说明是 "increases token usage, latency, and local resource consumption"，本仓库把上限硬编码在 `MAX_ALLOWED_DEPTH = 2`，配置里写 0、3 或负数都会在 `config.py:_merge_subagents()` 里报错。

### 7.2 权限模式钳制

`subagents/settings.py:clamp_permission_mode()` 对四种模式排序：`read-only < plan < accept-edits < full`。子会话实际生效的模式取父子两者里更严的那个。

这条规则堵住一类越权：主会话处于 `read-only`，模型派出一份声明 `full` 的自定义代理，借子代理写文件。父会话的工具调用级判定也会挡住 `task` 本身（只读模式只放行四个只读工具），两层一起保证父会话的边界没有被绕过。

子会话的 `PermissionEngine` 装配时把 `approval` 设为 `None`。`permissions/engine.py:PermissionEngine._ask()` 在通道缺失时返回 `deny`，因此子代理遇到 `ask` 判定会按拒绝处理，符合「安全相关默认值失败关闭」。

Codex 文档写着 "Subagents inherit your current sandbox policy" 与 "Codex also reapplies the parent turn's live runtime overrides when it spawns a child"，本仓库的方向与它一致。OpenCode 的做法是子代理用自己的 `permissions` 列表、父代理用 `subagent` 权限控制能派生谁，本仓库把「能派生谁」放在 `task` 工具本身与深度上限。

---

## 8. 后台任务：汇合点为什么选在 `agent_end`

这是整个切片里最容易写错的地方。先看时序：

```mermaid
sequenceDiagram
    participant M as 主 Agent Loop
    participant T as task 工具
    participant R as SubagentRuntime
    participant W as GitWorkspace
    participant S as 子 AgentSession
    participant B as 主 AgentSession 会话层

    M->>T: 两个 task(run_in_background=true)
    T->>R: execute × 2
    R->>W: worktree add -b braid/task-1 / braid/task-2
    R->>R: registry.create × 2，返回任务号
    T-->>M: 两条 toolResult（只有任务号）
    R->>S: 两个后台 asyncio.Task 并发跑
    Note over M,S: 父循环继续自己的回合，子任务并行执行
    M->>B: 内核 run 收尾，发 agent_end
    B->>R: AgentEndWithRetryEvent 分发给订阅者
    R->>R: registry.wait_all() 等齐两个后台任务
    R->>B: session.follow_up(两条结果通知)
    B->>B: _handle_post_agent_run() 读到队列非空
    B->>M: agent.continue_() 续跑一次
    M->>M: 新回合看到摘要与 diff，汇总回答
```

`session/agent_session.py:_handle_post_agent_run()` 的最后一行是 `return not self._abort_requested and self._agent.has_queued_messages()`，注释写着「agent_end 订阅者可能刚排了新消息」。S24 的未验证改动追问也走同一条路径。`Agent.continue_()` 在转录尾部是助手消息时会从 follow-up 队列取出一批注入，于是主代理在同一次 `session.prompt()` 里就能汇总 diff。

汇合点选 `agent_end` 有三条理由。

- **顺序确定**。所有后台结果在一次事件里等齐、一次注入，转录里的先后与网络快慢无关。若改成「每个任务完成就注入」，同一批结果会分几次进转录，测试无法复现。
- **不会自等待**。`SubagentRuntime.bind()` 只订阅第 0 层会话。子会话若也订阅并在自己的 `agent_end` 里调 `wait_all()`，它会等到正在跑自己的那个后台任务，形成死锁。
- **续跑机制现成**。会话层已经有队列检查与 `continue_()`，不需要在内核里新增一个「后台任务完成」事件类型，事件协议因此保持不变。

`_notified` 集合记录已经注入过的任务号。自动重试期间带 `will_retry=True` 的 `AgentEndWithRetryEvent` 会被跳过，只有最后一次收尾才注入，避免同一结果出现两遍。

OpenCode 的子代理 "always run in the background: the parent receives a report when a child goes idle, and again after each later round of work"，Codex 则 "waits until all requested results are available, then returns a consolidated response"。本仓库取的是后者那一次汇总的形状。

---

## 9. Git 工作树：文件隔离怎么成立

`subagents/worktree.py:create_worktree()` 调 `checkpoint/workspace.py:GitWorkspace.add_worktree()`，最终执行的是：

```text
git worktree add -b braid/<task_id> <agent_dir>/worktrees/<task_id>
```

Git 官方文档的原文是 "A git repository can support multiple working trees, allowing you to check out more than one branch at a time"，新建的叫 linked worktree，与主工作树共享 `.git` 元数据，各自有独立的 `HEAD` 与 index。`-b` 从 `HEAD` 新建分支，已存在的分支名会拒绝创建。

每个后台任务独占一个工作树目录与一条 `braid/<task_id>` 分支。子会话的 `cwd` 就是这个目录，它的 `read`、`write`、`edit`、`bash` 全部以它为基准。主工作树保持干净。工作树目录放在 `<agent_dir>/worktrees/` 下。放进项目会让它们出现在父仓库的 `git status` 里。

任务完成时 `collect_diff()` 执行：

```text
git add -A -N
git diff --no-color
git diff --name-only
```

`add -A -N` 只登记「意图添加」，不写内容也不提交。有了它，`git diff` 才会把子代理**新建**的文件列出来。只跑 `git diff` 会漏掉这类改动，父代理会以为子代理什么都没做。

工作树留在磁盘上供用户查看，可以用 `/worktree remove <路径>` 清理。`git worktree remove` 对有未提交改动的工作树会拒绝，这正是想要的：结果还没看过之前不该被自动删掉。

三个失败关闭的分支。

- 当前目录不是 Git 仓库 → `GitWorkspaceError` → `task` 返回 `is_error`，不退回共享工作目录。
- 仓库还没有任何提交 → `git worktree add` 失败 → 同样 `is_error`。
- 分支名冲突 → git 拒绝 → `is_error`。

Codex 的 worktree 文档写着 "Worktrees only work in projects that are part of a Git repository"，本仓库把这个前提变成显式错误。

---

## 10. 取消、超时与失败

| 情形 | 处理 | 父会话看到什么 |
|---|---|---|
| 未知代理名 | `execute()` 早退 | `is_error` 结果，文本列出可用代理 |
| 深度到上限 | `execute()` 早退 | `is_error` 结果，写明当前层数 |
| 定义文件损坏 | 启动期 `DefinitionError` | 进程退出码 1，stderr 带文件路径 |
| 后台并发到上限 | `SubagentLimitError` | `is_error` 结果，写明上限值 |
| 子代理请求超时 | `asyncio.wait_for` + `child.abort()` + `dispose()` | `is_error` 结果，任务状态 `failed` |
| 父 run 被取消 | `_watch_cancel` 轮询 `CancelToken` 并调 `child.abort()` | 子会话写出 `aborted` 消息，父 run 收尾 |
| 子代理内部异常 | `_execute_task` 捕获后 `registry.finish(failed)` | `is_error` 结果带异常类型与消息 |

`_execute_task()` 的 `finally` 一定会退订、取消看守任务、`await child.dispose()`。异常一律转成任务状态与 `is_error` 结果，符合本仓库「错误是数据」的契约：模型看到失败结果后自己决定换工具还是直接告诉用户，循环因此是一条直线。

超时值来自 `[agents] timeout_seconds`，默认 300 秒。Codex 的 `agents.job_max_runtime_seconds` 与 OpenCode 的 `steps` 承担同样的收口作用，前者限制墙钟时间，后者限制模型步数，本仓库两者都有（回合上限来自定义的 `max_turns`）。

---

## 11. 用户怎么看见这个功能

### 11.1 终端交互

REPL 里 `/agents` 列出全部定义（名称、工具、权限模式、模型、描述、来源路径）与任务清单；`/agents <任务号>` 显示该任务的完整结果，包括摘要、关键文件、独立用量、子会话文件与工作树 diff；`/agents switch <会话文件>` 把当前会话切换到子会话，直接读它的完整转录。`/tasks` 只显示任务清单与运行参数。

状态行在有后台任务在跑时追加一段 `后台子代理 N`。`/help` 把 `/agents` 与 `/tasks` 列在可用命令里。

### 11.2 JSON 事件流

一次前台 `task` 调用在 `--mode json` 的输出里只产生一条 `tool_execution_start` 与一条 `tool_execution_end`。`tool_execution_end.result.details` 带完整结构化字段。子代理自己的事件不转发给父订阅者，JSON 事件序列因此保持父会话的形状。

### 11.3 RPC

`get_agents` 命令一次返回 `available`、`agents`、`settings`、`tasks` 四组数据。编辑器或 Web 前端可以用它画一个子代理面板，不需要解析事件流。

### 11.4 会话文件与工作树目录

子会话文件在 `<agent_dir>/subagents/<task_id>/`，文件头 `parentSession` 指向父会话。工作树在 `<agent_dir>/worktrees/<task_id>/`，用 `git diff` 或 `/diff --git` 都能查看。这两份产物留到进程退出之后，便于复盘。

### 11.5 真实使用时的观感

用户在终端输入「把这个仓库的认证逻辑找出来」。模型判断这是一个会读很多文件的任务，调用 `task` 把工作交给 `explore`。终端显示一次 `task` 工具卡片，几秒后卡片里出现一段结论与几个文件路径。主会话的上下文占用几乎没有变化，账单里增加的是主代理自己那两次请求。

若模型同时派出两个后台任务改不同文件，终端立刻显示两个任务号；两个子代理在各自工作树里跑完，主代理在下一次回答里把两份 diff 汇总出来，主工作目录保持原样。用户用 `/agents` 能看到每个任务的会话文件与工作树路径。

---

## 12. 完整例子：一次真实端点调用

实测环境是 DeepSeek 端点、模型 `deepseek/deepseek-flash`，输出预算 300 tokens，主代理回合上限 2，子代理回合上限 3。项目里放一份 `notes.txt`，并在 `.braid/agents/explore.md` 里覆盖内置 `explore`，把工具限制为 `read` 与 `ls`。

主代理收到的指令是「只调用一次 `task`，拿到结果后直接给出最终回答」。实际发生的四次模型请求：

| 次序 | 归属 | 动作 |
|---|---|---|
| 1 | 主代理 | 返回 `task` 工具调用，参数 `agent=explore` |
| 2 | 子代理 | 返回 `read` 工具调用，读 `notes.txt` |
| 3 | 子代理 | 给出中文结论，说明文件有两行 |
| 4 | 主代理 | 给出最终回答 |

子代理用量是输入 879、输出 285、端点自报 `totalTokens` 累计 1804。这个 `totalTokens` 与 `input + output` 不相等，属于端点 usage 的口径，Braid 原样累加并记录，不做二次推算。

`task` 工具结果文本包含状态 `completed`、子代理的完整结论、`关键文件：notes.txt`、独立用量、以及子会话文件绝对路径。父会话的 `agent_settled` 用量只包含主代理那两次请求。

---

## 13. 面试高频问答

**问一：子代理和"开一个新的 Agent 实例"有什么区别？**

`Agent` 与 `AgentSession` 本来就支持多实例，S40 之前的产品层缺的是四件东西：按名字查定义、`task` 工具、独立会话文件、结果汇总与登记表。子代理在这些之上还有工具白名单、权限钳制、深度限制与工作树隔离。单纯 new 一个 `Agent` 只解决上下文隔离，不解决「谁能派生、派给谁、结果去哪、失败怎么办」。

**问二：父会话怎么拿到子代理的结果？**

前台调用把 `AgentToolResult` 直接作为一条 `toolResult` 消息写进父转录。后台调用把结果存在登记表里，等主会话 `agent_end` 时由运行时 `follow_up()` 注入，会话层的收尾循环检测到队列非空就 `continue_()`，主代理在同一次 `prompt()` 里看到全部摘要与 diff。

**问三：为什么用 `follow_up` 复用现有队列？**

`follow_up` 已有队列、注入时机、`queue_update` 事件与续跑机制四件现成的东西。新增事件类型要在 `SessionEvent` 联合、`session_event_to_wire()` 的穷举分支、REPL 渲染与 RPC 客户端四处同步改动，而事件顺序是本项目钉住的契约。复用队列让协议保持不变。

**问四：后台任务的结果会不会丢？**

三层保障：`SubagentRegistry` 保存 asyncio 句柄，避免任务被垃圾回收；`agent_end` 订阅者 `wait_all()` 等齐；`run_cli` 最外层 `finally` 再调一次 `wait_background()`，排在关闭沙箱与 MCP 之前。任务结果同时留在登记表与子会话文件里。

**问五：两个后台任务改同一个文件会怎样？**

不会互相覆盖。每个后台任务在 `git worktree add -b` 出来的独立目录里工作，主工作树与另一个工作树都看不到对方的改动。任务结束时各自返回自己的 `git diff`。把两份改动合到一起需要用户或主代理显式决定，这一步没有自动化。

**问六：只读子代理尝试写文件会被谁拦下？**

两层。定义里的 `tools` 白名单决定它有没有 `write` 工具；`permission_mode = "read-only"` 让 `PermissionEngine.evaluate_rules()` 在模式层直接拒绝所有非只读工具。`tests/cli/test_subagents.py` 里有一份自定义 `reader` 定义，故意把 `write` 放进白名单，验证第二层确实生效，工具结果文本里出现「权限拒绝」。

**问七：子代理能无限派生子代理吗？**

不能。装配期与执行期各有一道深度闸门，配置上限写死为 2，`max_depth` 取 1 或 2。到上限的会话连 `task` 工具声明都没有。权限模式还会被钳制到不宽于父会话，避免出现权限逐级放大。

**问八：子代理失败会拖垮主任务吗？**

不会。可预期失败全部转成 `is_error=True` 的工具结果，模型看到文本后自己决定补救。超时会先 `abort()` 再 `dispose()`，取消会轮询父 run 的 `CancelToken`。子会话的 `finally` 保证退订与释放。

**问九：子代理的用量怎么审计？**

三处互相印证：结果文本与 `details.usage`、登记表里的任务记录、子会话文件里每一条助手消息的 `usage`。父会话账单不包含这些数字，测试里直接断言 `agent_settled.usage.totalTokens` 等于父会话助手消息之和。

**问十：为什么要给后台任务建工作树，前台任务不用？**

前台任务在工具调用里同步等待，父循环此刻停着，不会与别的文件改动交错。后台任务与父循环并发，两个后台任务之间也并发，需要目录级隔离。Git 工作树同时提供独立分支与可交付的 `git diff`。

**问十一：系统提示词与工具声明怎么进子会话？**

`PromptBuilder(custom_prompt=spec.system_prompt)` 替换 `preamble` 分节，`tools` 与 `rules` 分节照旧按子会话的真实工具表生成。基线系统消息里的 `tools_added` 来自 `tool_declarations(self.tools)`。子代理看到的提示词因此既有自己的角色说明，也有准确的工具清单。

**问十二：会话恢复之后子代理任务还在吗？**

登记表是进程内状态，重启后清空。子会话文件与工作树目录留在磁盘上，可以用 `/agents switch <会话文件>` 打开子会话，`git diff` 查看工作树改动。登记表本身不持久化，这是当前实现的边界。

---

## 14. 已知边界

- 登记表只在进程内存活。进程退出后任务号、状态与汇总结果消失，可查的是子会话文件与工作树。
- 后台任务要求当前目录是至少有一次提交的 Git 仓库。非 Git 目录会直接返回 `is_error`，没有退化成共享目录执行的分支。
- 子代理不继承父会话的 MCP 工具与文件扩展。工具白名单是唯一边界，这样权限判定只有一处读者。
- 子代理不装配检查点，也不启用自动压缩。它是有界的一次性任务，靠 `max_turns` 与 `timeout_seconds` 收口。
- 同时启用操作系统沙箱时，沙箱的白名单工作区仍是主工作目录。子代理在工作树里通过 `bash` 写文件会被沙箱拒绝，文件工具的写操作走权限引擎那条判定链。
- `follow_up` 注入会让主代理在收尾时多一次模型请求。请求预算需要在配置里一并考虑。
- 工作树不自动清理。需要用户用 `/worktree remove <路径>` 收尾。

---

## 15. 源码阅读路线

1. `subagents/contract.py`：`task` 的名字、Schema 与提示词常量，零依赖的协议面。
2. `subagents/settings.py`：`SubagentSettings`、`SubagentSpec` 与权限模式钳制。
3. `subagents/definitions.py`：内置定义、TOML frontmatter 解析、三层覆盖。
4. `subagents/registry.py`：任务记录、并发上限、后台句柄与收尾等待。
5. `subagents/worktree.py`：工作树建立与 diff 收集。
6. `subagents/runtime.py`：全文精读 `execute()`、`_execute_task()`、`_on_parent_event()`。
7. `cli.py:build_session()`：主会话与子会话共用的一处装配，注意 `spec`、`child_cwd`、`depth` 三个分支。
8. `modes/repl.py:_cmd_agents()` 与 `modes/rpc.py:_agents_state()`：两种界面怎么读登记表。
9. `session/agent_session.py:_handle_post_agent_run()`：续跑判定的最后一行。
10. `braid_agent/agent.py:continue_()`：转录尾部是助手消息时怎么从队列取出 follow-up。
11. `checkpoint/workspace.py:add_worktree()` 与 `checkpoint/git.py:Git.run()`：Git 命令的可取消、可超时封装。

学习文档 `docs/learning/047-subagents-and-worktrees.md` 记录设计取舍、真实验证命令与输出；`docs/user_docs/braid-agent-loop.md` 是循环本身；`docs/user_docs/checkpoints-and-undo.md` 讲影子仓库与 `/undo`；`docs/user_docs/plan-and-questions.md` 讲 `follow_up` 队列的另一处用法。
