# 008 — 工具调用闭环（S06）：让模型的一次调用变成一条可重放的消息

> 对应 PLAN.md：**S06 工具调用闭环**
> 上游基线：Pi 1.4.0（见 [source-baseline.md](./source-baseline.md)）
> 本次范围：`braid_ai/validation.py`、`braid_agent/tools.py`、`braid_agent/types.py` 的工具事件、
> `braid_agent/loop.py` 的工具批次、`fixtures/traces/s06_tool_loop/`、`examples/s06_tool_loop.py`、
> 三份测试文件、PARITY P-23 / P-24
>
> 后续：S07 在本切片批次结构上加入并发执行、`before`/`after` 钩子与 `terminate`
> （见 [009](./009-parallel-tools-hooks.md)）；本切片当时的临时差异 P-22「固定顺序执行」
> 已随 S07 删除，默认值改为与上游一致的 `"parallel"`。

---

## 0. 这次改动换来了什么

S05 的循环只会"问一次、写一条助手消息"。S06 之后，模型可以要求做事：它发一个 `toolCall`，
循环校验参数、执行工具、把结果作为一条独立消息塞回转录，然后再请求一次模型。

真正需要判断的地方有三处，代码量都很小：

- **工具结果是消息**。事件只是通知，转录才是下一回合的输入。只发 `tool_execution_end`
  而忘了造 `toolResult` 消息，模型会看到自己"调用了工具但没拿到结果"，然后重复调用。
- **失败要变成结果**。未知工具、参数非法、工具抛异常、输出被截断，四种失败在事件层面
  各不相同，在转录里长得一模一样：一条 `is_error=True` 的 `toolResult`。
- **停在哪儿**。工具批次跑完不是结束，要看这一回合有没有工具调用、助手消息的终态是什么。

一次带工具调用的 run 走下面这条路径。

```mermaid
flowchart TD
    A["agent_loop(prompts, context, config)"] --> B["agent_start → turn_start → prompt 消息"]
    B --> C["流式请求模型"]
    C --> D{"终态"}
    D -- error / aborted --> E["turn_end → agent_end<br/>不执行工具、不再请求"]
    D -- stop / toolUse --> F{"消息里有 toolCall？"}
    F -- 没有 --> G["turn_end → agent_end"]
    F -- 有 --> H{"stop_reason"}
    H -- length --> I["整批判失败<br/>每个调用一条错误结果"]
    H -- 其他 --> J["逐个调用：<br/>tool_execution_start → 校验 → 执行 → tool_execution_end<br/>→ toolResult 消息"]
    I --> K["turn_end"]
    J --> K
    K --> L["turn_start"]
    L --> C
```

---

## 1. 原项目如何实现

### 1.1 工具批次挂在回合循环的内层

上游 `runLoop`（`agent-loop.ts:191-343`）是双层循环。外层处理 follow-up，内层处理工具调用与
steering。与工具相关的部分在内层的一个回合里，顺序固定：

```text
emit turn_start（只在本回合不是第一个时）
→ 注入 prepared / pending 消息 → prepareRequest
→ streamAssistantResponse
→ stopReason 是 error / aborted：finishTurn → turn_end → agent_end，return
→ toolCalls = message.content.filter(c => c.type === "toolCall")
→ stopReason 是 length ? failToolCallsFromTruncatedMessage : executeToolCalls
→ 把工具结果消息追加进 context 与 newMessages
→ finishTurn → turn_end
→ hasMoreToolCalls 或 pendingMessages 非空 → 下一圈
```

两个容易忽略的细节：

- **工具结果消息在 `turn_end` 之前追加**。`turn_end.toolResults` 与转录里的消息是同一批，
  订阅者拿到 `turn_end` 时，这一回合的全部消息都已经在上下文里。
- **判断"有没有工具调用"只看消息内容，不看 `stop_reason`**。有的 Provider 在有工具调用时
  仍然报 `finish_reason: "stop"`，按 `stop_reason === "toolUse"` 判断会漏掉整批调用。

