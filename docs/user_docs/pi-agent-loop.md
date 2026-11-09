# Pi 的 Agent Loop 完整流程详解

本文面向第一次接触 Agent Harness 的读者，目标是把「用户在 Pi 里输入一句话之后，系统里每一步发生了什么」讲清楚。所有结论都来自 Pi 1.4.0 的源码（`pi/packages/` 目录），文中会给出具体文件与函数名，方便对照阅读。

阅读本文不需要 TypeScript 功底，遇到代码片段时重点看注释即可。

---

## 1. 全景：三个角色与一条事件流

Pi 的编码代理由三个大块组成，它们之间的依赖是单向的：

```mermaid
flowchart TB
    subgraph UI["交互层（modes/interactive）"]
        A["TUI 界面<br/>编辑器、渲染、按键"]
    end
    subgraph Session["会话层（core/agent-session.ts）"]
        B["AgentSession<br/>预处理、持久化、压缩、重试、扩展钩子"]
        C["SessionManager<br/>JSONL 会话树的读写"]
    end
    subgraph Core["内核层（braid-agent-core）"]
        D["Agent<br/>转录、队列、事件订阅"]
        E["agent-loop.ts<br/>回合状态机"]
    end
    subgraph Boundary["模型边界（braid-ai）"]
        F["ModelRuntime / Provider<br/>HTTP 请求、SSE 流、事件归一化"]
    end
    subgraph FS["本机"]
        G["八个内建工具<br/>read / bash / powershell / edit / write /<br/>grep / find / ls"]
    end

    A -->|"session.prompt(文本)"| B
    B -->|"agent.prompt(消息)"| D
    D -->|"runAgentLoop"| E
    E -->|"streamFn(模型, 上下文)"| F
    E -->|"tool.execute(...)"| G
    B <-->|"追加条目 / 重建投影"| C
    E -->|"AgentEvent 事件流"| D
    D -->|"事件回调"| B
    B -->|"SessionEvent 事件流"| A
```

- **交互层**负责画界面、收键盘。它自己不做任何业务判断，把用户输入原样交给 `AgentSession.prompt()`，然后订阅事件来刷新画面。
- **会话层**（`AgentSession`）是产品大脑。它做四件事：输入预处理（扩展命令、模板展开、图片归一化）、把每条消息追加到会话文件、在合适的时机触发压缩与重试、把扩展的钩子安装到内核上。
- **内核层**（`Agent` 与 `agent-loop.ts`）只做一件事：反复地「准备上下文、请求模型、执行工具」，直到没有更多事情可做。它不知道会话文件、不知道界面、不知道扩展。

三者之间流通的是**事件**。内核每完成一步就发一个事件（比如 `message_start`、`tool_execution_end`），会话层订阅这些事件去写文件，交互层订阅同类事件去画界面。事件顺序是稳定的契约，任何一层的内部实现都可以换，顺序不能变。

---

## 2. 先认识几个名词

后文会反复用到这些概念，先用一页说清楚。

### 2.1 消息（Message）与转录（Transcript）

模型能理解的只有四种基本消息：

| 角色 | 含义 | 谁产生 |
|---|---|---|
| `system` | 系统提示词与工具声明，位于转录头部 | 会话层构造 |
| `user` | 用户的输入 | 交互层收到的文本 |
| `assistant` | 模型的回复，内容块可以是文本、思考（thinking）、工具调用（toolCall） | 模型返回 |
| `toolResult` | 工具执行的结果，通过 `toolCallId` 与调用配对 | 内核执行工具后构造 |

除此之外，Pi 还扩展了四种「编码层消息」：`bashExecution`（用户用 `!` 直接跑的命令）、`custom`（扩展注入的消息）、`compactionSummary` 与 `branchSummary`（压缩与分支摘要）。这些消息会存进会话文件、也会画在界面上，但发给模型之前会被 `convertToLlm()` 转换成上面四种基本形态（比如 `bashExecution` 被转成一条 `user` 文本消息）。转换逻辑在 `pi/packages/coding-agent/src/core/messages.ts` 的 `convertToLlm()`。

所有消息按顺序排成的数组叫**转录**。转录是整个系统的事实来源：模型看到什么，完全由转录决定。

### 2.2 工具（AgentTool）

一个工具就是一个带 JSON Schema 的可执行函数，定义在 `pi/packages/agent/src/types.ts` 的 `AgentTool` 接口里，核心字段：

- `name`、`description`、`parameters`：名字、给模型看的说明、参数的 JSON Schema。这三样会被声明给模型。
- `execute(toolCallId, params, signal, onUpdate)`：真正干活的部分。`signal` 用于取消，`onUpdate` 用于在执行过程中汇报中间结果（比如 bash 命令的滚动输出）。
- `executionMode`：`"parallel"` 或 `"sequential"`，决定它能否和其他工具并发执行。

内建的八个工具在 `pi/packages/coding-agent/src/core/tools/` 下（`createAllToolDefinitions()` 里逐个构造），每个工具都有输出截断保护（默认 2000 行或 50KB，见 `tools/truncate.ts`）。启动时默认激活的只有四个：`read`、`bash`、`edit`、`write`（`DEFAULT_TOOL_NAMES`），`grep` / `find` / `ls` / `powershell` 可以通过 `--tools` 或设置项加入。

### 2.3 事件

事件就是带 `type` 字段的普通对象。内核层的事件定义在 `pi/packages/agent/src/types.ts` 的 `AgentEvent`，按生命周期分四组：

| 分组 | 事件 | 触发时机 |
|---|---|---|
| 运行级 | `agent_start` / `agent_end` | 一次 prompt 开始与结束 |
| 回合级 | `turn_start` / `turn_end` | 一个回合（一次模型响应加上它的全部工具执行） |
| 消息级 | `message_start` / `message_update` / `message_end` | 每条消息（含 user、assistant、toolResult） |
| 工具级 | `tool_execution_start` / `tool_execution_update` / `tool_execution_end` | 每次工具调用 |

