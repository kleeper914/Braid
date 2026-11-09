# 009 — 并行工具与钩子（S07）：让一批调用同时跑，又不打乱顺序

> 对应 PLAN.md：**S07 并行工具与钩子**
> 上游基线：Pi 1.4.0（见 [source-baseline.md](./source-baseline.md)）
> 本次范围：`braid_agent/tools.py`（执行方式、`terminate`）、`braid_agent/types.py`（两个钩子的
> 输入与返回值、配置字段）、`braid_agent/loop.py`（预检/执行两段式、并发批次、早停）、
> `examples/s07_parallel.py`、三份测试、PARITY P-25 / P-26

---

## 0. 这次改动换来了什么

S06 的工具批次是"一个做完再做下一个"。S07 之后，同一批调用可以同时跑，代价是必须同时
维持三套顺序：

| 顺序 | 谁在看 | 规则 |
|---|---|---|
| `tool_execution_start` | UI（"开始调用"状态） | 预检串行，严格按助手消息里的调用顺序 |
| `tool_execution_end` | UI（"这条跑完了"） | 按**完成**顺序，快的先发 |
| 工具结果消息 | 模型（下一回合的输入） | 按**源**顺序，与调用一一对位 |

外加两个钩子和一个早停开关：

- `before_tool_call`：参数校验之后、执行之前。返回 `block=True` 即不执行，但仍产出一条
  `is_error=True` 的结果（模型能看到"被拦了、为什么"）。
- `after_tool_call`：执行之后、发事件之前。字段级替换结果，未提供的字段保持原值。
- `terminate`：整批结果都为 `True` 时，这一回合结束后不再请求模型。

一批调用的生命周期如下。

```mermaid
flowchart TD
    A["assistant 消息里的 N 个 toolCall"] --> B{"配置或任一工具要求串行？"}
    B -- 是 --> S["逐个：start → 预检 → 执行 → 收尾 → end → 结果消息"]
    B -- 否 --> C["预检阶段（串行）"]
    C --> C1["对每个调用：<br/>tool_execution_start<br/>修补参数 → schema 校验<br/>before_tool_call"]

    C1 --> D{"有结论？<br/>未知工具 / 参数非法 / 被拦截"}
    D -- 是 --> D1["立刻发 tool_execution_end<br/>记入 outcomes[i]"]
    D -- 否 --> E["记入 prepared[i]：工具 + 已校验参数"]

    D1 --> F["执行阶段（并发）"]
    E --> F
    F --> F1["每个 prepared 一个任务：<br/>已取消？→ Operation aborted<br/>否则 execute → after_tool_call → end"]
    F1 --> G["等全部收尾"]
    G --> H["按源顺序发工具结果消息<br/>（message_start / message_end）"]
    H --> I{"整批 terminate？"}
    I -- 是 --> J["turn_end → agent_end"]
    I -- 否 --> K["turn_end → turn_start（下一回合）"]
```

---

## 1. 原项目如何实现

### 1.1 分派：一个工具就能把整批拉回串行

`executeToolCalls`（`agent-loop.ts:518-533`）只看两件事：

```text
hasSequentialToolCall = toolCalls.some(tc => tools.find(t => t.name === tc.name)?.executionMode === "sequential")
if (config.toolExecution === "sequential" || hasSequentialToolCall) → 串行
否则 → 并发
```

方向只有一个：**拉向保守**。单个工具无法把批次变成并发，因为"同批里有没有必须独占的
调用"是批级信息，单个工具看不到。

### 1.2 预检：三种命运与钩子的位置

`prepareToolCall`（`agent-loop.ts:718-787`）返回 `prepared` 或 `immediate`，四件事收在一个
`try` 里：

| 情况 | 结果 |
|---|---|
| 工具名找不到 | `immediate` + `Tool <name> not found` |
| `prepareArguments` 抛错 | `immediate` + 异常文本 |
| schema 校验失败 | `immediate` + 校验错误（字段路径 + 收到的原文） |
| `beforeToolCall` 返回 `block` | `immediate` + `reason`（默认 `Tool execution was blocked`） |
| `beforeToolCall` 抛错 | `immediate` + 异常文本 |
| 都通过，但 `signal.aborted` | `immediate` + `Operation aborted` |
| 都通过 | `prepared`：工具对象 + 已校验参数 |

两个细节值得记：

