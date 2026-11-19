# Braid 的 Agent Loop 完整流程详解

本文面向第一次接触 Agent Harness 的读者。它回答一个问题：**在 Braid 里，用户输入一句话之后，系统里每一步发生了什么？** 所有结论都来自本仓库的 Python 源码（`packages/` 目录下的五个包），文中会给出具体文件、类名与函数名，方便对照阅读。

阅读本文不需要 TypeScript 与 asyncio 的功底，遇到代码片段时重点看注释即可。

---

## 1. 全景：五个包与一条事件流

ppi 是一个 uv workspace，五个包自底向上分层，依赖严格单向：

```mermaid
flowchart TB
    subgraph L5["接口层（braid-coding-agent.modes / server）"]
        A["CLI 与 HTTP 入口<br/>print / json / repl / rpc / serve"]
    end
    subgraph L4["会话编排层（braid-coding-agent.session）"]
        B["AgentSession<br/>预处理、落盘、重试、压缩、扩展"]
        C["SessionManager + projection<br/>JSONL 会话树与投影"]
    end
    subgraph L3["Agent 内核（braid-agent）"]
        D["Agent<br/>转录、队列、订阅、生命周期"]
        E["loop.py<br/>回合状态机 + 工具执行器"]
    end
    subgraph L2["模型边界（braid-ai）"]
        F["Models<br/>模型目录、凭证链、分发"]
        G["Provider（openai_compat / faux）<br/>HTTP 请求、SSE 解析、事件归一化"]
    end
    subgraph Tools["本机（braid-coding-agent.tools）"]
        H["七个内建工具<br/>read / write / edit / bash /<br/>grep / find / ls"]
    end

    A -->|"session.prompt(文本)"| B
    B -->|"agent.prompt(消息)"| D
    D -->|"run_agent_loop"| E
    E -->|"stream_fn = models.stream"| F
    F -->|"分发到 Provider"| G
    E -->|"tool.execute(...)"| H
    B <-->|"record / build_projection"| C
    E -->|"AgentEvent"| D
    D -->|"事件回调"| B
    B -->|"SessionEvent"| A
```

依赖方向：`braid-ai ← braid-agent ← braid-coding-agent ← 接口层`；`braid-mcp` 与 `braid-tui` 独立于内核。每一层只知道下一层，工具依赖 `ShellOperations` / 文件操作协议而依赖具体文件系统，因此 SSH 或容器实现可以替换进来。

三层之间的分工一句话说清：

- **接口层**负责收输入、画输出。REPL 不实现循环，只订阅事件、渲染、转发输入（`modes/repl.py` 开头的三条规则）。
- **会话编排层**（`AgentSession`）负责「一次对话的背景与 aftermath」：准备待发消息、把每条终态消息写进会话文件、在 run 结束后决定要不要重试或压缩、把扩展钩子装到内核上。
- **Agent 内核**（`Agent` + `loop.py`）只做一件事：反复地「准备上下文、请求模型、执行工具」，直到没有更多事情可做。它不知道会话文件、不知道界面、不知道扩展。

三者之间流通的是**事件**。内核每完成一步就发一个事件，会话层订阅这些事件去写文件，接口层订阅同类事件去画界面。事件顺序是契约：同一套顺序被 UI、JSON 模式、RPC、测试共同消费。

---

## 2. 先认识几个名词

### 2.1 消息（Message）与转录（Transcript）

模型能理解的只有四种基本消息（定义在 `packages/braid-ai/src/braid_ai/types.py`）：

| 角色 | 含义 | 谁产生 |
|---|---|---|
| `system` | 系统提示词与工具声明。首条是提示词本体，之后出现的是**补丁**（按名字替换分节、增删工具） | `PromptBuilder` 构造 |
| `user` | 用户的输入 | 接口层收到的文本 |
| `assistant` | 模型的回复，内容块可以是 `text` / `thinking` / `toolCall` 三类 | 模型返回 |
| `toolResult` | 工具执行的结果，通过 `tool_call_id` 与调用配对 | 内核执行工具后构造 |

编码层（`braid-coding-agent`）又扩展了三种转录角色（`session/entries.py`）：`custom`（扩展注入的消息）、`branchSummary`（离开分支时的概括）、`compactionSummary`（压缩摘要）。它们会存进会话文件、也会画在界面上，但发给模型之前会被 `messages.py` 的 `convert_to_llm()` 折成 `user` 消息——摘要会被 `<summary>` 标签包起来并加上引导语，让模型知道这段是历史概括，与真实的用户发言区分开。

所有消息按顺序排成的数组叫**转录**。转录是事实来源：模型看到什么，完全由转录决定。

### 2.2 转录是自包含的：系统消息既是提示词也是工具装载点

这是整个设计里最值得先讲的一条。`braid-ai/transcript.py` 的 docstring 写得很直白：Provider 不收「提示词参数」，只收消息；工具声明也不在请求参数的顶层，而在转录的系统消息里。于是「此刻的提示词是什么、有哪些工具」都需要**重放**整条转录里的系统消息算出来：

- `get_current_tools(messages)`：按顺序应用每条系统消息的 `tools_removed` / `tools_added`，得到当前工具集；
- `get_current_system_message(messages)`：把所有系统消息折成一条，`content` 追加、`sections` 按名字覆盖或删除。

这个设计的直接收益：压缩、分支、恢复会话之后，提示词与工具集不需要任何外部状态就能还原——它们就写在转录里。

### 2.3 工具（AgentTool）

一个工具就是一个带 JSON Schema 的可执行对象（`braid_agent/tools.py` 的 `AgentTool`），核心字段：

- `name` / `label` / `description` / `parameters`：声明给模型的名字、界面标签、说明、参数 JSON Schema。`parameters` 与发给 Provider 的声明是**同一对象来源**，声明与校验不会错位。
- `execute(tool_call_id, args, signal, on_update)`：真正干活的部分。`args` 是已校验的参数副本；`signal` 是 `CancelToken`（取消令牌），长任务（子进程、大文件）轮询它提前退出；`on_update` 是异步回调，执行过程中上报中间结果（比如 bash 命令的滚动输出）。
- `prepare_arguments`：校验前的参数修补钩子，用于版本兼容（模型见过旧字段名时先修补再校验）。
- `execution_mode`：`"sequential"` 或 `"parallel"`，单工具覆盖，方向只有一个——把整批拉向更保守的串行。

内建的七个工具在 `braid-coding-agent/tools/` 下（`create_encoding_tools()` 一次造全套），每个都有输出截断保护（默认 2000 行或 50KB，`truncate.py`）。`bash` 的完整输出超过展示上限时落盘到会话级 `ToolOutputStore` 目录，结果消息里给出路径。

### 2.4 事件

事件是带 `type` 类标记的 dataclass（`braid_agent/types.py` 的 `AgentEvent` 联合），按生命周期分组：

| 分组 | 事件 | 触发时机 |
|---|---|---|
| 运行级 | `agent_start` / `agent_end` | 一次 run 开始与结束 |
| 回合级 | `turn_start` / `turn_end` | 一个回合（一次模型响应加上它的全部工具执行） |
| 消息级 | `message_start` / `message_update` / `message_end` | 每条消息 |
| 工具级 | `tool_execution_start` / `tool_execution_update` / `tool_execution_end` | 每次工具调用 |
| 护栏 | `loop_guard_triggered` | 回合上限、请求预算、重复调用拦截 |

事件里的消息一律是**深拷贝快照**（`_snapshot()`，`loop.py` 第 1464 行）：订阅者改事件里的消息不会改到转录。

### 2.5 停止原因（stop_reason）

模型的每次响应都以一条终态 `assistant` 消息收尾，`stop_reason` 字段说明它为什么停下来：

| 值 | 含义 | 循环的反应 |
|---|---|---|
| `stop` | 模型说完了，没有调用工具 | 检查队列，没有待办就结束 |
| `toolUse` | 模型想调用工具 | 执行工具，把结果送回去继续 |
| `length` | 输出被 token 上限截断 | 工具调用全部判失败；会话层判断是否值得压缩续跑 |
| `error` | 请求失败（网络、限流、上下文溢出等） | 硬退出本次 run；会话层接手恢复 |
| `aborted` | 用户取消（Ctrl+C / Esc） | 保留已生成的部分内容，结束本次 run |