会话层在这之上又补了一些自己的事件（`agent_settled`、`compaction_start`、`auto_retry_start` 等，见 `agent-session.ts` 的 `AgentSessionEvent`），交互层最终消费的是这个更大的集合。

### 2.4 停止原因（stopReason）

模型的每次响应都以一条 `assistant` 消息收尾，上面的 `stopReason` 字段说明它为什么停下来，定义在 `pi/packages/ai/src/types.ts`：

| 值 | 含义 | 循环的反应 |
|---|---|---|
| `stop` | 模型说完了，没有调用工具 | 检查有没有排队的消息，没有就结束 |
| `toolUse` | 模型想调用工具 | 执行工具，把结果送回去继续 |
| `length` | 输出被 token 上限截断 | 参见第 10.3 节的恢复逻辑 |
| `error` | 请求失败（网络、限流、上下文溢出等） | 参见第 10 节的恢复逻辑 |
| `aborted` | 用户按了 Esc/中断 | 保留已生成的部分内容，结束本轮 |
| `pending` / `deferred` | 流进行中 / 延迟返回 | 内部状态，循环不会直接看到 |

一个关键细节：循环判断「要不要执行工具」的依据是 assistant 消息的 `content` 里有没有 `toolCall` 类型的内容块，而不是看 `stopReason`。大多数提供商在有工具调用时会把 `stopReason` 设成 `toolUse`，但循环本身只认内容块。

---

## 3. 启动阶段：一次会话是怎么装配出来的

在用户输入任何东西之前，`pi/packages/coding-agent/src/main.ts` 的 `main()` 已经完成了装配。理解装配有助于理解后文每个钩子是谁装上去的。

装配的顺序是：

1. **解析参数与配置**：读命令行 flag、全局设置、项目信任状态。
2. **创建会话管理器**：`createSessionManager()`，默认目录是 `~/.braid/agent/sessions/<编码后的cwd>/`，文件名形如 `2026-11-04T15-30-00_<会话ID>.jsonl`（时间戳加会话 ID）。如果带了 `--resume` 则载入既有文件。
3. **创建模型运行时**：`ModelRuntime`（`core/model-runtime.ts`）持有全部模型目录与凭证解析逻辑。凭证来源按优先级排列：本次请求显式传入的 Key、运行时 Key（`--api-key`）、OAuth 登录态、`auth.json` 里存储的 Key、环境变量里的 Key。
4. **创建 Agent**：`core/sdk.ts` 第 403 行附近，`new Agent({...})` 时传入几样关键的东西：
   - `initialState`：模型、思考级别、空工具表、从会话文件恢复的历史消息（`Agent` 构造时若消息数组开头没有 system 消息，会根据 `systemPrompt` 与工具表自动生成一条初始 system 消息插在最前）；
   - `convertToLlm: convertToLlmWithBlockImages`：编码层消息到 LLM 消息的转换函数（外加按设置过滤图片）；
   - `streamFn`：一个包装函数，内部调用 `modelRuntime.streamSimple()`，并顺手启动缓存预热；
   - `transformContext`：把扩展的 `context` 事件接进上下文变换链。
5. **创建 AgentSession**：`new AgentSession({ agent, sessionManager, settingsManager, ... })`。构造函数里（`agent-session.ts` 第 511 行附近）一口气安装了五组钩子，这是理解整个系统行为的核心：
   - `_installAgentToolHooks()`：把扩展的 `tool_call` / `tool_result` 事件挂到 `agent.beforeToolCall` / `agent.afterToolCall`；
   - `_installAgentNextTurnRefresh()`：挂 `agent.prepareNextTurnWithContext`，在每回合之间做压缩检查、刷新系统提示词补丁；
   - `_installAgentRequestProjection()`：挂 `agent.prepareRequest`，每次请求前用会话投影（第 12 节）替换 Agent 状态里的消息，并处理虚拟模型路由；
   - `_installAgentBoundaryHooks()`：包装 `agent.finishTurn`，在回合末尾给扩展一个「要求继续跑」的机会；
   - `agent.subscribe(this._handleAgentEvent)`：订阅全部内核事件，负责把消息写进会话文件。

装配完成后，交互层进入主循环（`interactive-mode.ts` 第 1254 行附近）：

```typescript
// interactive-mode.ts
while (true) {
    const userInput = await this.getUserInput();   // 等编辑器提交一行
    await this.session.prompt(userInput);          // 交给会话层
}
```

这个循环永远在这里等输入，每收到一行就调一次 `session.prompt()`。`prompt()` 内部会一直等到这一轮对话彻底结束（包括全部工具执行、压缩、重试）才返回，然后界面回到编辑器继续等下一句。

---

## 4. 用户输入之后：交互层做了什么

用户在编辑器里敲下回车后，`interactive-mode.ts` 的 `onSubmit` 回调（第 3157 行附近）先做一层分流：

1. **内置界面命令**：`/settings`、`/model`、`/thinking`、`/export`、`/fork` 等直接在界面层处理，根本不进入会话层。
2. **`!` 前缀**：当作 shell 命令直接在本机执行（`!!` 表示输出不进入模型上下文）。结果包成 `bashExecution` 消息追加到转录。
3. **正在压缩中**：普通文本排队，扩展命令照常立即执行。
4. **模型正在回复（isStreaming）**：调用 `session.prompt(text, { streamingBehavior: "steer" })`，这句输入会变成插话（见第 5 节的两种队列）。用户按 `Alt+Enter` 则用 `"followUp"`，变成排队的后续消息。
5. **普通情况**：进入主循环，调 `session.prompt(text)`。