### 1.2 `prepareToolCall`：一条调用有三种命运

`prepareToolCall`（`agent-loop.ts:700-775`）返回 `PreparedToolCall | ImmediateToolCallOutcome`，
它是一次调用的"预检"，把四件事收在一个 `try` 里：

| 情况 | 结果 |
|---|---|
| 工具名找不到 | `immediate` + `Tool <name> not found` |
| `prepareArguments` 抛错 | `immediate` + 异常文本 |
| schema 校验失败 | `immediate` + 校验错误（含字段路径与收到的原文） |
| `beforeToolCall` 返回 `block` | `immediate` + `reason`（默认 `Tool execution was blocked`） |
| 都通过 | `prepared`：工具对象 + 已校验参数 |

`immediate` 的意思很明确：**不执行，但仍然是一条工具结果**。预检失败不抛异常，循环不会因此
中断，模型还能看到"你这次调用错在哪"。

`prepareArguments` 在校验之前跑，用来把旧格式参数修成当前 schema。它的存在理由是版本兼容：
模型见过旧版工具声明时，仍可能按旧字段名调用。

### 1.3 `executePreparedToolCall`：计时、进度、异常

`agent-loop.ts:849-887`：

```text
startedAt = performance.now()
result = await tool.execute(id, args, signal, onUpdate 包一层)
durationMs = round(performance.now() - startedAt)
catch error → { result: createErrorToolResult(error.message), isError: true, durationMs }
finally → acceptingUpdates = false
```

三点值得记：

- 耗时用**单调时钟**，且覆盖 `catch` 分支，工具执行到一半崩溃也耗了时间。
- `onUpdate` 在 `execute` 返回之后立刻失效（`acceptingUpdates = false`），避免"工具已经结束
  但异步回调还在往里推进度"。
- 异常只影响这一条调用。`createErrorToolResult` 给出一段文本 + `details: {}`，循环继续。

### 1.4 `createToolResultMessage`：结果消息的字段

`agent-loop.ts:930-945`：

```text
role: "toolResult"
toolCallId: finalized.toolCall.id
toolName: finalized.toolCall.name
content: finalized.result.content ?? []     // 无内容规范化成空数组
details: finalized.result.details
usage: finalized.result.usage
isError: finalized.isError
durationMs（有才写）
timestamp: Date.now()
```

`content ?? []` 这一句是为 JS 扩展工具准备的：它们可以返回没有 `content` 的结果。写进会话历史
和 Provider 请求之前必须收敛成数组，否则 `content: null` 会一路传到服务端。

`structuredContent` 不进消息。它是给程序化调用方与 `afterToolCall` 用的，模型只看 `content`。

### 1.5 截断的批次：一个都不执行

`failToolCallsFromTruncatedMessage`（`agent-loop.ts:487-523`）在 `stop_reason === "length"` 时
接管整个批次：不预检、不执行，为每个调用生成一条错误结果，内容是"输出撞到了 token 上限，
参数可能被截断，请重新发起"。

理由写在代码注释里：流式工具参数用"尽力修复"的解析器收尾（`json-parse.ts`），截断后的文本
可能恰好是合法 JSON，也恰好能过 schema 校验，但字段值缺一半。判断"这批参数是否完整"并不比
判断"输出是否被截断"更可靠，于是整批拒绝。

### 1.6 `validateToolArguments`：校验之前先转换

`packages/ai/src/utils/validation.ts:317-350`：

```text
argumentsError 存在 → 直接抛（"Invalid arguments for tool X: <原文>"）
args = structuredClone(toolCall.arguments)
normalizeOptionalNulls(args, schema)      // 可选字段的 null 删掉
Value.Convert(schema, args)                // typebox 类型转换
validator.Check(args) → 通过则返回 args
否则拼装 "Validation failed for tool X:\n  - <path>: <message>\n\nReceived arguments:\n<json>"
```