一个关键细节：循环判断「要不要执行工具」的依据是 assistant 消息的 `content` 里有没有 `ToolCall` 内容块（`loop.py` 第 533 行），而不是看 `stop_reason`。

### 2.6 取消令牌（CancelToken）

Python 的 `asyncio` 只有 `Task.cancel()` 与标志位两种取消手段。ppi 选择标志位（`braid_ai/cancel.py` 的 `CancelToken`），理由写在模块 docstring 里：**取消是数据，不是异常**。Provider 流在取消时要产出一条 `stop_reason="aborted"` 的消息写进转录；如果取消表现为异常穿透，中间每一层都得 try/except，漏一层就丢掉这条消息。令牌只有一个只读的 `cancelled` 标志、一个 `reason`、一个幂等的 `cancel()`，取消点由被取消方自己检查。

---

## 3. 启动阶段：一次会话是怎么装配出来的

用户输入任何东西之前，`braid_coding_agent/cli.py` 的 `run_cli()` 已经完成了装配（第 770 行起）。

装配顺序：

1. **解析参数**：`--model`、`--session`、`--tools`、`--max-turns`、`--extension`、`--mcp` 等；模式互斥（`--repl` 与 `-p`、`--mode` 两两互斥）在这里判定。
2. **确定模型与 provider**：`faux/faux-1`（离线假模型，必须带 `--script` 响应脚本）或 `deepseek/deepseek-chat`（真实端点，凭证由 `EnvAuthResolver` 从环境变量读）。
3. **连接 MCP 服务器**：`_connect_mcp()` 读配置并连接选中的服务器，MCP 运行时被当作一个扩展装进 `ExtensionRunner`，它的工具名带 `mcp__` 前缀。
4. **装载项目上下文**：`load_project_context_files()` 按固定顺序读全局 AGENTS.md → 外层目录 → cwd 的说明文件，喂给提示词的 `project_context` 分节。
5. **构造工具集**：`create_encoding_tools(cwd, output_store=store)` 造出七个工具（`--tools` 白名单过滤），加上 MCP 工具。
6. **构造 `Agent`**（第 897 行）：传入 `stream_fn=models.stream`、模型、`convert_to_llm`（编码层的实现）、`stream_options`（`--max-tokens` 决定输出预算，`None` 表示用模型目录值）、护栏参数（`max_turns` 默认 200、`max_requests_per_run` 默认 200、`max_repeated_tool_calls` 默认 3）。
7. **构造 `AgentSession`**（第 909 行）：传入 Agent、`SessionManager`、`Models`、`PromptBuilder`；REPL 与 RPC 模式额外传 `compaction_settings`（启用自动压缩与手动压缩），有扩展时传 `extension_runner`。

`AgentSession.__init__`（`session/agent_session.py` 第 646 行）在构造里完成剩下的装配：

- `SessionRecorder(session)`：落盘器，唯一入口是 `record()`；
- `_refresh_tools()`：把扩展注册的工具并进可执行集合；
- `_restore_or_initialize()`：空会话写入一条系统消息基线（`PromptBuilder.baseline()` 产出「全部分节 + 全部工具声明」）；有历史的会话从投影重建转录（压缩、编辑、分支的结果都已经体现在投影里），并从会话记录恢复模型与思考级别；
- `_install_request_projection()`：启用了压缩时，把 `agent.transform_context` 包装成「每次请求从会话投影重建」；
- `_install_tool_hooks()` / `_install_extension_context()`：有扩展时，把工具执行前后两个钩子和 `context` 事件接进内核（都是包装而不是替换，调用方自己的变换继续生效）；
- `agent.subscribe(self._on_agent_event)`：订阅全部内核事件，这是落盘与恢复逻辑的总入口。

装配完成后按模式进入运行：REPL 的主循环（`modes/repl.py` 第 345 行的 `run()`）永远在等下一行输入；print 模式逐条发完提示就退出；RPC 用 stdin 上的 JSONL 命令驱动。

---

## 4. 用户输入之后：接口层做了什么

以 REPL 为例。用户敲下回车后，`Repl.run()` 的循环把文本交给 `_turn()`（第 382 行）：

1. 以 `/` 开头先按 slash 命令解析（`/help`、`/model`、`/compact`、`/resume`、`/clear`、`/quit`，内建命令与别名优先，扩展不能遮蔽 `/help`）；认不出的命令直接报错，不会退化成「把 `/xxx` 当提问发给模型」。
2. 普通文本调 `session.prompt(text)`。
3. run 进行中再输入：`_turn` 还没返回，`prompt_toolkit` 在 `read_line` 等待；用户此时可以调 `session.steer()`（插话）——REPL 的两级 Ctrl+C 也在这里：运行中按 Ctrl+C 触发 `session.abort()`（取消当前 run），空闲时按 Ctrl+C 退出。

`_turn()` 把 `session.prompt` 的异常收成一行提示，绝不让 traceback 冲出交互界面。

print 模式（`modes/print_mode.py`）更简单：`run_print_mode()` 逐条 `session.prompt()`，text 模式在每条提示结束时就输出这一轮的文本块（退出码取第一条非零）；JSON 模式订阅会话事件，每条序列化成一行 JSONL 写 stdout。两种模式共用同一条纪律：**stdout 是协议通道，诊断一律走 stderr**。管道读端提前关闭时进程安静退出，退出码 141。

---

## 5. AgentSession.prompt()：输入的准备

`agent_session.py` 第 821 行的 `prompt()` 是所有输入的必经之路。它做五件事，顺序是契约：

1. **活动检查**：会话已释放、压缩正在进行、已有 run 在进行——三种情形直接抛 `RuntimeError`，错误信息明确指出用 `steer()` 或 `follow_up()` 排队。
2. **发送前阈值检查**：找到转录里最后一条助手消息，如果它的 token 用量已经越过触发线（尤其它以 `aborted` 收尾时，run 后检查会跳过它），先压缩再发。这里的压缩只服务于即将发出的请求。
3. **刷新工具集**（`_refresh_tools()`）：扩展可能被加载或卸载过，工具集变化必须发生在两次请求之间；若在执行途中改，本回合已发出的调用可能指向一个刚被卸载的工具。
4. **`before_agent_start` 扩展钩子**（`_prepare_prompts()`，第 1785 行）：有扩展时先让它们改提示词分节、追加消息。
5. **构造待发消息**：提示词补丁（有变化才算，见第 6 节）→ 扩展追加的消息 → 用户消息。顺序有讲究：补丁必须先于用户消息（模型要先知道新规则），扩展消息排在用户消息之前（它们是「这次 run 的背景」）。

之后进入 `_run()`。

运行中的输入走另外两个入口：

- `steer(text)`：消息进 `agent._steering` 队列，同时把文本记进 `_steering_texts`（给 UI 显示待注入清单）并发 `queue_update` 事件。注入时机在循环里：**当前回合的工具执行完之后、下一次模型请求之前**。适合「别用 Python，改用 Node」这类及时纠偏。
- `follow_up(text)`：消息进 `agent._follow_up` 队列。只有当循环本来要停下（没有工具调用、没有插话）时才取出，触发全新的一轮循环。适合「顺便再帮我看看那个文件」这类下一句指令。

两条队列共用 `braid_agent/queues.py` 的 `PendingMessageQueue`，支持 `one-at-a-time`（默认，每次取最旧一条）与 `all`（一次取光）两种模式。队列只管「有什么」，时机全在循环里——把时机写进队列会让同一个数据结构承担两件互相冲突的事。

---

## 6. 提示词补丁：分节与差分

`PromptBuilder`（`agent_session.py` 第 268 行）把提示词当**可重放的数据**，管理的是一组有名字、可单独替换的分节（`prompt/system_prompt.py`）：