---

## 5. AgentSession.prompt()：输入的七道预处理

`agent-session.ts` 第 2092 行的 `prompt()` 是所有输入的必经之路。按代码顺序，它依次做这些事：

**第一道，等待窗口**。如果会话层正在发 `agent_settled` 事件（上一轮刚结束、正在通知扩展收尾），新的输入会被推进 `_deferredSettledActions`，等收尾完成后再重新执行。这保证收尾通知期间不会突然插入一个新 run。

**第二道，扩展命令**。以 `/` 开头的文本先去扩展命令表里查（`_tryExecuteExtensionCommand`）。查到就当场执行命令的 handler，整个调用到此结束——扩展命令自己决定要不要再向模型发消息（通过 `pi.sendMessage()`）。查不到则继续往下，当作普通文本。

**第三道，压缩互斥**。正在压缩时提交普通 prompt 会直接抛错，界面层在上一节已经提前拦截了大部分这种情况，这里是最后一道保险。

**第四道，扩展的 input 事件**。`_runInputHandlers()` 把文本和图片交给所有注册了 `input` 钩子的扩展。扩展可以返回 `handled`（这行输入我处理了，别发给模型）、可以改写文本、可以替换图片。

**第五道，模板展开**。`/skill:名字 参数` 会被替换成技能文件的完整内容（包在 `<skill>` 标签里，`_expandSkillCommand()`）；`/模板名 参数` 会被替换成提示词模板展开后的文本（`expandPromptTemplate()`）。

**第六道，运行中分流**。如果模型此刻正在回复（`isStreaming` 为真），必须带 `streamingBehavior` 参数，两个值对应两种排队方式：

```mermaid
flowchart LR
    T["运行中的新输入"] -->|"steer"| S["steering 队列<br/>当前回合的工具执行完后、<br/>下一次模型请求前插入"]
    T -->|"followUp"| F["follow-up 队列<br/>整个 agent 本来要停下时<br/>才取出执行"]
```

- **steer（插话）**：消息进入 `agent.steeringQueue`。循环在「本回合工具全部执行完、准备下一次模型请求」的节点取走它，插进转录，让模型在干活的过程中就能看到这句话。适合「别用 Python，改用 Node」这类及时纠偏。
- **followUp（排队）**：消息进入 `agent.followUpQueue`。只有当循环本来要结束（没有工具调用、没有插话）时才会取出来，触发全新的一轮循环。适合「顺便再帮我看看那个文件」这类下一句指令。

两种队列都支持 `"all"`（一次取光）或 `"one-at-a-time"`（一次取最旧一条，剩下的等下一个取用点）两种模式，由设置项控制，默认一次一条。

**第七道，凭证校验**。确认当前模型存在、提供商的凭证可用。OAuth 过期会给出明确的 `/login` 提示。校验失败直接抛错，输入不会被发送。

全部通过后，进入 `_startRun()`。

---

## 6. _startRun 与 _prepareRun：一个 run 的准备工作

`_startRun()`（第 1873 行）先把 `_isAgentRunActive` 置真，从这一刻起会话层认为「忙」，之后的输入都会走上一节的第六道分流。然后调用 `_prepareRun()` 做四件事：

1. **发送前压缩检查**。找到转录里最后一条 assistant 消息，如果它的 token 用量已经接近阈值，先压缩再发（`_checkCompaction`，详见第 10.4 节）。
2. **`before_agent_start` 扩展钩子**。每个扩展都可以：修改系统提示词选项（换工具集、加提示词分节）、用 `forceSystemPrompt` 整体替换系统提示词、返回附加消息（会和用户消息一起进入转录）。这是扩展影响一次 run 的最大入口。
3. **构造起始消息**。用户文本加上归一化后的图片（图片会按模型能力缩放，超限的会转成文字提示附在正文后面），组成一条 `user` 消息；再把 `_pendingNextTurnMessages`（之前排进来的附加上下文）和扩展返回的消息依次接上。
4. **刷新系统提示词补丁**。`_preparePromptAndToolLoadout()` 对比「转录里当前声明的提示词分节」和「这次要发的新分节」，把差异做成一条 `role: "system"` 的补丁消息插到最前面。模型收到的指令永远反映最新的工具集与提示词，而会话文件里只存增量。

之后是 `await this.agent.prompt(messages)`，控制权进入内核。

---

## 7. Agent.prompt()：内核的运行生命周期

`pi/packages/agent/src/agent.ts` 的 `Agent` 类是有状态封装。`prompt()` 的执行路径：

```mermaid
sequenceDiagram
    participant S as AgentSession
    participant A as Agent
    participant L as runAgentLoop
    participant E as 事件订阅者

    S->>A: prompt(消息数组)
    A->>A: 记录 activeRun（AbortController + 完成信号）
    A->>A: isStreaming = true
    A->>L: runAgentLoop(prompts, 上下文快照, 配置, 事件出口, signal, streamFn)
    loop 每个事件
        L-->>A: emit(event)
        A->>A: 更新内部状态（streamingMessage 等）
        A->>E: 按订阅顺序 await 每个 listener
    end
    L-->>A: 返回全部新消息
    A->>A: finishRun（isStreaming = false）
    A-->>S: prompt() 完成
```

几个对初学者重要的行为：