`Value.Convert` 与 `coerceWithJsonSchema` 一起做工：`"5"` 变成 `5`、`"true"` 变成 `true`、
`null` 按目标类型变成 `0`/`""`/`false`。这是为 40 多家 Provider 的参数口味准备的兼容层。

错误文本的形状是刻意的：首行说哪个工具，中间逐行给"字段路径 + 原因"，最后附上收到的原文。
`required` 的错误会把父路径与缺失字段拼起来（`formatValidationPath`），否则读者只看到
"缺少某个属性"，还得自己猜缺哪个。这段文本会进工具结果，模型是它的读者。

---

## 2. 本次做了什么

### 2.1 文件映射

| 上游 | Python | 说明 |
|---|---|---|
| `agent/src/types.ts` 的 `AgentTool` / `AgentToolResult` / `AgentToolCallOutcome` | `braid_agent/tools.py`（120 行） | 只有数据与回调类型，没有控制流 |
| `agent/src/types.ts` 的 `tool_execution_*` 事件 | `braid_agent/types.py`（+70 行） | 三类事件进 `AgentEvent` 联合 |
| `agent-loop.ts` 的 `executeToolCallsSequential` | `loop.py` 的 `_execute_tool_calls` | 顺序版本 |
| `agent-loop.ts` 的 `prepareToolCall` + `executePreparedToolCall` + `finalizeExecutedToolCall` | `loop.py` 的 `run_tool_call` | 合成一个函数：S06 没有钩子，收尾无事可做 |
| `agent-loop.ts` 的 `failToolCallsFromTruncatedMessage` | `loop.py` 的 `_fail_truncated_tool_calls` | 错误文本照抄 |
| `agent-loop.ts` 的 `createToolResultMessage` / `emitToolResultMessage` | `loop.py` 的 `_tool_result_message` / `_finish_tool_call` | 消息字段一一对应 |
| `ai/src/utils/validation.ts` 的 `validateToolArguments` | `braid_ai/validation.py`（140 行） | 用 `jsonschema`，去掉类型转换 |
| `agent-loop.ts` 的 `declareToolChanges` | 无 | S11 |

### 2.2 七个关键决策

**① 参数校验放在 `braid-ai`，不放在 `braid-agent`。**

工具的 schema 是模型边界协议的一部分（它和工具声明一起发给 Provider），上游同样把它放在
`@earendil-works/braid-ai`。放到 `braid-agent` 会让"工具声明"与"工具校验"分居两层，S19 接入 MCP
工具时两边都要改。`braid-ai` 的 `pyproject.toml` 在 S03 就已经声明了 `jsonschema`，这次才用上。

**② `run_tool_call` 是一个公开函数，尽管现在只有一个调用点。**

`prepare → execute → 计时` 这段逻辑在 S07 会被顺序与并发两条路径各调用一次，S19 的 codemode
工具还会用它来"在工具内部调用别的工具"（那时 `beforeToolCall` 的权限检查也要生效）。把它拆出来
之后，这些路径共用同一份实现，钩子不会漏掉某一条。

**③ 顺序执行用 `for` 循环，不做"先预检全部、再逐个执行"的两段式。**

两段式是为并发准备的：预检必须串行（它可能弹权限框），执行才能并发。S06 没有并发，两段式
只会多一个中间列表。代价当时记进了 PARITY P-22（同一批里的独立工具只能排队），S07 改成
默认并发时删除了该行。

**④ 后续回合的 `turn_start` 由 `_run_loop` 补发，第一个由 `run_agent_loop` 发。**

与上游同构（`runLoop` 只在 `lastCompletedTurn` 存在时发 `turn_start`）。合并成一个入口会导致
第一个回合发两次，或者在 `agent_loop_continue` 路径上漏发。

**⑤ 事件里的工具结果深拷贝，进消息时内容列表再复制一次。**