- 分节顺序固定：`preamble`（开场白，不带标签）→ `tools` → `rules` → `docs` → `addendum` → `project_context` → `skills` → `cwd`；
- 除 `preamble` 外每节渲染成 `<名字>` 包裹的块，模型靠标签把「后来的一条补丁」和「它要改的那一节」对上；
- `PromptBuilder.baseline()` 产出空会话的第一条系统消息：全部分节 + 全部工具声明（`tools_added`）；
- `PromptBuilder.patch_for()` 对比「转录里已声明的分节」和「这次要发的新分节」，差异做成一条按名字替换的补丁消息。没有差异就不产生消息。

工具声明的差异**不在这里算**。`loop.py` 的 `declare_tool_changes()` 在每次请求前按「可执行集合 vs 转录里的声明」自己算（见第 9.2 节）；两处都算会让同一回合出现两条互相覆盖的工具补丁。

---

## 7. _run()：一次 run 的会话级边界

`agent_session.py` 第 1083 行的 `_run()` 是会话层对一次完整 run 的封装：

```python
async def _run(self, prompts):
    self._abort_requested = False
    self._evidence.reset()
    try:
        await self._agent.prompt(list(prompts))
        while not self._abort_requested:
            if await self._handle_post_agent_run():
                if self._abort_requested:
                    break
                await self._agent.continue_()
                continue
            break
    finally:
        if self._abort_requested:
            await self._finish_cancelled_retry()
        self._failed_response = None
        await self._dispatch_completion_evidence()
        await self._dispatch(AgentSettledEvent(aborted=self._abort_requested))
```

三段结构，每段都有理由：

1. **`agent.prompt()`**：把控制权交给内核（下一节）。返回时本次内核 run 已完全收尾（含事件订阅者）。
2. **会话级收尾循环**：`_handle_post_agent_run()` 检查四种后续工作——自动重试、溢出恢复压缩、未验证改动提醒、排队的消息。任何一种要求「再跑一次」就调 `agent.continue_()` 从当前转录继续，然后重新判断，直到没有后续工作或用户取消。这就是 `agent_end` 与 `agent_settled` 之间那段时间的真正用途。
3. **`finally` 里的收尾**：结算完成证据、发 `agent_settled` 事件。放在 `finally` 里是因为被取消的 run 同样需要交代——半成品改动没有验证，正是最该说出来的情形。

`prompt()` 会一直等到这里全部结束才返回。接口层因此可以确信：`session.prompt()` 返回后，所有消息已经落盘、所有后续工作已经完成。

---

## 8. Agent.prompt()：内核的运行生命周期

`braid_agent/agent.py` 的 `Agent` 类是有状态封装。它管四件事（模块 docstring 原文）：转录、生命周期、队列、取消。`prompt()` 的执行路径：

```mermaid
sequenceDiagram
    participant S as AgentSession
    participant A as Agent
    participant L as run_agent_loop
    participant E as 事件订阅者

    S->>A: prompt(消息列表)
    A->>A: 记录 _ActiveRun（CancelToken + done Future）
    A->>A: is_streaming = True
    A->>L: run_agent_loop(prompts, 上下文快照, 配置, _process_events, stream_fn, signal)
    loop 每个事件
        L-->>A: emit(event)
        A->>A: 按事件归约内部状态（streaming_message、pending_tool_calls 等）
        A->>E: 按注册顺序 await 每个监听器
    end
    L-->>A: 返回本次 run 的全部新消息
    A->>A: _finish_run（is_streaming = False，放行等待者）
    A-->>S: prompt() 完成
```

几个对初学者重要的行为：

- **同一时间只能有一个 run**。`prompt()` 发现 `_run` 已存在直接抛 `RuntimeError`，错误信息明确提示用 `steer()` / `follow_up()`。会话层在第 5 节已经分流过，这里是内核的自我保护。
- **上下文快照**。`_context_snapshot()` 把 `state.messages` 和 `state.tools` 各复制一份顶层列表交给循环。循环往自己的副本里追加；同时 `_process_events()` 的 `MessageEndEvent` 分支把终态消息追加回 `state.messages`。两条路最终一致：转录只有一份。
- **先改状态，再通知**。`_process_events()`（第 556 行）先根据事件归约自己的状态，再按注册顺序逐个 `await` 监听器。顺序反过来，`message_end` 的监听器读到的就是还没有这条消息的转录。
- **失败也是事件**。`_run_with_lifecycle()` 捕获循环里抛出的任何异常，调 `_handle_run_failure()` 合成一条 `stop_reason="error"`（或 `"aborted"`）的助手消息，完整走一遍 `message_start` → `message_end` → `turn_end` → `agent_end`。订阅者看到的永远是一套完整的事件序列。
- **`agent_end` 不等于空闲**。`state.is_streaming` 与 `wait_for_idle()` 都要等到 `agent_end` 的监听器全部完成——监听器可能正在写盘。「run 结束」与「agent 空闲」是两个时刻，后者晚于前者。

---

## 9. run_agent_loop()：循环的主体结构

`braid_agent/loop.py` 是整个 Agent 的心脏，对应上游的 `agent-loop.ts`。公开入口有两个：

- `agent_loop(prompts, context, config, stream_fn=...)`：带新 prompt 启动一次 run。返回一个 `EventStream`，调用方 `async for` 收事件、`await stream.result()` 拿本次 run 产生的消息。流在后台任务里推进（`_drive_in_background()`，任务引用存在模块级集合里防止被 GC）。
- `agent_loop_continue(context, ...)`：从现有转录继续，不追加新消息（重试、恢复场景）。要求转录尾部能变成 `user` 或 `toolResult` 消息，否则 Provider 会拒掉请求。

两个入口共享 `_run_loop()`。`run_agent_loop()` 的开局三步：

1. `declare_tool_changes()` 计算工具装载差异（见 9.2 节），产出初始消息；
2. 复制上下文（`AgentContext(messages=[*context.messages, *initial], tools=list(context.tools))`），调用方的列表不被改写；
3. 发 `agent_start` → `turn_start`，把初始消息逐条发 `message_start` / `message_end` 并追加进转录。**prompt 必须先落进转录再请求模型，否则模型看不到它**。这一步同时保证了「用户消息先落盘」：会话层的落盘器挂在 `message_end` 上，所以进程死在长请求中途时，用户的话已经在文件里了。

### 9.1 双层循环：_run_loop()

`_run_loop()`（第 459 行）是双循环，两层分工是这一节最容易被写错的地方：

```mermaid
flowchart TB
    START["开局：初始消息已进转录<br/>先轮询一次 steering"] --> INNER

    subgraph INNER["内层循环"]
        C1{"有工具要执行<br/>或有待注入插话?"}
        C1 -->|"是"| TURN["一个回合（9.3 节）"]
        TURN --> C1
        C1 -->|"否"| EXIT1
    end

    EXIT1["内层退出"] --> FU{"follow-up 队列<br/>有消息?"}
    FU -->|"有"| INJECT["取出作为 pending<br/>回到内层"]
    INJECT --> INNER
    FU -->|"没有"| EC{"finish_turn<br/>要求了显式续跑?"}
    EC -->|"是"| ONE["用当前上下文跑一个空回合"]
    ONE --> INNER
    EC -->|"否"| END["发 agent_end，循环结束"]
```

- **内层**跑完一个回合就检查 steering。它可能因为「还有工具结果要发回去」或「有新指令要注入」而继续。
- **外层**只在内层真的停下来之后才检查 follow-up。把 follow-up 放进内层，它就会和 steering 一样在每次工具批次后注入——那等于把「等它干完」变成「打断它」。

五个出口（`_run_loop` docstring 原文）：

1. 助手消息终态是 `error` / `aborted`：硬退出，不执行工具、不再请求；
2. `finish_turn` 返回 `"end"`：这一回合做完就停，不去轮询队列；
3. 这一回合没有工具调用，且两条队列都空：正常停下；
4. 工具批次整批要求 `terminate`：做完就停；
5. 护栏拒绝放行下一个回合：发一条写明原因的错误消息再退出。

前四个是「任务做完了」，第五个是「代价到头了」。两者的收尾形状一样（`turn_end` → `agent_end`），区别在最后那条助手消息的 `stop_reason` 与 `error_message`。

### 9.2 工具装载差异：declare_tool_changes()