- **同一时间只能有一个 run**。`prompt()` 发现 `activeRun` 已存在会直接抛错，错误信息明确提示用 `steer()` 或 `followUp()` 排队。会话层在第 5 节已经分流过，这里是内核的自我保护。
- **上下文快照**。`createContextSnapshot()` 把当前的 `messages` 和 `tools` 各浅拷贝一份传给循环。循环内所有的追加都发生在这份拷贝上，同时通过 `processEvents` 的 `message_end` 分支同步回 `Agent._state.messages`，两条路最终一致。
- **失败也是事件**。`runWithLifecycle()` 捕获循环里抛出的任何异常，合成一条 `stopReason: "error"`（或 `"aborted"`）的 assistant 消息，完整走一遍 `message_start` → `message_end` → `turn_end` → `agent_end`。订阅者看到的永远是一套完整的事件序列，不需要处理「事件流中断」的情况。
- **事件的等待语义**。`processEvents()` 先根据事件更新自己的状态（比如 `message_end` 时把消息存进转录），再按订阅顺序逐个 `await` 监听者。会话层的监听者会写文件，所以 `prompt()` 返回时所有消息已经持久化完毕。`agent_end` 事件的监听者也全部完成后，`finishRun()` 才把 `isStreaming` 置回 false——「run 结束」和「agent 空闲」是两个时刻，后者晚于前者。

---

## 8. runLoop：循环的主体结构

`pi/packages/agent/src/agent-loop.ts` 的 `runLoop()`（第 172 行起）是整个 Agent 的心脏。它是一个双循环：

```mermaid
flowchart TB
    START["runAgentLoop:<br/>declareToolChanges 声明工具增量<br/>emit agent_start, turn_start<br/>初始消息逐条 emit message_start/end"] --> INNER

    subgraph OUTER["外层循环（follow-up 驱动）"]
        INNER{"内层循环:<br/>有工具要执行 或 有插话要处理?"}
        INNER -->|"是"| TURN["一个回合"]
        TURN --> INNER
        INNER -->|"否"| FU{"follow-up 队列<br/>有消息?"}
        FU -->|"有"| INJECT["取出作为 pendingMessages<br/>继续外层循环"]
        FU -->|"没有"| EC{"上一回合 finishTurn<br/>要求了显式续跑?"}
        EC -->|"是"| ONE["再跑一个无新消息的回合"]
        EC -->|"否"| END
        INJECT --> INNER
        ONE --> INNER
    end

    END["emit agent_end<br/>循环结束"]
```

外层循环处理「本来要停了但用户又排了新话」的情况；内层循环处理「模型在连续调用工具」和「用户在运行中插话」的情况。每个回合（`TURN`）展开后是这样的：

```mermaid
flowchart TB
    A["prepareNextTurn(上一回合快照)<br/>会话层在此检查阈值压缩、<br/>生成系统提示词补丁消息"] --> B
    B["注入 preparedMessages + pendingMessages<br/>(declareToolChanges 先补工具增量声明)<br/>逐条 emit message_start / message_end"] --> C
    C["prepareRequest()<br/>会话层在此做会话投影替换、<br/>虚拟模型路由、请求前压缩"] --> D
    D["streamAssistantResponse()<br/>请求模型并消费流式事件"] --> E{"assistant 消息里<br/>有 toolCall 内容块?"}
    E -->|"没有"| H["finishTurn → turn_end"]
    E -->|"有"| F["执行工具闭环（第 9 节）<br/>产生 toolResult 消息"]
    F --> H
    H --> I{"finishTurn 决策?"}
    I -->|"end"| END2["agent_end，结束"]
    I -->|"continue"| J["显式续跑标记，内层继续"]
    I -->|"无"| K{"有工具结果 或 steering 队列非空?"}
    K -->|"是"| A
    K -->|"否"| INNER_EXIT["退出内层循环"]
```

下面逐段展开。

### 8.1 回合开头：prepareNextTurn

每个新回合开始前，循环调用 `config.prepareNextTurn(上一回合的快照)`。会话层安装的 `_installAgentNextTurnRefresh()`（`agent-session.ts` 第 898 行）在这里做两件事：

- **阈值压缩**：`_compactBeforeNextAssistantResponse()` 检查会话投影的 token 估算是否超过 `contextWindow - reserveTokens`（默认保留 16384 token），超过就先跑一次自动压缩，再用压缩后的投影替换回合上下文。
- **系统提示词刷新**：重新计算当前工具集对应的提示词分节，与转录里已声明的分节做 diff，差异部分作为一条 `system` 补丁消息返回，循环会把它注入消息流。

因为压缩可能要花好几十秒（要调一次模型），返回后循环会再拉一次 steering 队列，防止压缩期间用户插的话被漏掉。

### 8.2 消息注入与工具增量声明

排在回合开头的消息（插话、压缩产物、扩展消息）进入转录前，先过 `declareToolChanges()`（`agent-loop.ts` 第 342 行）。这个函数对比「转录里 system 消息累计声明的工具」和「`context.tools` 里真正可执行的工具」，把差集（新增了哪些、移除了哪些）写进一条 system 消息的 `toolsAdded` / `toolsRemoved` 字段。

这个设计值得单独说明：**Pi 的转录是自包含的**。哪些工具可用这个信息直接记录在转录的 system 消息里，模型的请求里也带着同样的声明。恢复一个会话时，只要重放这些声明就能还原当时的工具集，不需要外部状态。会话层 `_restoreToolsFromTranscript()`（`agent-session.ts` 第 1830 行）在恢复会话时就是这么做的。

### 8.3 请求前的最后一道钩子：prepareRequest

循环马上要向模型发请求了，先调 `config.prepareRequest()`。会话层在这里（`_installAgentRequestProjection()`，第 787 行）做了三件事：

1. **用会话投影替换上下文**。循环手里的上下文来自 Agent 状态的内存数组，而会话层以会话文件为准。这里用 `sessionManager.buildSessionProjection()` 重建的消息数组替换掉内存版本，保证发出去的内容、写进文件的内容、恢复会话后重放的内容三者完全一致。
2. **虚拟模型路由**。如果用户选的是「虚拟模型」（一个会按规则转发到不同真实模型的别名），在这里解析出真正要请求的模型。
3. **请求前压缩**。替换投影后再查一次阈值，必要时压缩。