与 P-20 同一条规则延伸到工具事件。第二个复制是为了防"工具自己留着结果对象"：真实场景是
工具把结果交给一个后台汇报者，汇报者在 run 结束后往里追加了一行日志。没有这次复制，转录里
那条 `toolResult` 会莫名其妙多出一行（P-24，`test_tool_result_is_copied_into_the_transcript`）。

**⑥ 耗时用注入的单调时钟，未执行时是 `None`。**

`AgentLoopConfig.clock.monotonic_ms()`。未知工具、参数非法这两种情况根本没执行，`duration_ms`
保持 `None`：`0` 会被读成"跑了不到一毫秒"，而实际情况是"没跑"。测试用 `FakeClock` 推进
单调时间，断言精确到毫秒。

**⑦ 错误结果的 `details` 是空对象 `{}`。**

与上游的 `createErrorToolResult` 一致。这样错误结果与成功结果在 wire 上的字段集合相同，
UI 不需要区分两种空值形态。

### 2.3 与 PLAN 草图的差异

| PLAN 草图 | 实现 | 原因 |
|---|---|---|
| `AgentTool` 有 `output_schema` / `execution_mode` | 都没有 | `output_schema` 没有调用方（没有代码校验 `structured_content`）；`execution_mode` 属于 S07，S06 固定串行，字段存在但被忽略比不存在更误导 |
| `AgentToolResult` 有 `terminate` | 没有 | 早停的语义是"整批所有结果都为 true 才生效"，属于 S07；S06 缺了这半条规则会让调用方以为设置它就有效 |
| `run_tool_call(toolCall, options: RunToolCallOptions)` | `run_tool_call(tool_call, *, tools, clock, signal, on_update)` | `RunToolCallOptions` 里的 `assistantMessage` 与 `context` 只给钩子用，S06 没有钩子。多一个 dataclass 会把未使用的字段固化进公开 API |
| `braid_agent/tools.py` 同时放类型与执行 | 只放类型，执行在 `loop.py` | 上游把 `runToolCall` 放在 `agent-loop.ts`；执行要读配置（时钟、signal、事件接收器），放进类型模块会形成反向依赖 |
| 工具声明（`tools_added`）由循环维护 | 由调用方写进系统消息 | `declareToolChanges` 的差异计算属于 S11。S06 的 `AgentContext.tools` 只表示"能执行什么"，"声明了什么"由转录决定 |

### 2.4 与 Pi 的行为差异

两条，已记入 [PARITY.md](../../PARITY.md)（S06 当时还有第三条 P-22「固定顺序执行」，
S07 改为默认并发时删除）：

- **P-23**：参数不做类型强制转换，也不删可选字段的显式 `null`。类型不符按校验失败处理。
- **P-24**：`tool_execution_end.result` 与工具结果消息的内容都是副本。上游共享同一个数组。

### 2.5 行数核算

| 文件 | 行数 | 构成 |
|---|---:|---|
| `braid_agent/tools.py` | 120 | 模块文档 40 + 三个类型 + 五个类型别名 |
| `braid_agent/loop.py` | 685（+285 / -27） | 工具批次 210 + 回合循环改写 60 + 原有部分 |
| `braid_agent/types.py` | 325（+70 / -2） | 三类工具事件 + `AgentContext.tools` |
| `braid_ai/validation.py` | 140 | 模块文档 35 + 校验 40 + 错误格式化 40 |
| `test_agent_loop_tools.py` | 747 | 25 个用例 + 装配 |
| `test_agent_loop_tools_live.py` | 265 | 1 个真实端点用例（2 次请求） |
| `test_agent_loop_trace.py` | 360 | 两个场景的同一个回放器 |
| `test_validation.py` | 132 | 11 个用例 |
| `examples/s06_tool_loop.py` | 452 | 回放 + 失败演示 + 截断演示 |
| `fixtures/traces/s06_tool_loop/` | 184 | input / events / final / meta |