`declare_tool_changes()`（第 246 行）在**每条待发消息进入转录前**运行。它对比「转录里系统消息累计声明的工具」（`get_current_tools()` 重放的结果）和「`context.tools` 里真正可执行的集合」（折成声明后比较），把差集写进一条系统消息的 `tools_added` / `tools_removed` 字段。三档行为：

- 已有待发系统消息：它的工具字段被视为「调用方的意图」，清空后重算差异写回去（合并，避免同一回合两条补丁）；
- 没有待发系统消息但有差异：新建一条空内容系统消息，插在第一条非系统消息之前；
- 没有差异：原样返回。

这个机制让扩展加/删工具变得极其简单：只要更新 `agent.state.tools`，下一次请求前差异自动变成声明补丁。会话层的 `_refresh_tools()` 因此不需要自己发任何消息。

### 9.3 一个回合的完整解剖

每个回合按顺序做七件事：

**第一件，发 `turn_start`**（第一个回合的由 `run_agent_loop` 发过，这里只为后续回合补——判据是 `last_turn is not None`，用状态而不是计数器）。

**第二件，注入 pending 消息**。steering 消息（或 follow-up）先过 `declare_tool_changes()`，逐条发 `message_start` / `message_end` 并进转录。有新消息进上下文时，护栏的重复调用计数归零（用户插话之后，同一个调用再发一次有了新的理由）。

**第三件，护栏放行检查**。`_LoopGuards`（第 327 行）维护三个计数器：

- `admit_turn()`：回合数预算（默认 200）；
- `admit_request()`：模型请求预算（默认 200）。两者都在**放行时**递增，预算是「允许发起多少次」，用完成后的数字去比会在最后一次越过上限之后才发现，那一次的花费已经产生；
- `reject_repeat()`：同一 run 内连续相同 `工具名 + 规范化参数`（JSON 键序不影响比较）的调用达到 `max_repeated_tool_calls`（默认 3）次时拦截，拦截消息附上前几次的结果摘要，让模型看到「我被拦了、为什么、之前几次发生了什么」。

任一护栏拒绝时发 `loop_guard_triggered` 事件，补一条写明原因的失败助手消息，run 收尾退出。

**第四件，请求模型**：`_stream_assistant_response()`（9.4 节）。

**第五件，检查终态**。`stop_reason` 是 `error` / `aborted` 时：构造回合快照、调一次 `finish_turn`（决策被忽略——失败与取消是硬出口，钩子只在这里做记录）、发 `turn_end` 与 `agent_end`，return。失败本身是转录里的一条消息，走完事件序列后上层能在转录里看到「这一次失败了、原因是什么」。

**第六件，执行工具**。`content` 里有 `ToolCall` 块时进入工具闭环（第 10 节）；`stop_reason == "length"` 时整批调用判失败（`_fail_truncated_tool_calls()`）——流式工具参数用「尽力修复」的解析器收尾，截断后的参数可能恰好是合法 JSON 甚至能过 schema 校验，然后拿着残缺的路径或命令去改文件。整批拒绝比逐个判断更可靠。工具结果消息进转录，`has_more_tool_calls` 记录「是否还有活干」。

**第七件，回合决策**。构造 `AgentTurnContext`（助手消息、工具结果、上下文、本次 run 的全部新消息——后两个列表是循环正在用的对象，不复制），交给 `config.finish_turn()`。决策语义（`braid_agent/types.py` 第 264 行起）：

- `end`：硬出口，发完 `turn_end` 就发 `agent_end`，队列里的消息留到下一次 run；
- `continue`：软出口。工具结果、steering、follow-up 已经能引出下一回合时它不产生额外请求；否则循环用当前上下文再请求一次（「模型没说话但需要它再说一次」的场景）；
- `None`：不改调度，按原本的规则判断。

`finish_turn` 的典型用法在会话层：扩展的 `turn_end` 边界事件可以在这里要求继续跑。Python 侧目前没有安装它（S18 的占位），普通会话里这一步返回 `None`。

### 9.4 _stream_assistant_response()：一次模型请求的四个阶段

第 587 行的这个函数是每次回合里最核心的一段：

**阶段一，上下文变换。** `config.transform_context(list(messages), signal)`。会话层启用压缩时，这个钩子已被包装成「忽略循环快照、从会话投影重建、必要时先压缩」（`_install_request_projection()`，`agent_session.py` 第 1671 行）——投影是唯一事实来源，压缩、省略、分支的结果即时生效。扩展的 `context` 钩子再包在外面，扩展看到的就是模型即将看到的对话。

**阶段二，转换成 LLM 消息。** `config.convert_to_llm(list(messages))`。编码层的实现（`messages.py`）把三种自定义角色折成 `user` 消息：`custom` 原样搬内容；两类摘要包上 `<summary>` 标签与固定引导语（逐字对齐上游，改一个字都会让模型对「这是历史」的判断变弱）。四种 LLM 角色原样通过，未知角色丢弃——猜一个转换方式会让模型读到语义错误的上下文。

**阶段三，解析凭证并发请求。** `config.get_api_key(provider)` 每次请求前重新解析（长任务里的短期 Token 会中途过期）；解析不到就交给 `Models` 的凭证链。然后调 `stream_fn(config.model, llm_context, options)`——装配时传的就是 `models.stream`。

`Models` 层（`braid_ai/models.py`）的职责一句话：**收请求，把凭证解析好，交给拥有这个模型的 Provider**。模型目录、传输、凭证是三件事，分开之后换凭证来源不用改 Provider。`Models.stream` 是 setup 失败编码进流的入口（对应上游 `lazyStream`）：同步返回外层流，provider 查找、凭证解析、能力校验全部在后台任务里做，**任何一步失败都变成一条 `error` 事件，不抛异常**。消费者拿到的是「永远合法的流」。

Provider 层（`providers/openai_compat.py`）做纯粹的归一化：把转录折成 OpenAI 兼容端点要的形状（`collapse_system_messages` 折叠系统消息、四种角色转 `role/content/tool_calls`、转录里的工具声明转 `tools[]`），POST 到 `{base_url}/chat/completions`，SSE 帧经 `SseDecoder` 解析后按块类型分发成统一事件：`reasoning_content` → `thinking_*`，`content` → `text_*`，`tool_calls[index].arguments`（增量 JSON 文本）→ `toolcall_*`。完成判定以 `finish_reason` 为准——`[DONE]` 只是传输信号，只有 `[DONE]` 没有 `finish_reason` 意味着响应被截断，必须是错误。

这里有一条贯穿的契约，写在 `braid_agent/types.py` 的 `StreamFn` 定义上：**stream_fn 不允许抛异常，必须返回事件流；请求失败要编码成流内的 `error` 事件**。循环因此可以写成直线逻辑。

**阶段四，消费事件并转发。** `async for event in response` 逐个处理：

| Provider 层事件 | 循环的动作 | 发出的 Agent 层事件 |
|---|---|---|
| `StartEvent` | 把 partial 消息追加进转录，**记下它的索引** | `message_start` |
| 增量事件（text/thinking/toolcall 的 start/delta/end） | 用事件携带的 partial 快照**按索引替换**转录里那个位置 | `message_update`（附带原始事件） |
| `DoneEvent` / `ErrorEvent` | 拿终态消息（记上请求的思考级别），替换回转录原位置 | `message_end` |

按索引替换而不是「替换最后一条」：一旦将来在流进行中有别的消息插进转录，按「最后一条」替换就会改错对象。Provider 违约（没发 start 就发增量）时忽略增量，让最终消息兜底；流关闭却没有终态事件时，从 `response.result()` 取结果或大声失败——Python 没有「未处理的 Promise 拒绝」告警，让流永久挂起只会变成 CI 里的静默死锁。

界面上的「逐字打印」就是 `message_update` 驱动的：每个增量事件都带着此刻的完整消息快照，渲染层按显示宽度折行追加（中文与 emoji 按 `wcwidth` 量宽度，用 `len` 折行会让 80 列终端溢出）。

---

## 10. 工具执行闭环

### 10.1 单次调用的流水线：run_tool_call()