- **钩子在参数校验之后**。拦一条参数不合法的调用没有意义（它本来就不会执行），而权限
  检查需要真实参数——决定放行与否的正是"要动哪个文件"。
- **预检必须串行**。钩子可能弹权限框、查远程 ACL；并发跑会让"允许 A、拒绝 B"的决定在
  时间上互相穿插，用户看到两个框同时弹出来。

### 1.3 并发：延迟闭包 + `Promise.all`

`executeToolCallsParallel`（`agent-loop.ts:596-670`）里有一处容易看漏：

```text
for (toolCall of toolCalls) {
    emit(tool_execution_start)
    preparation = await prepareToolCall(...)
    if (preparation.kind === "immediate") {
        emitToolExecutionEnd(...)          // 立刻发，不排队
        finalizedCalls.push(结论)
        continue
    }
    finalizedCalls.push(async () => { ... })  // 只放闭包，不执行
}
ordered = await Promise.all(finalizedCalls.map(entry => entry()))
for (finalized of ordered) {              // 注意：按源顺序
    emitToolResultMessage(createToolResultMessage(finalized))
}
```

三个含义：

1. **执行在全部预检之后才开始**。闭包只是被收集，`Promise.all` 才真正调用它们。所以
   "两个 start 都在第一个 end 之前"是契约，不是巧合。
2. **结束事件在闭包里发**，因此按完成顺序。它同时承担"这条结束了"的实时通知。
3. **结果消息在 `Promise.all` 之后按源顺序发**。`Promise.all` 保序，`ordered` 与
   `toolCalls` 一一对应。

### 1.4 收尾：字段级合并与 `structuredContent`

`finalizeExecutedToolCall`（`agent-loop.ts:869-920`）：

```text
afterResult = await config.afterToolCall({... result, isError ...})
structuredContent = afterResult.structuredContent ?? (afterResult.content ? undefined : result.structuredContent)
result = { ...result,
           content:    afterResult.content    ?? result.content,
           details:    afterResult.details    ?? result.details,
           usage:      afterResult.usage      ?? result.usage,
           terminate:  afterResult.terminate  ?? result.terminate }
if (structuredContent === undefined) delete result.structuredContent
else result.structuredContent = structuredContent
isError = afterResult.isError ?? isError
```

- **不做深合并**：给了 `details` 就整块替换。深合并会让"我改了一个字段"变成"我把工具的
  details 结构改了一半"，调用方再也说不清最终结果是谁写的。
- **`structuredContent` 的连带规则**：换了 `content` 却没给 `structuredContent`，旧的结构化
  结果必须丢弃。两者是同一份结果的两种形态，只换一半等于交给调用方两份互相矛盾的数据。
- **钩子抛错**：整条结果换成错误，`catch` 里不保留任何已合并的字段。

### 1.5 早停：为什么要求"整批都为真"

`shouldTerminateToolBatch`（`agent-loop.ts:700-702`）只有一行：

```text
finalizedCalls.length > 0 && finalizedCalls.every(f => f.result.terminate === true)
```

`every` 而不是 `some`：一个工具说"我做完了"，另一个说"还得再查一次"，整批就该继续。
只有全部表态"到此为止"，跳过下一回合才是安全的——否则模型永远看不到另一条结果。

### 1.6 取消：上游的两处 `break`

- 串行路径：每个调用结束后 `if (signal?.aborted) break`，**剩下的调用什么结果都没有**。
- 并发路径：预检循环里 `if (signal?.aborted) break`；闭包开头再检查一次，命中就产出
  `Operation aborted`。

两处 `break` 的代价是转录里留下没有 `toolResult` 的 `toolCall`。下一回合的请求要求每个
调用都有对应结果，所以取消之后通常无法再继续对话（PARITY P-25 是 Python 侧不同的选择）。

---

## 2. 本次做了什么

### 2.1 文件映射