### 8.4 streamAssistantResponse：一次模型请求的完整解剖

这是每次回合里最核心的一段（`agent-loop.ts` 第 390 行）。它分四个阶段：

**阶段一，上下文变换。** `config.transformContext(messages)` 依次执行会话层安装的变换链：

- 扩展的 `context` 事件（可以增删消息）；
- 隐藏声明过滤（被 `prepareLoadout` 钩子隐藏的工具，从历史 system 消息的声明里抹掉，保持前后一致）；
- 强制提示词投影（如果这次 run 被 `before_agent_start` 设了 `forceSystemPrompt`，把所有 system 消息折叠成一条以强制文本开头的头部消息）。

**阶段二，转换成 LLM 消息。** `config.convertToLlm(messages)` 把编码层消息翻译成四种基本角色：

- `bashExecution` → `user` 文本（`!!` 执行的会被丢弃）；
- `custom` → `user`；
- `compactionSummary` / `branchSummary` → `user` 文本，包在 `<summary>` 标签里，前后有固定措辞让模型知道这是历史摘要；
- 四种基本角色原样保留。

**阶段三，发出流式请求。** `streamFn` 是装配时传进来的包装函数，调用链是：`modelRuntime.streamSimple(model, context, options)` → `prepareRequest()` 解析凭证、合并请求头 → 具体 Provider（比如 `providers/anthropic.ts` 的 Anthropic Messages 实现）把 `Message[]` 转换成该厂商 API 的格式，发 HTTP 请求，把 SSE 数据流解析成统一的事件序列。

这里有一条重要的契约，写在 `pi/packages/agent/src/types.ts` 的 `StreamFn` 注释里：**streamFn 不允许用异常报告失败**。网络错误、限流、模型不存在的各种情况，最终都编码成一条 `stopReason: "error"` 的 assistant 消息，通过 `error` 事件发出来。循环因此可以写成直线逻辑，到处都是「消息完成了，看看它为什么停」。

**阶段四，消费事件并转发。** 循环对收到的每个事件做同样形状的处理：

| Provider 层事件 | 循环的动作 | 发出的 Agent 层事件 |
|---|---|---|
| `start` | 把 partial 消息放进转录尾部 | `message_start` |
| `text_delta` 等增量 | 用事件携带的 partial 快照替换转录尾部的消息 | `message_update`（附带原始事件） |
| `done` / `error` | 用 `stream.result()` 拿到带 usage 的最终消息，替换回转录 | `message_end` |

界面上的「逐字打印」效果就是 `message_update` 驱动的：每个 delta 事件都带着此刻的完整消息快照，交互层拿到后重画那一条消息。

### 8.5 回合结尾：finishTurn 与 turn_end

assistant 消息落定后，循环把 `{ message, toolResults, context, newMessages }` 打包传给 `config.finishTurn()`。会话层包装的版本（第 886 行）先触发扩展的 `turn_end` 边界事件（扩展可以在这里写会话条目、要求继续跑），再调用上一层的 finishTurn。

之后循环发 `turn_end` 事件，然后看三样东西决定去向：

1. `finishTurn` 返回了 `{ action: "end" }` → 立即结束；
2. 本回合有工具结果，或者 steering 队列非空 → 继续内层循环（下一回合）；
3. `finishTurn` 返回了 `{ action: "continue" }` → 记一个「显式续跑」标记，即使没有工具和插话也再跑一回合（只多一回合）。

---

## 9. 工具执行闭环

### 9.1 总体流水线

assistant 消息里每个 `toolCall` 内容块都会走同一条流水线（`agent-loop.ts` 第 518 行的 `executeToolCalls()` 起）：

```mermaid
flowchart TB
    TC["toolCall 块<br/>(name, arguments, id)"] --> FIND{"按 name 找工具"}
    FIND -->|"找不到"| ERR1["立即产出错误 toolResult:<br/>'Tool xxx not found'"]
    FIND -->|"找到"| PREP["prepareArguments()<br/>工具自带的参数兼容修正"]
    PREP --> VAL["validateToolArguments()<br/>按 JSON Schema 校验参数"]
    VAL -->|"校验失败"| ERR2["错误 toolResult:<br/>校验错误信息"]
    VAL --> BEFORE{"beforeToolCall 钩子"}
    BEFORE -->|"block: true"| ERR3["错误 toolResult:<br/>钩子给的原因"]
    BEFORE -->|"放行"| EXEC["tool.execute(id, args, signal, onUpdate)<br/>执行期间 onUpdate → tool_execution_update"]
    EXEC -->|"抛异常"| ERR4["错误 toolResult:<br/>异常消息"]
    EXEC -->|"正常返回"| AFTER["afterToolCall 钩子<br/>可改写 content / isError / terminate"]
    AFTER --> RESULT["构造 toolResult 消息<br/>按 toolCallId 配对"]
    ERR1 & ERR2 & ERR3 & ERR4 --> RESULT
    RESULT --> PUSH["追加进转录，emit message_start/end"]
```

每个环节产出的结果形状完全一致：一条 `role: "toolResult"` 的消息，`isError` 标记成败。**错误永远是数据，永远走同一条路回到模型**。模型看到错误结果后自己决定怎么补救（换参数重试、换工具、直接告诉用户）。这是整个循环能稳定运转的基石。

### 9.2 并发执行与结果排序

一条 assistant 消息可能同时带多个工具调用（比如同时读三个文件）。执行策略：