`loop.py` 第 707 行的 `run_tool_call()` 是公开函数，模型发起的调用、并发批次、工具内部再调用别的工具（MCP 场景）走的是**同一段逻辑**——三处各写一份，权限钩子迟早会在某条路径上漏掉，而漏掉的那条正好是绕过检查的口子。

```mermaid
flowchart TB
    TC["ToolCall 块<br/>(name, arguments, id)"] --> CANCEL{"取消令牌<br/>已触发?"}
    CANCEL -->|"是"| ABORT["Operation aborted 错误结果"]
    CANCEL -->|"否"| FIND{"按 name 找工具"}
    FIND -->|"找不到"| ERR1["错误结果:<br/>Tool xxx not found"]
    FIND -->|"找到"| PREP["prepare_arguments()<br/>版本兼容修补"]
    PREP --> VAL["validate_tool_arguments()<br/>按 JSON Schema 校验"]
    VAL -->|"校验失败"| ERR2["错误结果:<br/>逐字段错误 + 参数原文"]
    VAL --> BEFORE{"before_tool_call 钩子"}
    BEFORE -->|"block=True"| ERR3["错误结果:<br/>钩子给的原因"]
    BEFORE -->|"放行"| CANCEL2{"再次检查取消"}
    CANCEL2 -->|"是"| ABORT
    CANCEL2 -->|"否"| EXEC["tool.execute(id, args, signal, on_update)"]
    EXEC -->|"抛异常"| ERR4["错误结果:<br/>异常消息"]
    EXEC -->|"正常返回"| AFTER["after_tool_call 钩子<br/>字段级覆盖合并"]
    AFTER --> OUT["AgentToolCallOutcome<br/>(tool_call, result, is_error, duration_ms)"]
    ERR1 & ERR2 & ERR3 & ERR4 & ABORT --> OUT
```

每个失败路径的出口形状完全一致：`is_error=True` 的结果。**错误永远是数据，永远走同一条路回到模型**。模型看到错误结果后自己决定怎么补救（换参数重试、换工具、直接告诉用户）。这是循环能稳定运转的基石。

几个细节值得单独说明：

- **取消检查放在三个位置**（`_prepare_tool_call` docstring）：入口（还没轮到这个调用）、钩子之后（钩子可能等了很久）、返回之前。任何一处发现已取消都产出 `Operation aborted`，被取消的批次不应该再启动新的副作用。
- **校验错误同时是给模型看的**（`braid_ai/validation.py`）：首行说明哪个工具失败，每条错误一行（按字段路径排序），最后附上收到的参数原文。模型需要知道哪个字段错了才可能改对。
- **钩子都在参数已校验之后运行**（`braid_agent/types.py` 的注释）：拦截一条参数不合法的调用没有意义——它本来就不会执行；而权限检查需要看到真实参数（决定放行与否的正是「要动哪个文件」）。
- **钩子异常的处理方向不同**：`before_tool_call` 的处理器抛异常按**阻断**处理（fail closed）——权限钩子的异常通常意味着「我把策略读错了」，这时放行等于放过去一个本该被拦的调用（`extensions/runner.py` 第 372 行）；`after_tool_call` 的处理器抛异常跳过该处理器、保留原结果，单次调用层面则整条结果换成错误、不留半覆盖的字段。
- **`after_tool_call` 的覆盖是字段级替换**，不做深合并——深合并会把「我改了一行 details」变成「我把工具的 details 结构改了一半」。覆盖了 `content` 却没给 `structured_content` 时，原来的结构化结果被丢弃：两份内容不一致比没有更糟。
- **耗时用单调时钟测量**（`clock.monotonic_ms()`），失败也照样计时。没执行（未知工具、参数非法）时 `duration_ms` 为 `None`——「没跑」和「跑了 0 毫秒」是两件事。

### 10.2 批次执行：串行与并发

一条助手消息可能同时带多个工具调用。`_execute_tool_calls()`（第 926 行）先按 `execution_mode` 分派：

- 配置写了 `sequential`，或这批里任何一个工具声明了 `execution_mode="sequential"`，整批串行；
- 否则并发。方向只有一个：**拉向串行**。「另一个工具要独占」这件事单个工具无从知道，所以反过来不成立。

并发路径（`_execute_tool_calls_parallel()`）分三个阶段，顺序各有理由：

1. **预检串行**：权限钩子可能弹框、查远程访问控制，并发跑会让用户的决定互相穿插；预检失败就不执行，没有加速的余地。
2. **执行并发**：真实工具多数时间在等 I/O（读文件、跑命令、请求接口），这是并发唯一换来的性能。实现用 `asyncio.TaskGroup`，事件交付用一把 `asyncio.Lock` 串行化（`_serialized_sink()`）——并发任务的 `await emit(...)` 会交错，订阅者通常是 UI 或持久化写入，它们需要看到「一条事件完整处理完」的边界；锁只包交付，不包工具执行。
3. **消息按源顺序**：工具结果消息等全部调用收尾之后，按助手消息里的调用顺序逐条发（`_emit_tool_result_message()` 是唯一发结果消息的入口）。转录是下一回合的请求内容，顺序必须与调用顺序一致，否则模型看到的是「结果排在调用之前」。`tool_execution_end` 则按完成顺序发，因为它是给 UI 的实时通知。

也就是「结束事件的顺序」与「消息的顺序」可以不一致，这是契约的一部分，不是竞态。

取消之后**剩余调用仍各得一条结果**（`Operation aborted`），不留下没有结果的工具调用。被护栏拦下的调用同样会得到 `tool_execution_start` / `end` 与一条 `is_error` 结果——模型必须看到「我被拦了、为什么」，否则它会以为调用还在排队。

### 10.3 提前终止

每个工具结果可以带 `terminate=True`（语义是**建议**）。一批工具调用的**所有**最终结果都为 `True` 时，循环在这一批执行完就停，不再请求模型。单个工具说「我做完了」不足以结束，因为同批的其他工具可能还需要模型看一眼结果。

---

## 11. 事件流的消费：落盘与渲染

### 11.1 会话层：_on_agent_event()

内核每发一个事件，`AgentSession._on_agent_event()`（`agent_session.py` 第 1114 行）都会收到，它按顺序做三件事：

1. **完成证据记账**：`ToolExecutionStartEvent` 记下工具与参数，`ToolExecutionEndEvent` 记下成败（`session/evidence.py` 的 `RunEvidence`）。`write` / `edit` 成功返回说明文件真的动了；`bash` 执行了一条「看起来是跑检查」的命令（pytest、mypy、npm test、make verify 这类保守匹配，宁可漏判也不把 `grep pytest README.md` 当成跑过测试）说明验证跑过了。
2. **落盘**：`MessageEndEvent` 到达时 `SessionRecorder.record()` 写一条。只有五种消息能存储（四种 LLM 角色 + `CustomMessage`），其余跳过。助手消息的 usage 同时累计进会话总账。落盘只挂在 `message_end` 上、别处都不写：循环在第一次请求前就把待发消息走完了 `message_end`，所以「用户消息先落盘」不需要编排层另写一条路径；文件顺序等于转录顺序，不存在「预写盘的消息插到别人前面」的排序问题。
3. **重试记账与转发**：成功的助手消息清掉重试计数与溢出恢复标记；`AgentEndEvent` 先给扩展看，再以 `AgentEndWithRetryEvent`（带 `will_retry` 字段）转发给自己的订阅者。

接口层拿到同一批事件后渲染：`message_update` 逐字追加当前回复；`tool_execution_start` 写一行状态，`tool_execution_end` 用 `\r` + 清行覆盖它（重定向到文件时不写状态行，只留最终摘要）；流式阶段与 `message_end` 的官方消息文本不一致时补一条校正行——权威校正，不假装流式内容就是最终内容。

---

## 12. 会话文件：树、投影与恢复

### 12.1 文件长什么样

`SessionManager`（`session/manager.py`）管理的会话文件是 JSONL：第一行 session 头（版本、id、时间戳、cwd、父会话），之后每行一个条目，条目靠 `id` / `parent_id` 连成树。文件本身就是事实来源，内存里只多维护一个「当前叶子」指针。条目类型（`session/entries.py`）包括 `message`（对话消息）、`model_change`、`thinking_level_change`、`compaction`、`context_edit`、`custom`、`custom_message`、`usage`、`label`、`branch_summary`、`session_info`；未知类型保成 `UnknownEntry`——新版本写出的条目在旧代码里仍是合法树节点，只是不贡献上下文。