| 上游 | Python | 说明 |
|---|---|---|
| `types.ts:47` `ToolExecutionMode` | `braid_agent/tools.py` 的 `ToolExecutionMode` | 与 `execute.ts` 的取值一致 |
| `types.ts:466-499` `AgentTool.executionMode` | `AgentTool.execution_mode` | 单工具覆盖 |
| `types.ts:423-446` `AgentToolResult.terminate` | `AgentToolResult.terminate` | 早停建议 |
| `types.ts:66-132` 钩子的上下文与返回值 | `braid_agent/types.py` 六个类型 | 见 §2.2-② |
| `types.ts:308-341` `toolExecution` / 两个钩子 | `AgentLoopConfig` 三个字段 | 默认 `"parallel"` |
| `agent-loop.ts:518-533` `executeToolCalls` | `_execute_tool_calls` + `_requires_sequential` | 分派 |
| `agent-loop.ts:540-594` `executeToolCallsSequential` | `_execute_tool_calls_sequential` | 复用 `run_tool_call` |
| `agent-loop.ts:596-670` `executeToolCallsParallel` | `_execute_tool_calls_parallel` | 两段式 + `TaskGroup` |
| `agent-loop.ts:700-702` `shouldTerminateToolBatch` | `_should_terminate` | 同一条 `all` 规则 |
| `agent-loop.ts:704-787` `prepareToolCall*` | `_prepare_tool_call` | 一个函数返回两种形态 |
| `agent-loop.ts:831-867` `executePreparedToolCall` | `_execute_prepared_tool_call` | 单调时钟计时 |
| `agent-loop.ts:869-920` `finalizeExecutedToolCall` | `_finalize_tool_call` + `_apply_after_override` | 合并与连带规则 |
| `agent-loop.ts:821-829` `runToolCall` | `run_tool_call`（扩展了两个必需参数） | 供工具内部调用别的工具 |

### 2.2 七个关键决策

**① 预检与执行拆成两段，`run_tool_call` 保留为"一段式"入口。**

`run_tool_call` 是给"工具内部再调用别的工具"（S19 的 MCP 工具）用的，它不需要事件、不需要
并发，只需要"跑一次调用并拿到结果"。批次路径则把同样三段拆开来单独调用：预检要串行、
执行要并发、收尾要能在各自的任务里完成。硬把批次塞进 `run_tool_call` 会导致要么预检并发
（错），要么执行串行（S06 的老问题）。

**② 钩子的上下文与返回值各自成 dataclass，而不是传一堆参数。**

`BeforeToolCallContext` 带 `assistant_message` / `tool_call` / `args` / `context` 四项；
`BeforeToolCallResult` 只有 `block` / `reason` / `terminate`。dataclass 让"钩子能看到什么"
成为一个可读的契约，也让 `AfterToolCallResult` 的"`None` = 不覆盖"能用默认值直接表达。

**③ 执行阶段用 `asyncio.TaskGroup`，不用 `gather`。**

`gather(return_exceptions=True)` 会把取消也收成"一个返回值"，于是"这批被取消了"和"某个
工具失败了"混在一起，必须在调用点再拆一遍。`TaskGroup` 在成员抛异常时取消其余成员并把
异常聚合成 `ExceptionGroup`；`CancelledError` 也会正确传播。我们的 `execute` 已经捕获了
所有 `Exception`，所以走到 `TaskGroup` 的只可能是真正的取消或编程错误——两者都该中断。

**④ 并发任务共用一个事件发送锁。**

`await emit(event)` 在订阅者那里会让出控制权：一个任务交完事件正在等订阅者，另一个任务
就开始交自己的事件，两个回调在时间上重叠。UI 与持久化写入都需要"一条事件完整处理完"的
边界。锁只包住**交付**这一段，不包住工具执行——锁在工具运行期间必须放开，否则并发等于
串行。

**⑤ 工具结果消息只有 `_emit_tool_result_message` 一个出口。**

并发任务只写 `outcomes[index]`，不发消息。全部收尾后由批次按源顺序逐条发。这条约束让
"消息顺序"成为结构性的保证，而不是"记得别在任务里发"。

**⑥ `None` 表示"不覆盖"，因此清空 `details` 无法表达（P-26）。**

Python 只有一个空值。要区分"没给"与"给了空"，得引入哨兵类型，而 `details` / `usage` /
`structured_content` 都没有"必须清空"的真实场景。`content` 是例外：空列表天然表示"清空"。

**⑦ 取消之后仍然给每个调用一条结果（P-25）。**

上游在取消时跳出批次循环，剩下的调用没有结果消息。下一回合的请求要求每个 `toolCall` 都
有对应结果，悬空调用会被 Provider 拒掉——而用户按 Ctrl+C 之后往往还想继续说话。所以
Python 侧让未开始的调用直接得到 `is_error=True` 的 `Operation aborted`，代价是取消时多
几条结果消息，UI 会显示"这批里有几个被取消"。