- 全部工具都允许并发时（默认），先按顺序做完全部预检（找工具、校验、钩子），再把真正的执行放进 `Promise.all()` 并发跑；
- 只要有任何一个工具声明了 `executionMode: "sequential"`，整批退化为逐个执行。内建工具里没有声明它的（bash 也没有），并发是常态；
- 并发的文件修改靠另一层保护串行化：`edit` / `write` 的执行体包在 `withFileMutationQueue()` 里（`tools/file-mutation-queue.ts`），同一真实路径的修改按提交顺序排队，不同文件之间照常并发。

并发时的输出顺序有一条精心设计的规则：`tool_execution_end` 事件按**完成顺序**发（谁先跑完谁先报），而 `toolResult` 消息按 **assistant 声明的源顺序**统一发。前者让界面及时刷新，后者保证转录里的消息顺序永远确定——同一个会话无论重放多少次，模型看到的上下文顺序都一样。这段逻辑在 `executeToolCallsParallel()`（第 596 行）里，先收集全部结果再统一发消息。

### 9.3 提前终止

每个工具结果可以带 `terminate: true`。当**一批**工具调用的所有结果都是 `terminate: true` 时，循环把 `hasMoreToolCalls` 置为 false，这一批执行完就不再请求模型。`beforeToolCall` 钩子也可以在拦截工具时附带 `terminate`，效果相同。这个机制用于「工具已经代表了最终答案，不需要模型再总结」的场景。

---

## 10. 失败恢复：重试、溢出、压缩

循环本身遇到 `stopReason: "error"` 会直接结束这个 run，恢复工作全部由会话层在 run 结束后接手。`_startRun()` 里 `agent.prompt()` 之后有一个 `while` 循环（第 1900 行附近），每轮调用 `_handlePostAgentRun()` 依次判断：要不要重试、要不要压缩恢复、要不要继续处理排队的消息。分三种情况来看：

### 10.1 自动重试（可重试错误）

判断标准在 `_isRetryableError()`（第 3769 行）：它调用 `braid-ai` 的 `isRetryableAssistantError()`（`ai/src/utils/retry.ts`），按错误消息里的正则模式判断。可重试的是**暂时性**错误：过载（overloaded）、限流（429 / too many requests）、服务器错误（500 / 502 / 503 / 504 等）、流被中断等；配额耗尽、账户欠费这类不可恢复的 429 被单独排除在外；上下文溢出属于另一条路径，不在这里重试。

重试流程（`_prepareRetry()`，第 3822 行）：

1. 重试计数加一，超过 `maxRetries` 就放弃；
2. 发 `auto_retry_start` 事件（界面显示等待倒计时）；
3. **把这次失败的 assistant 消息从模型上下文里剔除**。用 `_omitRecoveryAttempt()` 写一条 `context_edit` 条目到会话文件（replacement 为 null 表示删除该消息及其工具结果），再刷新内存投影。这一步很关键：失败的空响应留在会话文件里作为历史，但模型下次看到的上下文里没有它；
4. 按尝试次数指数退避等待（`retryDelayMs()`：`baseDelayMs × 2^(第几次尝试 - 1)`，封顶在 `maxAgentDelayMs`）；
5. 返回 true，`_startRun` 的循环调 `agent.continue()` 从当前转录继续（转录尾部是 user 或 toolResult 消息，正好是请求要求的形状）。

### 10.2 上下文溢出恢复

`_checkCompaction()`（第 3011 行）识别两类溢出：明确的溢出错误（提供商报 context length exceeded），以及「assistant 消息的 usage 显示输入 token 已超过模型窗口」。处理方式是「压缩后重试」：

1. 同样先把失败消息从上下文剔除；
2. 执行一次自动压缩（reason 为 `"overflow"`）；
3. 如果原来那回合还没产出完整回答（`stopReason` 不是 `stop`），压缩后 `agent.continue()` 让模型重新生成；
4. 每次溢出只允许一次恢复尝试（`_overflowRecoveryAttempted` 标记），再失败就把错误如实呈现给用户。

`length` 截断有对应的恢复路径（`isRecoverableLength`）：输出在没到模型标称上限时被截断，也走压缩重试。

### 10.3 length 截断时的工具调用保护

`runLoop` 里有一段专门的防御逻辑（第 278 行附近的 `failToolCallsFromTruncatedMessage()`）：如果 assistant 消息因 `length` 截断，它携带的**所有**工具调用一律不执行，直接逐个生成错误结果——「这次响应被 token 上限截断，参数可能不完整，请重新发起调用」。原因是流式工具调用的参数是边收边拼的 JSON，截断后可能恰好还解析得通，但内容已经缺了一截，执行这种调用风险太大。

### 10.4 阈值压缩

与溢出无关的日常压缩。三个触发点协同工作：

- 新 run 开始前（`_prepareRun` 第一步）；
- 每个回合之间（`prepareNextTurn` 里的 `_compactBeforeNextAssistantResponse`）；
- run 结束后（`_handlePostAgentRun` 里的 `_checkCompaction`）。

判定公式（`compaction.ts` 第 267 行）：`上下文 token 估算 > contextWindow - reserveTokens`。token 估算优先用最后一条有效 assistant 消息的 usage（`input + output + cacheRead + cacheWrite`），其后的新消息按「字符数 ÷ 4」保守估算。

压缩的执行（`_runAutoCompaction()`，第 3157 行）：

1. `prepareCompaction()` 在会话投影上找切点：从尾部向前累计 token，越过 `keepRecentTokens`（默认 20000）预算时在合法切点中选取。合法切点是 user / assistant / bashExecution / custom 等消息的位置，**toolResult 永远不是切点**（它的工具调用必须跟着它一起保留）；切在带工具调用的 assistant 消息上时，它的工具结果会跟着进入保留区。实在避不开把一个回合切成两半时，回合前半段单独总结（split turn）；
2. 把切点之前的全部对话序列化，用固定的 `SUMMARIZATION_PROMPT` 调一次模型生成摘要，同时从工具调用里提取「读过哪些文件、改过哪些文件」追加进摘要；
3. 把摘要写成一条 `compaction` 条目追加到会话文件（包含 `firstKeptEntryId`，即保留区第一条的 ID）；
4. 之后的每次上下文重建里，压缩条目贡献摘要消息，切点之后的原始条目原样保留，中间的部分不再出现。