生产代码约 600 行，其中注释与文档字符串占一半以上；真正的控制流大约 180 行。上游对应部分
（`executeToolCalls*`、`prepareToolCall`、`executePreparedToolCall`、`finalizeExecutedToolCall`、
`createToolResultMessage`、`validateToolArguments`）约 400 行，差在并发、钩子、类型转换。

---

## 3. 提炼出的 Agent 知识

### 3.1 工具结果必须是消息

事件是给外部看的通知，消息是给模型看的输入。两者混在一起，会出现三种典型故障：

```mermaid
flowchart LR
    A["tool_execution_end 事件"] --> B["UI 显示结果"]
    A -. "只发事件" .-> C["转录里没有 toolResult"]
    C --> D["下一回合请求缺一段"]
    D --> E["模型重复调用同一工具"]
```

反过来也不行：只写消息不发事件，UI 会停在"执行中"，用户不知道工具跑完了没有。同一次调用
要同时产出两样东西，且顺序固定（事件先，消息后）。

`ToolResultMessage` 的 `tool_call_id` 是唯一关联依据。它错一个字，Provider 会拒掉整个请求；
它缺了，模型无法把结果对应到自己发起的调用。因此 `tool_call_id` 与 `tool_name` 直接从
`ToolCall` 抄，不做任何生成。

### 3.2 失败的种类不同，形状相同

| 失败来源 | 谁发现的 | 结果内容 | 执行过吗 |
|---|---|---|---|
| 工具名不存在 | 循环查表 | `Tool <name> not found` | 否 |
| 参数解析失败 | Provider（`arguments_error`） | `Invalid arguments for tool ...` | 否 |
| 参数校验失败 | `validate_tool_arguments` | 字段路径 + 原因 + 收到的原文 | 否 |
| 工具抛异常 | `except` 包住 `execute` | 异常文本 | 是（有耗时） |
| 输出被截断 | 循环看 `stop_reason` | "命中 token 上限，请重新发起" | 否 |

这些情况在转录里都是 `ToolResultMessage(is_error=True)`。这个统一是刻意的：模型不需要知道
"是我们没找到工具"还是"你参数写错了"，它只需要知道这次调用没有产出结果、原因是什么。

如果把它们区分成"错误事件 + 不写消息"，模型会看到一个悬空的调用；如果写成普通文本而
`is_error=False`，模型会以为工具成功了，接着基于不存在的文件继续推理。这两种都会让 agent
在错误的前提上越走越远。

### 3.3 截断为什么整批拒绝

流式工具参数的解析是"尽力修复"的：`{"path": "src/ma` 这种半截文本，修复器可能吐出
`{"path": "src/ma"}`。它是合法 JSON，能过 schema，读的是一个不存在的文件。危险之处在于**失败
是静默的**：工具会正常返回"文件不存在"，模型以为是文件问题，换个路径再试。

`stop_reason === "length"` 是唯一可靠的"这批参数可能不完整"的信号。它来自 Provider 的
`finish_reason`，与参数内容无关。所以判断依据放在这里，一个都不执行。

### 3.4 顺序执行留下了哪些改造点

S07 要在不改变事件契约的前提下引入并发。S06 的结构为它留了三个缺口：

- `run_tool_call` 不碰事件、不碰转录，可以在协程里跑任意多份；
- `_finish_tool_call` 把"发结束事件 + 造消息"收在一处，并发时只要保证"结束事件按完成顺序、
  消息按源顺序"，改动集中在这一个函数与其调用点；
- `_execute_tool_calls` 的返回值是"与调用顺序一致的消息列表"，并发版本可以返回同一个形状，
  上层 `_run_loop` 不需要改。

### 3.5 90 秒面试表述