### 2.3 与 PLAN 草图的差异

| PLAN 草图 | 实现 | 原因 |
|---|---|---|
| `run_tool_call(toolCall, options: RunToolCallOptions)` | 9 个关键字参数（新增 `assistant_message` / `context` / 两个钩子） | `RunToolCallOptions` 的字段全是透传，多一个 dataclass 只是把调用点从"写参数"变成"写参数 + 包一层"。真正的读者是三个内部调用点，不是外部用户 |
| "执行阶段并发：用 `asyncio.gather` 或 `TaskGroup`" | `TaskGroup` | 见 §2.2-③ |
| "必要时加一个发送锁" | 一定加 | 见 §2.2-④：`await emit` 让出控制权是必然发生的，不是"可能" |
| "取消：已开始的收到取消；未开始的生成 aborted 结果" | 两个路径都保证"每个调用一条结果" | 串行路径也补上了，不只是并发路径 |

### 2.4 与 Pi 的行为差异

两条，已记入 [PARITY.md](../../PARITY.md)：

- **P-25**：取消时每个调用都有结果（上游会留下悬空调用）。
- **P-26**：`after_tool_call` 的 `None` 一律表示不覆盖，无法把 `details` 清成空。

同时删除了 S06 的临时差异 **P-22**（"固定顺序执行"）：默认值已与上游对齐为 `"parallel"`。

### 2.5 行数核算

| 文件 | 行数 | 构成 |
|---|---:|---|
| `braid_agent/loop.py` | 1064（+425 / -46） | 预检/执行/收尾三段 + 两条批次路径 + 早停判定 + 原有回合循环 |
| `braid_agent/types.py` | 449（+137 / -13） | 六个钩子类型 + 三个配置字段 + 事件注释 |
| `braid_agent/tools.py` | 143（+24 / -1） | 执行方式、`execution_mode`、`terminate` |
| `test_agent_loop_parallel.py` | 714 | 20 个用例 + 装配 |
| `test_agent_loop_parallel_live.py` | 357 | 2 个真实端点用例（3 次请求） |
| `examples/s07_parallel.py` | 375 | 并发 / 钩子 / 早停三段演示 |

生产代码新增 586 行、删除 60 行，其中注释与文档字符串占六成以上；真正的控制流约 160 行。
上游对应部分（`executeToolCalls*`、`prepareToolCall`、`finalizeExecutedToolCall`、类型定义）
约 450 行，差在 `declareToolChanges`、`prepareNextTurn` 与 typebox 的类型体操。

---

## 3. 提炼出的 Agent 知识

### 3.1 为什么预检必须串行，执行才能并发

预检的两件事都不适合并发：

- **它可能与人交互**。权限框、审批流、验证码，都是"一次一个问题"。两个框同时弹出，用户
  的回答就与调用错位了。
- **它的失败必须立刻决定"这条不执行"**。并发预检意味着"别的调用已经在跑了，这一条刚被
  发现参数不合法"——白跑，而且副作用已经发生。

执行阶段正相反：真实工具绝大多数时间在等 I/O（读文件、跑命令、请求接口），并发拿到的
是实打实的时间。这条分界线不是实现细节，而是"检查是批级的、副作用是单个的"这个事实的
直接结果。

### 3.2 两套顺序为什么不能合并

```mermaid
sequenceDiagram
    participant L as Agent Loop
    participant A as 工具 A（慢）
    participant B as 工具 B（快）
    participant M as 转录

    L->>A: tool_execution_start (call_1)
    L->>B: tool_execution_start (call_2)
    Note over L: 预检串行结束，执行并发开始
    B-->>L: tool_execution_end (call_2)
    A-->>L: tool_execution_end (call_1)
    Note over L: 结束事件按完成顺序
    L->>M: message_start/end：toolResult(call_1) = A 的结果
    L->>M: message_start/end：toolResult(call_2) = B 的结果
    Note over L: 消息按源顺序
```

两种"合并"都会坏：

- **全按完成顺序**：转录里 `toolResult(call_2)` 排在 `toolResult(call_1)` 前面，而助手消息
  里先写的是 `call_1`。OpenAI 兼容端点要求 `tool` 消息与 `tool_calls` 顺序一致，轻则模型
  对不上号，重则 400。事件是给 UI 的，消息是给模型的，两者的消费者不同。