手动 `/compact` 命令走同一条压缩实现，只是 reason 为 `"manual"`，且允许带自定义指令。

---

## 11. 事件流的消费：界面刷新与会话落盘

内核每发一个事件，会话层的 `_handleAgentEvent()`（第 1103 行）都会收到，它按顺序做三件事：

1. **先转发给扩展**（`_emitExtensionEvent`），扩展可以基于事件做任意反应；
2. **转发给自己的公开订阅者**（交互层）；
3. **处理持久化**：`message_end` 事件到达时，custom 消息调 `appendCustomMessageEntry()`，其余四种角色调 `sessionManager.appendMessage()`。每条消息当场落盘，进程在任何时刻被杀掉都至多丢一条正在生成的消息。

交互层拿到同一批事件后渲染：`message_update` 逐字刷新当前回复；`tool_execution_start` 显示「正在执行 read」；`tool_execution_end` 把工具调用折叠成一行结果；`compaction_start/end` 显示压缩进度；`auto_retry_start` 显示重试倒计时。

最后，run 彻底结束后会话层发 `agent_settled` 事件（`_emitAgentSettled()`，第 1078 行）。这是「会话层确认一切收尾完毕」的信号，此时缓冲的输入才会被处理。

---

## 12. 会话文件：树形结构与投影

### 12.1 文件长什么样

`SessionManager`（`session-manager.ts` 第 987 行）管理的会话文件是 JSONL，每行一个 JSON 对象。第一行是会话头（版本、ID、创建时间、cwd、父会话），之后每条是一个条目：

```json
{"type":"message","id":"e1","parentId":null,"timestamp":"...","message":{"role":"system","content":"..."}}
{"type":"message","id":"e2","parentId":"e1","timestamp":"...","message":{"role":"user","content":"修复 README 的错别字"}}
{"type":"message","id":"e3","parentId":"e2","timestamp":"...","message":{"role":"assistant","content":[...]}}
```

每个条目带 `id` 和 `parentId`，整份文件因此是一棵树。`/fork` 命令从历史某个节点分出新枝、`/clone` 复制整个会话，都只是在新旧节点间建立不同的 `parentId` 链，零拷贝。

写入策略（`_persist()`，第 1172 行）：第一次写入时把内存里已有的全部条目一次性写出，之后每条新条目用 `appendFileSync` 追加一行。永远只追加、永不改写历史。

### 12.2 投影：从树到模型上下文

`buildSessionProjection()`（第 543 行）把树变成「模型此刻应该看到的消息数组」：

1. 从当前叶子沿 `parentId` 走回根，得到当前分支的路径；
2. 应用 `context_edit` 条目（重试剔除、用户编辑消息都是这种条目，replacement 为 null 表示删除）；
3. 遇到最新的 `compaction` 条目时：它贡献一条摘要消息，然后跳到 `firstKeptEntryId` 保留切点之后的条目，更早的原始条目不再进入上下文；
4. 输出 `{ entries, messages, thinkingLevel, model }`。

第 8.3 节提过，每次请求模型前都会用投影替换内存上下文。所以「会话文件里的树」是唯一事实，内存数组只是缓存。

---

## 13. 中断的传播

用户按 Esc 触发 `session.abort()`，最终落到 `Agent.abort()`：只是把 `activeRun.abortController` 的信号置为终止。这个 `signal` 在创建时就传进了循环，循环在三个位置检查它：

- 每次工具执行前（`prepareToolCall` 与执行闭包里）：已终止的工具直接产出 `"Operation aborted"` 的错误结果；
- 工具执行中：`signal` 传给了 `tool.execute()`，长任务（bash、网络请求）内部监听它自行提前退出；
- 流式响应中：终止信号传给 HTTP 层，响应中断，`streamFn` 按契约产出 `stopReason: "aborted"` 的消息。

已生成的部分内容不会被丢弃：partial 消息已经进了转录，`aborted` 消息收尾后正常走完 `turn_end` 与 `agent_end`，会话文件里留下这次不完整的尝试。用户下一次输入时，模型自然能看到之前的半截回答。

---

## 14. 走一遍完整例子

把前面的所有环节串起来。用户在 Pi 里输入：

> 帮我修复 README.md 里的错别字

**第 0 步（早已完成）**：装配。会话文件已创建，八个内建工具已注册（默认激活 read / bash / edit / write），系统提示词的第一条 system 消息已带着工具声明落盘。

**第 1 步**：交互层 `onSubmit` 收到文本，没有命令前缀，走主循环调 `session.prompt(text)`。

**第 2 步**：七道预处理全部通过（不是扩展命令、没有在压缩、扩展没拦截、没有模板、agent 空闲、凭证有效），进入 `_startRun`。

**第 3 步**：`_prepareRun` 检查上一条 assistant 消息的 token 用量，没超阈值；`before_agent_start` 钩子没有修改任何东西；构造出 `user` 消息；提示词分节没有变化，不产生补丁。

**第 4 步**：`agent.prompt([user消息])`。内核发 `agent_start`、`turn_start`、`message_start/end`（user 消息）。会话层收到 `message_end`，把这条 user 消息追加进会话文件。界面把用户的输入画进聊天区。

**第 5 步（回合 1）**：`prepareNextTurn` 没活干（这是第一回合）；没有 pending 消息；`prepareRequest` 用会话投影替换上下文；`streamAssistantResponse` 把转录（system 头 + user 消息）交给 `ModelRuntime.streamSimple`，凭证解析通过，HTTP 请求发往模型提供商。