> 问题：模型要求调用工具之后，Harness 要保证什么？
>
> 约束：工具会失败，参数会不合法，模型会调用不存在的工具，输出会被 token 上限截断；下一回合
> 的请求只能看转录。
>
> 方案：把一次调用拆成"预检 → 执行 → 收尾 → 落消息"。预检包含查表、参数修补、schema 校验，
> 任何一步失败都直接产出错误结果，不进入执行。执行阶段用单调时钟计时、用一个进度回调把中间
> 状态推给 UI，异常一律翻译成错误结果。收尾阶段发 `tool_execution_end`，再造 `toolResult`
> 消息追加进转录，然后用"有没有工具调用"决定是否再来一回合。截断的批次整批拒绝。
>
> 代价：多了一层消息类型（每个工具结果都是一条消息，会话文件会变大）；参数校验比"直接信任
> 模型"多一次失败往返。换来的是：失败可重放（恢复之后模型知道上次为什么失败）、工具副作用
> 有据可查、UI 与转录不会各说一套。

---

## 4. 如何验证

### 4.1 命令与真实输出

```bash
$ uv run pytest packages/braid-ai/tests/test_validation.py -q
...........                                                              [100%]
11 passed in 0.30s

$ uv run pytest packages/braid-agent/tests/test_agent_loop_tools.py -q
.........................                                                [100%]
25 passed in 0.42s

$ uv run pytest packages/braid-agent/tests/test_agent_loop_trace.py -q
..                                                                       [100%]
2 passed in 0.40s
```

离线演示会把事件序列与 golden 对拍。

```bash
$ uv run python examples/s06_tool_loop.py
==================================================================
1. 一次工具调用闭环（FakeClock + 固定分块 + 固定耗时）
==================================================================
[agent_start]
[turn_start]
[message_start] user 消息
[message_end]   user
[message_start] assistant 消息
[message_end]   assistant
[tool_start]    read {"path": "README.md"}
[tool_end]      read ok 7ms -> '# ppi\n\nPi Agent Harness 的 Python 重构。'
[message_start] toolResult 消息
[message_end]   toolResult
[turn_end]
[turn_start]
[message_start] assistant 消息
  README 说明这个仓库在做 Pi Agent Harness 的 Python 重构。
[message_end]   assistant
[turn_end]
[agent_end]

转录：
  0. user      '读一下 README.md，用一句话说明它讲什么。'
  1. assistant toolUse  read({"path": "README.md"})
  2. toolResult read ok '# ppi\n\nPi Agent Harness 的 Python 重构。'
  3. assistant stop     README 说明这个仓库在做 Pi Agent Harness 的 Python 重构。

golden 对拍：25 个事件，类型序列一致
```

第 2 段演示三种失败，第 3 段演示截断：

```text
[tool_start]    nope {}
[tool_end]      nope error 未执行 -> 'Tool nope not found'
[tool_start]    read {"nope": "x"}
[tool_end]      read error 未执行 -> 'Validation failed for tool "read":
  - path: 'path' is a required property
  - root: Additional properties are not allowed ('nope' was unexpected)

Received arguments:
{
  "nope": "x"
}'
[tool_start]    read {"path": "boom.txt"}
[tool_end]      read error 0ms -> 'Permission denied: boom.txt'
```

```text
3. 输出被截断：整批不执行，每个调用得到一条“重新发起”的错误结果
[tool_end]      read error 未执行 -> 'Tool call "read" was not executed: ...'
工具实际被调用次数：0
```

真实端点（DeepSeek `deepseek-chat`，`max_tokens=256`）。实测分两轮，每轮 2 次请求：

```bash
$ uv run --env-file .env pytest packages/braid-agent/tests/test_agent_loop_tools_live.py -m network -q -s

[live] events=37 updates=21 tool_calls=1 city='北京' duration_ms=0 prompt_tokens=330+399 (cache_read 128+256) output=38+8 answer='北京现在晴，气温21℃。'
.
1 passed in 2.09s
```