```json
{"type":"message","id":"e1","parentId":null,"timestamp":"...","message":{"role":"system","content":"","sections":{...},"toolsAdded":[...]}}
{"type":"model_change","id":"e2","parentId":"e1","timestamp":"...","provider":"deepseek","modelId":"deepseek-chat"}
{"type":"message","id":"e3","parentId":"e2","timestamp":"...","message":{"role":"user","content":"修复 README 的错别字"}}
```

时间纪律：**条目**时间戳是 ISO 8601 UTC 字符串（带毫秒），**消息内**时间戳是毫秒整数，`iso_from_ms()` / `ms_from_iso()` 是两个方向的唯一出入口。

写入策略（`_persist_entry()`，第 541 行）：第一次写入时用 `O_EXCL` 独占创建、把头和目前所有条目一次写全并 fsync；之后每条新条目追加一行、flush、fsync。只加了模型或思考级别、还没有对话的会话连文件都不落盘。写坏的最后半行在加载时被忽略并补换行修复；已终止的坏行抛 `SessionFormatError`——静默跳过等于悄悄丢历史。

### 12.2 分支

`move_to(entry_id)` 把叶子指针拨回早前条目，下次追加自然长出新分支，旧分支原样保留。`fork(entry_id)` / `clone()` 把一条路径复制成新文件，返回新对象，原会话不动。分支都零拷贝。

### 12.3 投影：从树到模型上下文

`session/projection.py` 用三个层层叠加的纯函数回答「模型此刻看到什么」：

```mermaid
flowchart LR
    A["build_session_path<br/>从叶子回溯到根"] --> B["build_context_entries<br/>最新压缩替换它之前的区间"]
    B --> C["build_session_projection<br/>应用 context_edit<br/>读出 model / thinking_level"]
    C --> D["SessionProjection<br/>(entries, messages, thinking_level, model)"]
```

- **路径**：`build_session_path()` 从当前叶子沿 `parent_id` 走回根，得到根→叶顺序的活动条目序列；
- **压缩感知**：`build_context_entries()` 找路径上最新的 `compaction` 条目，输出「压缩条目本身 + `first_kept_entry_id` 起的保留区间（去掉系统消息，它们的提示词已折进检查点）+ 压缩之后的条目」；
- **编辑应用**：`build_session_projection()` 收集路径上的 `context_edit`（同一目标的最新一条生效），`replacement=None` 的省略型编辑让该条目贡献零条消息；同时从完整路径读出模型与思考级别（`model_change` 与助手消息后者胜）。

关键不变量：**上下文是投影，存储**。换叶子、切分支、压缩，原始条目一个都不动；模型看到什么由「当前叶子 + 最新压缩 + 最新编辑」三个纯函数决定。

### 12.4 恢复会话

`AgentSession._restore_or_initialize()` 用 `session.build_context()` 拿到投影，直接灌回 `agent.state.messages`——投影即事实，再「重跑一遍」只会把已经发生过的事重做一次。模型与思考级别从 `model_change` / `thinking_level_change` 条目恢复，解析不了的模型保留调用方给的（打日志警告，不猜测）。

---

## 13. 失败恢复：重试、溢出、压缩

循环本身遇到 `error` / `aborted` 直接结束本次内核 run；恢复工作全部由会话层在 `_run()` 的收尾循环里接手。`_handle_post_agent_run()`（第 1202 行）按优先级判断：**取消 > 自动重试 > 溢出恢复 > 未验证提醒 > 队列消息**。前两级优先，因为它们都要求「转录回到失败前的状态再跑一次」，而队列消息只会追加。

### 13.1 自动重试

判断标准在 `_is_retryable_error()`（第 1357 行）：先排除上下文溢出（重试只会原样再撞一次），再调 `braid_ai/retry.py` 的 `is_retryable_assistant_error()` 按错误消息里的正则模式判断。可重试的是**瞬时故障**：过载（overloaded）、限流（429 / too many requests）、服务器错误（500 / 502 / 503 / 504，两侧断言避免误命中请求 id 里的数字）、网络与传输中断（connection error、socket hang up、timeout）。订阅与账户级限额被单独排除（`insufficient_quota`、`out of budget`、`billing`）——到顶之后要等的是整个结算周期，重试毫无意义。

重试流程（`_prepare_retry()`，第 1303 行）：

1. 计数加一，超过 `max_retries`（默认 3）就放弃；
2. 发 `auto_retry_start` 事件（界面显示等待倒计时）；
3. **把这次失败的助手消息从模型投影里省略**（`_omit_recovery_attempt()`，第 1924 行）：找到它和它引出的全部工具结果，逐条写 `context_edit(target_id, None)` 到会话文件，再用投影覆盖 Agent 转录。「省略」是条目级的——原始历史不动，进程崩溃后恢复会话，失败尝试仍然不会进入模型上下文。省略是**持久的**，靠内存里删消息做不到这一点。
4. 指数退避等待：`retry_delay_ms(policy, attempt)` = `base_delay_ms × 2^(attempt-1)`（基数默认 2000ms，所以三次重试分别等 2s、4s、8s；指数钳到 62 防止 `2**10000` 卡死计算），封顶在 `max_agent_delay_ms`。等待用 `backoff_sleep()`，按 50ms 间隔轮询取消令牌——被取消时抛 `RetryBackoffCancelled`，发 `auto_retry_end(success=False)` 并放弃。
5. 返回 `True`，`_run()` 调 `agent.continue_()` 从当前转录续跑（转录尾部被省略后是 user 或 toolResult 消息，正好是续跑要求的形状）。

重试计数在成功响应落盘时立刻清零：一个回合里可能有多条助手消息（工具往返），不能让上一次失败的计数累计到下一次。

### 13.2 上下文溢出恢复

`_check_compaction()`（第 1443 行）识别三类溢出（`braid_ai/overflow.py`）：显式报错（模式表匹配错误文本：Anthropic「prompt is too long」、OpenAI「exceeds the context window」、HTTP 413……）、静默接受（个别 Provider 对超长输入照常返回成功，唯一的信号是 usage 的 `input + cache_read` 超过了窗口）、截断式溢出（个别 Provider 把输入裁到窗口正好塞满，返回 `length` 且输出为 0）。模式表带**排除表**：Bedrock 把限流格式化成「Throttling error: Too many tokens...」，字面命中但那是限流，重试是对的，压缩是错的。

处理方式是「压缩后重试」，三个情形按顺序判断：

1. **溢出 + 可续跑**（`stop_reason` 不是 `stop`）：省略失败尝试 → 执行一次压缩（reason 为 `overflow`）→ `continue_()` 让模型重新生成。一次恢复预算由 `_overflow_recovery_attempted` 把守，再失败就报出终态、保留原始错误。
2. **溢出 + 已完成**：只压缩，不续跑——`continue_()` 无法从一条「已经说完」的助手消息续起。
3. **阈值**（第 10.4 节单独讲）：压缩，永不续跑。

`length` 截断有对应的恢复路径（`_is_output_truncation()`）：调用方显式给了输出预算（`--max-tokens`）时不算——停在那个数字上正是它要的结果，重试只会再截一次；没有显式预算时按模型目录的 `max_tokens` 判断，低于目录上限却停在 `length` 说明截断来自端点或上下文挤压，值得一次有界的压缩续跑。

一个防御细节：产生这条消息的模型决定窗口（`_model_for_message()` 按消息自报的 provider/model 找回目录条目）——换了更大窗口的模型之后，旧模型报的溢出不该触发新模型的压缩。比最近一次压缩更早的消息同样不触发（`_predates_latest_compaction()`）：压缩前的旧 usage 反映的是旧（更大）上下文，拿它判断会让压缩紧接着压缩再来一次。

### 13.3 阈值压缩

三个触发点协同工作：

- 发送前（`prompt()` 的第 2 步）；
- 每次请求前（`_install_request_projection()` 包装的 `transform_context` 里，`_canonical_request_messages()` 先查阈值再返回投影）；
- run 结束后（`_handle_post_agent_run()` 里的 `_check_compaction`）。