- **全按源顺序**：`tool_execution_end(call_1)` 要等最慢的那个跑完才发，UI 在整个批次期间
  都显示"两个都在跑"。并发换来的实时性就丢了。

### 3.3 `terminate` 的正确粒度是"批"，不是"次"

单个工具说"我做完了"时，Harness 无法知道同批其他工具的结果是否还需要模型看一眼。所以
早停的判断放在批级，条件是"全部为真"。

这也解释了为什么 `terminate` 是 `AgentToolResult` 的字段而不是返回值：它是**结果的一部分**，
要能穿过 `after_tool_call`（钩子可以否决早停），也要能与"被拦截的结果"一起参与判定
（`test_mixed_immediate_and_executed_results_can_terminate_the_batch`）。

### 3.4 钩子的两条边界

| | `before_tool_call` | `after_tool_call` |
|---|---|---|
| 能改变什么 | 做不做（`block`） | 结果长什么样（字段级替换） |
| 不能改变什么 | 参数（已校验，改它要重校验） | 工具已经产生的副作用 |
| 抛异常的后果 | 调用不成立，产出错误结果 | 整条结果换成错误，不保留半覆盖字段 |
| 拿到什么 | 原始调用块 + 已校验参数 + 上下文 | 上述全部 + 执行结果 + 当前错误标记 |

`before` 不提供"改参数"的能力是刻意的：改完必须重新校验，而重新校验又可能失败，于是钩子
自己变成了第二个校验层。真需要改参数，写进 `prepare_arguments`——它的位置在校验之前。

### 3.5 `asyncio` 并发的三个坑

1. **`gather(return_exceptions=True)` 吞掉取消**。`CancelledError` 是 `BaseException`，
   `return_exceptions=True` 会把它当"返回值"收进列表，调用方拿到的是一批"成功 + 一个取消
   异常对象"。用 `TaskGroup`，让取消保持取消。
2. **`await` 会让出控制权，事件会交错**。同一批任务里两个 `await emit(...)` 可能同时在
   订阅者里执行。要么加锁，要么保证订阅者自身可重入——前者简单得多。
3. **闭包捕获循环变量**。上游用 `toolCall` 的 `const` 绑定避开这个问题；Python 里用
   `group.create_task(run(index, prepared))` 显式传参。若写成 `lambda: run(prepared)` 再在
   循环里复用 `prepared`，所有任务会跑最后一个调用。

### 3.6 90 秒面试表述

> 问题：一批工具调用要并发，Harness 需要维持哪些不变量？
>
> 约束：权限检查可能与人交互；工具结果必须按调用顺序进入转录；UI 要尽快知道"哪条跑完了"；
> 用户随时可能取消；单个工具可能想提前结束整个任务。
>
> 方案：把批次拆成"预检 → 执行 → 收尾 → 落消息"四段。预检串行，因为它可能弹权限框且
> 失败就不该执行；执行并发，因为工具多数时间在等 I/O。`tool_execution_end` 在各自的任务
> 里发，按完成顺序；工具结果消息等全部收尾后按源顺序发，因为转录是下一回合的请求内容。
> 取消时给每个未开始的调用补一条 `Operation aborted`，不留悬空调用。早停要求整批结果都
> 为真，否则模型会看不到同批的其他结果。
>
> 代价：三个顺序必须分别维护，实现比串行复杂一倍；取消时多几条结果消息。换来的是批内
> 延迟接近最慢的那个工具，而转录仍然可重放、可恢复。

---

## 4. 如何验证

### 4.1 命令与真实输出

```bash
$ uv run pytest packages/braid-agent/tests/test_agent_loop_parallel.py -q
....................                                                     [100%]
20 passed in 0.39s
```

离线演示（三段：并发、钩子、早停）：