**第 6 步**：SSE 流回来。`message_update` 事件一个个到达，界面逐字打印模型的回复。最终消息里有 thinking 块和一个 toolCall 块：`read {path: "README.md"}`，`stopReason: "toolUse"`。

**第 7 步**：循环发现 toolCall 块，进入工具闭环。找到 read 工具 → 参数校验通过 → `beforeToolCall` 放行 → `tool.execute()` 读出文件内容（假设 3KB，不触发截断）→ `afterToolCall` 归一化 → 构造 `toolResult` 消息。过程中 `tool_execution_start/update/end` 让界面显示「读取 README.md，50 行」。结果消息追加进转录、落盘，回合以 `turn_end` 收尾。

**第 8 步（回合 2）**：`hasMoreToolCalls` 为真，内层循环继续。`prepareNextTurn` 检查阈值（几十 KB 的上下文离 16384 的保留线还远）；注入队列是空的；第二次模型请求带着完整转录发出：system + user + assistant(read 调用) + toolResult(文件内容)。

**第 9 步**：模型这次返回一段 thinking、一个 `edit` 的 toolCall（修正某个词）、一段说明文字。工具闭环执行 `edit`，产出 diff 详情。`turn_end` 后还有工具结果，进入回合 3。

**第 10 步（回合 3）**：第三次请求发出。模型确认修改完成，返回纯文本总结，没有 toolCall 块，`stopReason: "stop"`。

**第 11 步**：`finishTurn` 没有特殊决策；steering 队列空；follow-up 队列空；没有显式续跑标记。`agent_end` 发出，run 结束。

**第 12 步**：`_handlePostAgentRun` 检查最后一条消息：不是错误、不超阈值、队列空。`_runBeforeSettleBoundary` 无扩展处理。`_startRun` 的 while 循环退出，finally 块发 `agent_settled`。`session.prompt()` 返回，交互层主循环回到编辑器，等待下一句输入。

从用户视角看：敲了一句话，看见模型读了文件、改了一个词、说了一段话。底层一共发生了三次模型请求、两次工具执行、三回合循环、若干次会话文件追加。

---

## 15. 初学者最容易困惑的五个问题

**问题一：为什么循环不会无限跑下去？**

内层循环的继续条件是「有工具调用或有待处理插话」。模型迟早会返回一条没有 toolCall 的消息（`stopReason: "stop"`），此时若队列也空、没人要求续跑，循环自然结束。唯一的风险是模型反复调用工具不停手，Pi 通过 provider 端的最大输出限制和用户随时可按的 Esc 兜底。

**问题二：工具是并发的，上下文顺序会不会乱？**

不会。事件按完成顺序发（界面及时刷新），toolResult 消息按 assistant 声明顺序发（上下文顺序确定）。见第 9.2 节。

**问题三：为什么失败不抛异常？**

两层原因。模型请求层的契约要求 `streamFn` 把一切失败编码成 `stopReason: "error"` 的消息（第 8.4 节）；工具执行层的所有错误都变成 `isError: true` 的 toolResult（第 9.1 节）。循环因此是一条直线，恢复逻辑集中在会话层的一个地方（第 10 节）。

**问题四：模型怎么知道有哪些工具？**

两条路配合。请求结构里带工具声明（由转录里 system 消息的 `toolsAdded` 重放得出）；系统提示词的分节里写明每个工具的用法要点（`buildSystemPromptSections()`）。工具集变化时，循环的 `declareToolChanges()` 自动补一条增量声明的 system 消息（第 8.2 节）。

**问题五：会话恢复后模型怎么还能接着聊？**

会话文件是自包含的：系统提示词、工具声明、全部消息、压缩摘要都在里面。恢复时重建投影（第 12.2 节），把投影消息灌回 Agent 状态，工具集从转录声明还原（第 8.2 节提到的 `_restoreToolsFromTranscript`）。之后的一切行为与不间断的会话完全一致。

---

## 16. 源码阅读路线

按这个顺序读，每一步都有前一步的铺垫：

1. `pi/packages/agent/src/types.ts`：`AgentEvent`、`AgentTool`、`AgentContext`、`AgentMessage`，先把名词的形状看清；
2. `pi/packages/ai/src/types.ts`：`Message` 四种角色、`AssistantMessageEvent`、`StopReason`；
3. `pi/packages/ai/src/utils/transcript.ts`：`normalizeContext`、`getCurrentSystemMessage`，理解「转录自包含」的设计；
4. `pi/packages/agent/src/agent-loop.ts`：全文精读 `runLoop()` 与 `streamAssistantResponse()`，这是循环的核心；
5. `pi/packages/agent/src/agent.ts`：`Agent` 类的 `prompt()`、`runWithLifecycle()`、`processEvents()`；
6. `pi/packages/coding-agent/src/core/agent-session.ts`：`prompt()`、`_startRun()`、`_prepareRun()`、`_handleAgentEvent()`、`_handlePostAgentRun()`；
7. `pi/packages/coding-agent/src/core/session-manager.ts`：`buildSessionProjection()` 与条目类型；
8. `pi/packages/coding-agent/src/core/compaction/compaction.ts`：`shouldCompact()`、`prepareCompaction()`、`compact()`；
9. `pi/packages/coding-agent/src/core/tools/`：任意挑 `read.ts` 与 `bash.ts` 对照第 9 节看执行细节；
10. `pi/packages/coding-agent/src/modes/interactive/interactive-mode.ts`：只看 `onSubmit` 与主循环（第 3157 行与第 1254 行附近），了解输入分流。

本仓库的 `docs/learning/007-minimal-agent-loop.md` 与 `014-agent-session-orchestration.md` 是这份文档的 Python 重构视角版本，可以配合阅读。