判定公式（`compaction/tokens.py` 的 `should_compact()`）：`上下文 token > context_window - reserve_tokens`，其中 `reserve_tokens` 默认 16384（`prepare.py` 的 `CompactionSettings`）。token 计算是混合策略：优先用最后一条有效助手消息的 usage（`total_tokens` 或四项之和）——那是服务端真实计数（含提示词模板、工具声明等客户端算不到的开销）；之后新进来的消息按「字符数 ÷ 4」向上取整估算（system 消息还要把 `tools_added` 按 wire 形状的字节数计入）。

### 13.4 压缩的执行

`_run_auto_compaction()`（第 1577 行）五步：

1. **准备**（`compaction/prepare.py` 的 `prepare_compaction()`）：在投影上找切点。从最新往回累计每条的消息体积，越过 `keep_recent_tokens`（默认 20000）预算时停下，切在「该条目或其后最近的合法切点」上。**合法切点**是 user / assistant / custom / 两类摘要的位置——`toolResult` 永远不行（必须跟着它的工具调用，切分了家 Provider 直接拒绝请求），system 也不行（提示词状态不是对话轮次）。切点落在一个回合中间时记为 split turn，回合前缀会被单独摘要。全部判断在投影上做：被省略的失败尝试在投影里贡献零条消息，「模型看不到的东西不参与压缩决策」。
2. **扩展先发言**（`_request_extension_compaction()`）：有扩展处理 `session_before_compact` 时，它可以取消这次压缩、也可以直接给出摘要（跳过模型调用）。
3. **生成摘要**（`compaction/summarize.py`）：把切点之前的对话序列化成 `<conversation>`，配固定的系统提示词与用户提示词（Goal / Constraints & Preferences / Progress / Key Decisions / Next Steps / Critical Context 六节格式——下游消费方是「下一次请求里的模型」，固定格式让它能可靠找到「接下来做什么」）。有上一次摘要时换用「增量更新」提示词，避免旧信息在两次改写中漂移。split turn 发两次请求，用固定分隔符合并。`error` 与 `length` 的响应不能当检查点、试图调用工具的响应是废品——三者都抛 `SummarizationError`，**失败的压缩不写条目，会话保持原样**。摘要请求本身也带重试策略，三段回调转成会话事件。
4. **落盘**（`_persist_compaction()`）：`append_compaction()` 写一条压缩条目（含摘要、`first_kept_entry_id`、tokens_before、usage、`from_hook` 标记），然后 `_refresh_finalized_context()` 用新投影覆盖 Agent 转录。压缩后的估算体积写回结果，摘要的 usage 计入会话总账。
5. **发事件**：`CompactionStartEvent` → `CompactionEndEvent`（带 reason、结果、是否将续跑）。任何失败（含取消）都不写条目。

手动 `/compact` 走 `AgentSession.compact()`（第 948 行）：同一套准备与摘要流程，但不受 `enabled` 约束——用户明确要求时「配置里关了自动压缩」不构成拒绝理由。它会先取消当前 run，压缩结束后转录已重建，下一次请求从压缩后的投影出发；手动压缩永不自动续跑。

### 13.5 未验证改动的追问

`_remind_unverified_completion()`（第 1248 行）是 ppi 特有的一层（S24）：run 结束时如果「改了文件但没跑过验证命令」，会以 follow-up 的形式追问模型一次，提醒正文给出三条出路（跑验证、明确说未验证、解释为什么不需要），并写明「不许在没有运行的情况下声称测试通过」。追问排在压缩之后（上下文刚压缩过就再塞一条长提醒等于把省下来的空间又填回去）、重试之后（失败重试有自己的收尾），每次 run 只追问一次，且只在模型真的给出了回答时追问。

run 收尾时 `_dispatch_completion_evidence()` 把「改了哪些文件、跑了哪些验证命令、提醒过没有」作为 `CompletionEvidenceEvent` 发出；print 模式据此在 stderr 补一句「Unverified: N file(s) changed without any verification command」——回答照常输出到 stdout，结论缺执行证据这件事属于诊断信息。

---

## 14. 扩展与 MCP：从边缘接入

扩展（`extensions/runner.py` 的 `ExtensionRunner`）与 MCP 运行时都不修改内核。会话层在构造时把五个接入点装上：

| 接入点 | 装在哪里 | 生效时机 |
|---|---|---|
| 扩展工具并入可执行集合 | `_refresh_tools()` 更新 `agent.state.tools` | 每次 `prompt()` 开头；声明差异由 `declare_tool_changes()` 自动补 |
| `before_agent_start` | `_prepare_prompts()` 直接调用 | 每次 run 开始，可改提示词分节、追加消息 |
| `context` | 包装 `agent.transform_context` | 每次请求前，看到的是投影之后的对话 |
| `before_tool_call` / `after_tool_call` | 直接替换 `Agent` 上的两个钩子 | 每次工具调用的预检与收尾 |
| `session_before_compact` | 压缩流程开头调用 | 每次压缩（手动与自动），可取消或接管摘要 |

MCP 服务器（`mcp/runtime.py`）被包装成一个扩展：JSON-RPC 握手、工具发现、`tools/call` 映射成普通 `AgentTool`（名字带 `mcp__<服务器>__<工具>` 前缀），断开的服务器在下次工具调用时重连。

这些接入点在没有扩展时一律不安装：多一层空转发只会让「请求为什么长这样」更难追。

---

## 15. 中断的传播

用户按 Ctrl+C，REPL 的信号处理器调 `session.abort()`（`agent_session.py` 第 880 行），它做四件事：置 `_abort_requested` 标志、取消退避中的重试、取消进行中的压缩、调 `agent.abort()` 并等空闲。

`agent.abort()` 只是 `token.cancel("Aborted by user")`。这个令牌在 run 创建时就传进了循环，取消在四个安全点生效：

- 工具预检的三个检查点（入口、钩子后、返回前）：产出 `Operation aborted` 错误结果；
- 工具执行中：令牌传给了 `tool.execute()`，长任务轮询它自行退出（bash 杀整个进程组，避免后台进程持有管道）；
- 流式响应中：令牌传给了 Provider，HTTP 读取中断，Provider 按契约产出 `stop_reason="aborted"` 的消息；
- 退避等待中：`backoff_sleep()` 轮询到取消抛 `RetryBackoffCancelled`。

已生成的部分内容不会被丢弃：partial 消息已经在转录里，`aborted` 消息收尾后正常走完 `turn_end` 与 `agent_end`，会话文件里留下这次不完整的尝试。用户下一次输入时，模型自然能看到之前的半截回答。取消令牌只能从「未取消」变为「已取消」，复位等于让已经发出的 `aborted` 消息变得可疑——需要新请求就新建一个令牌。

---

## 16. 走一遍完整例子

把前面的所有环节串起来。用户在 REPL 里输入：

> 帮我修复 README.md 里的错别字

**第 0 步（早已完成）**：装配。会话文件已创建（第一条系统消息带着全部分节与七个工具的声明落盘），Agent 与 AgentSession 已互相接好，`transform_context` 已被包装成投影重建。

**第 1 步**：REPL `_turn()` 收到文本，没有命令前缀，调 `session.prompt(text)`。

**第 2 步**：活动检查通过（没有在压缩、没有 run 在进行）；发送前阈值检查——上一条助手消息的 usage 没超线；`_refresh_tools()` 没有变化；无扩展；`_prepare_prompts()` 产出「提示词补丁（无变化则无）+ 用户消息」。

**第 3 步**：`_run()` → `agent.prompt(prompts)`。内核发 `agent_start`、`turn_start`；`declare_tool_changes()` 无差异；初始消息逐条走 `message_start` / `message_end` 进转录。会话层的落盘器在 `message_end` 把用户消息写进会话文件。界面把用户的输入画进聊天区。

**第 4 步（回合 1）**：护栏放行（第 1 回合 / 200，第 1 次请求 / 200）；`transform_context` 从会话投影重建上下文（无压缩条目，投影等于路径本身）；`convert_to_llm` 原样放行四种角色；`Models.stream` 解析凭证（环境变量里的 `DEEPSEEK_API_KEY`）后分发给 `OpenAICompatProvider`；Provider 把转录折叠、转换、POST 出去。