```bash
$ uv run python examples/s07_parallel.py
======================================================================
1. 三个工具并发：结束事件按完成顺序，结果消息按源顺序
======================================================================
[agent_start]
[turn_start]
[message_start] user 消息
[message_end]   user
[message_start] assistant 消息
[message_end]   assistant
[tool_start]    slow {"path": "a.txt"}
[tool_start]    fast {"path": "b.txt"}
[tool_start]    medium {"path": "c.txt"}
[tool_end]      fast ok 10ms -> '快的读完了 b.txt'
[tool_end]      medium ok 41ms -> '中等的读完了 c.txt'
[tool_end]      slow ok 91ms -> '慢的读完了 a.txt'
[message_start] toolResult 消息
[message_end]   toolResult
[message_start] toolResult 消息
[message_end]   toolResult
[message_start] toolResult 消息
[message_end]   toolResult
[turn_end]
[turn_start]
[message_start] assistant 消息
  三个文件都看过了。
[message_end]   assistant
[turn_end]
[agent_end]

start 顺序（预检串行）：['slow', 'fast', 'medium']
end   顺序（执行并发）：['fast', 'medium', 'slow']
结果  顺序（按源顺序）：['slow', 'fast', 'medium']
```

第二段（钩子）：第一条被 `before_tool_call` 拦下（`error 未执行`），第二条被执行并经
`after_tool_call` 追加一行文本。第三段（早停）：两个工具都返回 `terminate=True`，
`回合数：1（正常要 2 个：工具回合 + 回答回合）`。

真实端点（DeepSeek `deepseek-chat`，`max_tokens=256`，共 3 次请求）：

```bash
$ uv run --env-file .env pytest packages/braid-agent/tests/test_agent_loop_parallel_live.py -m network -q -s

[live] events=62 overlap=[True, True] prompt_tokens=362+473 (cache_read 0+256) output=67+18 answer='北京现在 21°C，上海也是 21°C，两地气温相同。'
.
[live] events=25 turns=1 prompt_tokens=316 output=39 result='报告已提交'
.
2 passed in 2.33s
```

第一段证明三件事：模型在一轮里真的发出了两个 `tool_calls`；两个 `execute` 的时间区间
重叠（`overlap=[True, True]`，串行会让第一个等不到第二个而超时）；两条结果按源顺序回到
服务端且被接受（否则第二回合会 400）。第二段证明 `terminate` 在真实流上生效：只有一次
请求、一个回合。

`make verify`：

```bash
$ make verify
uv run ruff check .            All checks passed!
uv run ruff format --check .   48 files already formatted
uv run pyright                 0 errors, 0 warnings, 0 informations
uv run pytest -q               315 passed, 5 deselected in 3.16s
```

### 4.2 覆盖了什么

| 契约 | 证据 |
|---|---|
| 两个 `tool_execution_start` 都在任何 `end` 之前 | `test_preflight_is_serial_and_execution_is_concurrent` |
| 结束事件按完成顺序、结果消息按源顺序、`turn_end.tool_results` 也按源顺序 | `test_end_events_follow_completion_order_while_messages_follow_source_order` |
| 单工具 `execution_mode="sequential"` 让整批串行 | `test_tool_declared_sequential_makes_the_whole_batch_sequential` |
| 配置 `tool_execution="sequential"` 让整批串行 | `test_config_sequential_runs_the_batch_one_at_a_time` |
| `before` 拦截：不执行、内容用 `reason`、循环继续 | `test_before_hook_blocks_execution_and_reports_the_reason` |
| `before` 默认原因 `Tool execution was blocked`、无耗时 | `test_before_hook_default_reason` |
| `before` 拿到已修补、已校验的参数，原始调用块保持原文 | `test_before_hook_sees_patched_and_validated_arguments` |
| `before` 的 `terminate` 参与早停 | `test_before_hook_can_terminate_the_batch` |
| `after` 覆盖 `content` / `details` / `is_error` / `usage` / `terminate` | `test_after_hook_overrides_fields` |
| `after` 未提供的字段保持原值 | `test_after_hook_keeps_omitted_fields` |
| `after` 只给 `content` 时丢弃 `structured_content` | `test_after_hook_drops_structured_content_when_content_changes` |
| 同时给 `content` 与 `structured_content` 时保留新的 | `test_after_hook_keeps_structured_content_when_both_are_given` |
| `after` 抛异常 → 整条结果换成错误，不留半覆盖字段 | `test_after_hook_exception_replaces_the_whole_result` |
| 混合 terminate（一真一假）→ 继续下一回合 | `test_terminate_requires_every_result_in_the_batch` |
| 全部 terminate → 不再请求模型 | `test_all_results_terminate_stops_before_the_next_request` |
| 被拦截的结果与执行结果一起参与早停判定 | `test_mixed_immediate_and_executed_results_can_terminate_the_batch` |
| 取消后每个调用仍有一条结果（P-25） | `test_cancelled_batch_still_produces_a_result_for_every_call` |
| 预检通过、执行前被取消 → 不启动副作用 | `test_cancellation_between_preflight_and_execution_aborts_the_batch` |
| 钩子取消 → 后续调用连钩子都不跑，仍各得结果 | `test_cancel_from_the_first_hook_aborts_the_remaining_calls` |
| `run_tool_call` 单独用时同样走钩子 | `test_run_tool_call_applies_hooks_without_emitting_events` |
| 默认并发（S06 的串行断言改为证伪） | `test_agent_loop_tools.py::test_multiple_tool_calls_run_concurrently` |
| 真实端点：一轮两个调用、执行重叠、结果按序回传 | `test_live_parallel_tool_calls_share_one_batch` |
| 真实端点：`terminate` 只花一次请求 | `test_live_terminate_stops_after_the_tool_batch` |