第一轮失败在最后一条断言上：我写了 `answer.usage.input > plan.usage.input`，实际是
`143 > 330` 不成立。原因是 DeepSeek 自动做前缀缓存，第二回合 399 个 prompt token 里有 256 个
记在 `cache_read`，而 `_parse_usage` 把 `prompt_tokens` 减掉缓存部分才是 `input`。断言改成比
`input + cache_read`，同时把这条差异写进测试注释：用量字段的口径不看清，成本统计就会错。

`make verify`：

```bash
$ make verify
uv run ruff check .            All checks passed!
uv run ruff format --check .   45 files already formatted
uv run pyright                 0 errors, 0 warnings, 0 informations
uv run pytest -q               295 passed, 3 deselected in 3.10s
```

### 4.2 覆盖了什么

| 契约 | 证据 |
|---|---|
| 消息序列 `user → assistant(toolCall) → toolResult → assistant(text)` | `test_tool_round_trip_message_sequence` |
| 事件顺序（工具三段事件在结果消息之前，`turn_end` 后补 `turn_start`） | `test_tool_round_trip_event_order`、`test_tool_message_events_are_preceded_by_execution_end` |
| 第二回合的请求带着工具结果 | `test_second_request_carries_the_tool_result` |
| 工具调用块的流式事件不被吞掉 | `test_message_update_events_still_cover_the_tool_call_block` |
| 未知工具 → 错误结果，循环继续 | `test_unknown_tool_is_an_error_result_and_the_loop_continues` |
| 参数非法 → 不执行，错误结果里有字段路径 | `test_invalid_arguments_fail_before_execution` |
| Provider 参数解析失败 → 照抄原因 | `test_argument_parse_error_from_provider_is_reported` |
| `prepare_arguments` 在校验之前修补参数 | `test_prepare_arguments_fixes_legacy_field_names` |
| 工具抛异常 → 错误结果，有耗时 | `test_tool_exception_is_an_error_result` |
| 工具自报 `is_error` 时保留 `details` / `structured_content` | `test_tool_reported_error_keeps_details_and_structured_content` |
| `length` 截断 → 整批失败、一个都不执行 | `test_truncated_tool_calls_are_all_failed` |
| `error` 终态 → 不执行工具、不再请求 | `test_error_turn_does_not_execute_tool_calls` |
| 空内容规范化成 `[]` | `test_empty_tool_content_becomes_an_empty_list` |
| 耗时来自单调时钟、未执行时为 `None` | `test_duration_is_measured_with_the_monotonic_clock`、`test_invalid_arguments_fail_before_execution` |
| 进度事件被转发，且不进转录 | `test_tool_progress_updates_are_forwarded` |
| 批内执行（S06 固定串行；S07 起默认并发，该用例改为断言并发） | `test_multiple_tool_calls_run_concurrently` |
| 事件与转录隔离 | `test_tool_events_are_snapshots`、`test_tool_result_is_copied_into_the_transcript`、`test_async_event_sink_cannot_corrupt_the_tool_result` |
| 无论 `stop` 还是 `toolUse`，有工具调用就执行 | `test_tool_calls_are_honored_regardless_of_stop_reason` |
| 参数校验的路径格式、`root` 标签、排序、类型严格 | `packages/braid-ai/tests/test_validation.py` 全部 11 个用例 |
| 两个场景的事件流逐字段一致 | `test_trace_matches_golden[s05_text]`、`[s06_tool_loop]` |
| 真实端点上的工具声明、参数累积、结果回传 | `test_live_tool_round_trip` |

### 4.3 反向验证

四个"删掉一段逻辑，看哪个测试变红"的实验，都是真实跑过的：

1. **把 `stop_reason == "length"` 分支的条件改成永不成立**（等价于删掉这个分支）。
   `test_truncated_tool_calls_are_all_failed` 立刻失败，报错是
   `assert ['call_1', 'call_2'] == []`，两个被截断的调用都被执行了，正是这个分支要防的事。