**第 5 步**：SSE 流回来。`message_update` 事件一个个到达，界面逐字打印。终态消息里有 thinking 块和一个 `ToolCall` 块：`read {path: "README.md"}`，`stop_reason: "toolUse"`。

**第 6 步**：循环发现 `ToolCall` 块，进入工具闭环。预检：取消未触发 → 找到 read 工具 → 无需修补 → JSON Schema 校验通过 → `before_tool_call` 钩子不存在（无扩展）→ 再次确认未取消。执行：`tool.execute()` 读出文件内容（假设 3KB，不触发截断），经 `ShellOperations` 协议落在本机文件系统上。收尾：无 `after_tool_call`。`tool_execution_start` / `end` 让界面显示「读取 README.md」。结果消息进转录、落盘。回合以 `turn_end` 收尾，护栏的重复调用记账记下这个签名。

**第 7 步（回合 2）**：`has_more_tool_calls` 为真，内层循环继续。轮询 steering（空）。护栏放行。第二次请求带着完整转录发出：系统消息（折叠后）+ user + assistant(read 调用) + toolResult(文件内容)。

**第 8 步**：模型这次返回一个 `edit` 的 `ToolCall`（修正某个词）和一段说明。工具闭环执行 `edit`：精确替换、产出 diff 详情（`details` 只给 UI，模型看到的是 `content`）。`turn_end` 后还有工具结果，进入回合 3。完成证据记账：`edit` 成功 → 改动了 README.md。

**第 9 步（回合 3）**：第三次请求发出。模型确认修改完成，返回纯文本总结，没有 `ToolCall` 块，`stop_reason: "stop"`。护栏记账：这个签名是新的，不影响重复计数。

**第 10 步**：`finish_turn` 未安装（返回 `None`）；steering 空、follow-up 空；内层退出。外层查 follow-up（空）、无显式续跑标记。发 `agent_end`，内核 run 结束。

**第 11 步**：`_handle_post_agent_run()` 检查最后一条助手消息：不是可重试错误、不溢出、不超阈值。`_remind_unverified_completion()` 判断：改了 1 个文件、没有验证命令、`bash` 工具在、本次 run 没提醒过 → 排一条追问 follow-up。`_handle_post_agent_run()` 返回真，`_run()` 调 `agent.continue_()`。

**第 12 步（回合 4）**：续跑 run 把追问以 user 消息注入转录。模型跑了 `uv run pytest -q`（或说明为什么不需要验证）。若真的跑了，证据记账更新；假设模型跑完验证后给出最终回答，`stop_reason: "stop"`。

**第 13 步**：收尾循环再查一次：无可重试错误、不溢出、改动已有验证命令、队列空。`agent_end` 后循环退出，`finally` 结算完成证据（`unverified=False`）并发 `agent_settled`。`session.prompt()` 返回，REPL 回到编辑器等待下一句输入。

从用户视角看：敲了一句话，看见模型读了文件、改了一个词、跑了一次测试、说了一段话。底层一共发生了四次模型请求、三次工具执行、四回合循环、若干次会话文件追加。

---

## 17. 初学者最容易困惑的七个问题

**问题一：循环会不会无限跑下去？**

三道防线。模型迟早返回没有 `ToolCall` 块的消息，队列也空时循环自然结束；三个护栏给「跑多久」硬上界（回合 200、请求 200、相同调用连续 3 次即拦截）；用户随时可以取消。

**问题二：工具是并发的，上下文顺序会不会乱？**

不会。预检串行、执行并发、事件按完成顺序发（界面及时刷新）、工具结果消息按助手消息里的调用顺序统一发（上下文顺序确定）。见第 10.2 节。

**问题三：为什么失败不抛异常？**

两层原因。模型请求层的契约要求 `stream_fn` 把一切失败编码成 `stop_reason="error"` 的消息（第 9.4 节）；工具执行层的所有错误都变成 `is_error=True` 的结果（第 10.1 节）。循环因此是一条直线，恢复逻辑集中在会话层的一个地方（第 13 节）。真正抛异常的只有编程错误（`convert_to_llm` 违约、Provider 违约不终止流），它们在流边界被转成一条失败消息。

**问题四：模型怎么知道有哪些工具？**

两条路配合。请求结构里的工具声明由转录里系统消息的 `tools_added` 重放得出（`get_current_tools()`）；系统提示词的 `tools` 与 `rules` 分节写明每个工具的一句话介绍与使用规矩（内容来自工具自身导出的 `PROMPT_SNIPPET` / `PROMPT_GUIDELINES`，提示词模块只管排序与去重）。工具集变化时，`declare_tool_changes()` 自动补一条增量声明的系统消息。

**问题五：会话恢复后模型怎么还能接着聊？**

会话文件是自包含的：系统提示词（分节）、工具声明、全部消息、压缩摘要、模型选择都在里面。恢复时重建投影（第 12.4 节），把投影消息灌回 Agent 状态。之后的一切行为与不间断的会话完全一致。

**问题六：压缩之后老对话去哪了？**

还在会话文件里，一个字都没动。压缩条目只是标记「从这个条目起保留」；投影重建时，切点之前的原始条目不再进入上下文，取而代之的是摘要消息。想看完整历史，读会话文件或用投影 API 指定旧叶子即可。

**问题七：取消之后转录里是什么？**

一条 `stop_reason="aborted"` 的助手消息，带着取消前已生成的全部内容。它通过正常的 `message_end` 落盘，下一次对话模型能看到这段半截回答。

---

## 18. 源码阅读路线

按这个顺序读，每一步都有前一步的铺垫：

1. `packages/braid-ai/src/braid_ai/types.py`：四种消息、`AssistantMessageEvent`、`StopReason`、`SimpleStreamOptions`；
2. `packages/braid-ai/src/braid_ai/cancel.py`：`CancelToken`，理解「取消是数据」；
3. `packages/braid-ai/src/braid_ai/transcript.py`：`get_current_tools()`、`get_current_system_message()`，理解「转录自包含」；
4. `packages/braid-ai/src/braid_ai/event_stream.py`：`EventStream` 的五条设计约束；
5. `packages/braid-ai/src/braid_ai/models.py`：`Models.stream` 与凭证链；
6. `packages/braid-agent/src/braid_agent/types.py`：`AgentMessage`、`AgentLoopConfig`、全部事件类型、三个护栏的默认值；
7. `packages/braid-agent/src/braid_agent/loop.py`：全文精读 `run_agent_loop()`、`_run_loop()`、`_stream_assistant_response()` 与工具执行的全部函数，这是循环的核心；
8. `packages/braid-agent/src/braid_agent/agent.py`：`Agent` 的 `prompt()`、`_run_with_lifecycle()`、`_process_events()`；
9. `packages/braid-coding-agent/src/braid_coding_agent/session/agent_session.py`：`prompt()`、`_run()`、`_on_agent_event()`、`_handle_post_agent_run()`、`_prepare_retry()`、`_check_compaction()`；
10. `packages/braid-coding-agent/src/braid_coding_agent/session/projection.py` 与 `manager.py`：投影三函数与条目类型；
11. `packages/braid-coding-agent/src/braid_coding_agent/compaction/`：`prepare.py`（切点）、`tokens.py`（估算）、`summarize.py`（摘要协议）；
12. `packages/braid-coding-agent/src/braid_coding_agent/tools/`：任意挑 `read.py` 与 `bash.py` 对照第 10 节看执行细节；
13. `packages/braid-coding-agent/src/braid_coding_agent/modes/repl.py` 与 `print_mode.py`：输入分流与事件渲染。

学习文档 `docs/learning/007-minimal-agent-loop.md`、`010-stateful-agent-queues.md`、`014-agent-session-orchestration.md`、`016-retry-overflow.md`、`017-compaction.md`、`026-loop-guards.md` 是各切片的实现记录，与本文互为对照；上游 TypeScript 侧的对应流程见 `docs/user_docs/pi-agent-loop.md`。