### 4.3 反向验证

四个"删掉一段逻辑，看哪个测试变红"的实验，都是真实跑过的：

1. **把 `_run_loop` 的 `if not tool_calls or terminate:` 改回 `if not tool_calls:`**（等于删掉
   早停）。三个 terminate 用例同时失败，报错是 `assert 2 == 1`——`call_count` 多了一次，
   模型被多请求了一轮。
2. **把并发路径的 `for outcome in finalized:` 改成 `reversed(finalized)`**。
   `test_end_events_follow_completion_order_while_messages_follow_source_order` 失败，报错是
   `['call_2', 'call_1'] == ['call_1', 'call_2']`：结果消息跟着完成顺序走了，正是这条契约
   要防的事。
3. **删掉并发任务开头的 `_cancelled(signal)` 检查**。
   `test_cancellation_between_preflight_and_execution_aborts_the_batch` 失败，报错是
   `['call_1'] == []`：取消之后仍然启动了副作用。
4. **把 `structured_content` 的连带规则改成"没给就保留旧的"**。
   `test_after_hook_drops_structured_content_when_content_changes` 失败，报错显示
   `structured_content={'kept': True}` 与新的 `content` 并存——两份互相矛盾的数据。

### 4.4 尚未覆盖 / 已知限制

- **并发上限是无限的**。一批 50 个调用会真的开 50 个任务。上游同样没有上限；真实工具
  （尤其子进程）需要上限时，属于 S10 `bash` 的职责，不是内核的。
- **取消只到协作层**。`CancelToken` 传给工具，是否响应由工具自己决定；Harness 不会
  `task.cancel()` 已开始的执行（那会在任意 `await` 上撕开工具，可能留下半个文件）。
- **`terminate` 不影响已产生的消息**。它只决定"要不要再来一回合"，不删除本批结果。
- **`after_tool_call` 看不到"执行了多久"**。上游也没给，`duration_ms` 只出现在
  `tool_execution_end` 与结果消息上。需要计费的钩子只能自己计时。
- **没有批次级超时**。一个永远不会返回的工具会拖住整批（`TaskGroup` 会一直等）。超时
  属于 S10 的工具实现或 S14 的恢复策略。
- **真实端点只测了一家**。DeepSeek 支持 OpenAI 风格的并行 `tool_calls`；Anthropic 的
  `tool_use` 块、某些只支持单调用的端点还没走过。
- **事件发送锁的测试已在 S08 补上**：`Agent` 的订阅者可以 `await`，锁的效果第一次变得
  可观察，见 `test_agent_state.py::test_async_listener_delivery_is_atomic_during_parallel_tools`。
  移除锁后 enter/exit 交错、测试变红，实验记录在 010 §4.2。

---

## 5. 下一步

S08 已在同一处结构上长出"有状态 Agent"，见 `010-stateful-agent-queues.md`：

- `Agent` 包装 `agent_loop`，维护转录、订阅者、`is_streaming`；
- steering / follow-up 队列接到 `getSteeringMessages` / `getFollowUpMessages` 两个钩子；
- `abort` 从"传一个 `CancelToken`"变成"取消当前 run 并写出 aborted 消息"；
- 本文档 §4.4 的两条限制在那里被碰到：订阅者变成可 `await` 的之后，事件发送锁有了
  可观察的效果与测试；`wait_for_idle` 等 `agent_end` 的监听器全部完成。