2. **把 `is_error=result.is_error` 改成 `is_error=False`**。
   `test_tool_reported_error_keeps_details_and_structured_content` 失败，失败消息里能看到
   `ToolResultMessage(... is_error=False ...)`。模型会把"权限不足"当成成功结果继续推理。
3. **把 `content=list(outcome.result.content)` 改成 `content=outcome.result.content`**。
   `test_tool_result_is_copied_into_the_transcript` 失败，报错是
   `- original` / `+ originallate log line`。工具在 run 结束后往自己留着的列表里追加的行，
   直接写进了转录。
4. **把 `tool_execution_end` 的 `result=_snapshot(outcome.result)` 改成直接传对象**。
   `test_async_event_sink_cannot_corrupt_the_tool_result` 失败，报错是 `'' == 'original'`：
   异步接收器在处理事件时清空了结果内容，随后按同一份对象造出来的工具结果消息也是空的。

第 4 个实验第一次没跑出结果，值得单独记：用 `agent_loop` 时事件接收器是同步的
`stream.push`，订阅者的改写发生在消息造好之后，这个时序碰不到那条防护。改成用
`run_agent_loop` 注入一个异步 emit（S08 的 `Agent` 就是 `await` 每一个订阅者的），
才复现出"事件处理期间改结果"的真实窗口。测试写不出来时，先怀疑测试路径没走到。

### 4.4 尚未覆盖 / 已知限制

- **没有并发**。同一批里的多个调用严格排队。S07 已改成"预检串行、执行并发"，见
  [009](./009-parallel-tools-hooks.md)。
- **没有 `beforeToolCall` / `afterToolCall`**。权限拦截、结果改写都还没有接入点。S07 已补。
- **没有 `terminate`**。"整批结果都为 true 才早停"这条规则属于 S07，`AgentToolResult` 当时
  没有这个字段，工具无法表达"做完这一步就够了"。S07 已补。
- **批次没有上限**。模型如果一直调用工具，循环不会停。上游的低层循环同样没有上限，这件事
  属于 `AgentSession`（S12）的职责。
- **取消不会中断工具批次**。`CancelToken` 传给了工具，是否响应由工具自己决定；S06 的循环在
  一批调用之间不检查取消。S07 在"未开始的调用"上补了这一条。
- **`structured_content` 不会进工具结果消息**，与上游一致。程序化调用方目前也拿不到它，
  要等 S19 的 MCP 工具接入才有消费者。
- **工具声明要调用方自己写**。`AgentContext.tools` 是"能执行什么"，转录里的 `tools_added`
  是"声明了什么"，两者的差异计算在 S11。写错（声明了但没实现、实现了但没声明）不会报错，
  S11 的 `declareToolChanges` 会补上这条约束。
- **真实端点只测了一家**。DeepSeek 的 `deepseek-chat`。Anthropic 的 `tool_use` 块、
  OpenAI Responses 的 `namespace` 都没有走过真实链路。

---

## 5. 下一步

S07 在同一处结构上长出并发与钩子，四个落点当时是这样规划的（实际实现见
[009](./009-parallel-tools-hooks.md) §2）：

- `AgentLoopConfig` 加 `tool_execution`（默认 `"parallel"`）与 `before_tool_call` /
  `after_tool_call` 两个钩子；`AgentTool` 加 `execution_mode`；
- `run_tool_call` 增加 `context` 与 `assistant_message` 两个参数（钩子要读），并接上
  "阻止执行"与"字段级覆盖"两条规则；
- `_execute_tool_calls` 拆成预检与执行两段：预检串行发 `tool_execution_start`，执行用
  `asyncio.TaskGroup`；结束事件按完成顺序，结果消息按源顺序；
- 删除 PARITY P-22，并把 `test_multiple_tool_calls_run_one_at_a_time` 改成断言"并发确实发生
  了"（用 `asyncio.Event` 让第一个工具等第二个开始）。
