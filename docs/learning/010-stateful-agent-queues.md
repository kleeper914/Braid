# 010 — 有状态 Agent 与消息队列（S08）：让循环变成可以一直对话的对象

> 对应 PLAN.md：**S08 有状态 Agent**
> 上游基线：Pi 1.4.0（见 [source-baseline.md](./source-baseline.md)）
> 本次范围：`braid_agent/queues.py`（队列原语）、`braid_agent/types.py`（状态、回合决策、
> 队列轮询点）、`braid_agent/loop.py`（双层回合循环）、`braid_agent/agent.py`（`Agent`）、
> `examples/s08_steering.py`、四份测试、PARITY P-27 至 P-31

---

## 0. 这次改动换来了什么

S05 到 S07 的循环是一次性的：给一组 prompt，跑到底，返回消息列表。调用方要想继续对话，
只能自己把结果拼回上下文再调一次。S08 之后，`braid_agent.Agent` 是一个长期存在的对象：
它持有转录，可以被订阅，还能在模型干活时插入新指令、被打断，或者等到真正空闲。

| 能力 | 之前 | 现在 |
|---|---|---|
| 转录 | 调用方自己拼接 | `agent.state.messages`，由 `message_end` 归约 |
| 插话（模型干活时） | 没有通道 | `agent.steer()`，下一回合开头注入 |
| 追加任务（等它干完） | 没有通道 | `agent.follow_up()`，本来要停时注入 |
| 订阅事件 | 每次 run 挂一个 emit | `agent.subscribe()`，跨 run 有效 |
| 取消 | 调用方传 `CancelToken` | `agent.abort()`，转录里留下 aborted 消息 |
| 空闲判定 | 自己数事件 | `agent.wait_for_idle()`，等订阅者也跑完 |

一条 run 的完整生命周期，以及它和队列的关系：

```mermaid
sequenceDiagram
    participant C as 调用方
    participant A as Agent
    participant L as 循环（_run_loop）
    participant M as 模型

    C->>A: prompt("读 a.txt")
    A->>L: run_agent_loop(转录快照, 配置)
    L->>M: 请求 1（prompt 消息）
    M-->>L: 助手消息（带 toolCall）
    L->>L: 执行工具批次
    Note over C: 此刻 C 调用 agent.steer("改读 b.txt")
    L->>L: 回合结束，轮询 steering 队列
    L->>M: 请求 2（工具结果 + steer 消息）
    M-->>L: 助手消息（无工具调用）
    L->>L: 无工具、无 steering → 轮询 follow-up（空）
    L-->>A: agent_end
    A->>A: 等全部订阅者完成 → is_streaming=False
    A-->>C: prompt() 返回
```

---

## 1. 原项目如何实现

上游把这一层放在 `packages/agent/src/agent.ts`（623 行）与 `agent-loop.ts` 的
`runLoop`（172–330 行）。四个组成部分：

### 1.1 `PendingMessageQueue`：队列不管时机

`agent.ts:149-180`，40 行的私有类，五个方法：

| 方法 | 行为 |
|---|---|
| `enqueue` | 排到队尾 |
| `hasItems` | 是否非空 |
| `peek` | 按 mode 选出"下一次注入"的那批：`all` 全部，`one-at-a-time` 只最旧一条 |
| `drain` | 取走 `peek` 选出的那批，其余保持原顺序 |
| `clear` | 清空 |

队列只回答"有几条、是哪几条、取走"三个问题。什么时候问，由
`runLoop` 里的两个注入点决定：steering 每回合问，follow-up 只在要停时问。把时机写进
队列，同一个数据结构就得同时表达"我有消息"和"现在该不该取"，两件事会互相打架。

### 1.2 `runLoop`：内外两层循环对应"打断"与"等待"

`agent-loop.ts:172-330`。这是本次移植的核心，结构值得完整画出来：

```mermaid
flowchart TD
    S["启动：先轮询一次 steering<br/>（用户可能在 prompt 前就排了队）"] --> OUTER

    subgraph OUTER["外层循环：处理 follow-up"]
        INNER_START["内层循环开始<br/>hasMoreToolCalls = true"] --> COND{"hasMoreToolCalls<br/>或有 pending 消息？"}

        COND -- 否 --> FOLLOW{"轮询 follow-up<br/>有消息？"}
        FOLLOW -- 有 --> PEND2["pending = follow-up"]
        PEND2 --> INNER_START
        FOLLOW -- 无 --> CONT{"explicitContinuation？<br/>（finish_turn 的 continue）"}
        CONT -- 是 --> CONT2["清掉标记，空回合一次"]
        CONT2 --> INNER_START
        CONT -- 否 --> DONE["agent_end，结束"]

        COND -- 是 --> INJECT{"已有完成回合？<br/>（lastCompletedTurn）"}
        INJECT -- 是 --> TS["发 turn_start"]
        INJECT -- 否 --> INJ
        TS --> INJ["逐条注入 pending：<br/>message_start/end + 推进转录"]
        INJ --> REQ["请求模型"]
        REQ --> ERR{"stop_reason 是<br/>error / aborted？"}
        ERR -- 是 --> HARD["finish_turn（决策被忽略）<br/>turn_end → agent_end，return"]
        ERR -- 否 --> TOOLS{"有 toolCall？"}
        TOOLS -- "有（length 截断则全批判失败）" --> EXEC["执行批次"]
        TOOLS -- 无 --> FT
        EXEC --> FT["finish_turn 决策"]
        FT --> TE["turn_end"]
        TE --> DEC{"决策？"}
        DEC -- "end" --> DONE
        DEC -- "其他" --> POLL["轮询 steering"]
        POLL --> MORE{"有工具结果<br/>或新 steering？"}
        MORE -- "有（continue 不必单独兑现）" --> INNER_START
        MORE -- 无 --> INNER_START
    end
```

两条容易看漏的规则：

- **`explicitContinuation` 的兑现方式**。`finish_turn` 返回 `continue` 时，如果工具
  结果或 steering 已经能引出下一次请求，它就不额外做任何事（304–307 行把它清掉）；
  只有没有任何消息可用时，外层才用当前上下文跑一个"空回合"（319–323 行）。这个设计
  让 `continue` 语义是"保证至少再请求一次"，代价是钩子无脑返回 `continue` 会死循环，
  上游 README 明确警告了这一点。
- **`prepareNextTurn` 之后会再轮询一次 steering**（213–215 行）。准备钩子可能跑很久
  （压缩），期间排进来的 steering 不能等到下一个回合才被看到；但只在第一次轮询为空时
  才补问，否则 one-at-a-time 模式下同一回合会注入两条。

### 1.3 `Agent`：状态归约与监听者在同一个入口

`agent.ts:575-622` 的 `processEvents` 是整个类的心脏，每个事件先归约状态、再通知：

| 事件 | 状态变化 |
|---|---|
| `message_start` / `message_update` | `streamingMessage = message` |
| `message_end` | `streamingMessage = undefined`；`messages.push(message)` |
| `tool_execution_start` / `end` | `pendingToolCalls` 增删 id |
| `turn_end` | 助手消息带 `errorMessage` 时记入 `state.errorMessage` |
| `agent_end` | `streamingMessage = undefined` |

通知部分按注册顺序 `await listener(event, signal)`。这个顺序保证监听者看到事件时，
状态已经是"这条事件生效之后"的样子，`message_end` 的监听者读转录，一定读得到刚进
来的那条消息。

### 1.4 run 的边界：`runWithLifecycle` 与 `finishRun`

`agent.ts:517-566`。一次 run 的三段式：

1. 开场：建 `AbortController`，建 `promise`，置 `isStreaming=true`、清空
   `streamingMessage` 与 `errorMessage`。
2. 执行：跑 `runAgentLoop` 或 `runAgentLoopContinue`。异常被 catch 住，调
   `handleRunFailure`，补一条失败助手消息和完整事件序列（`message_start` →
   `message_end` → `turn_end` → `agent_end`），`stopReason` 按是否已 abort 取
   `aborted` 或 `error`。
3. 收尾（`finally`）：`finishRun` 复位运行时状态、resolve promise、清 `activeRun`。

`agent_end` 与空闲是两件事：`agent_end` 只是"循环不会再发事件"，`waitForIdle` 和
`prompt()` 都要等到 `agent_end` 的监听者全部完成（README 里专门写了一段）。这给订阅者
留出了事务性收尾的位置（写会话文件、刷 UI），调用方不会在收尾中途就开始读盘。

### 1.5 `continue()` 的退路

`agent.ts:393-420`。尾部是用户消息或工具结果时，直接从现有转录继续。尾部是助手消息
时没法直接发送，于是退回队列：先取一批 steering，再取一批 follow-up；两者都空就报错。
取走 steering 的那一路要传 `skipInitialSteeringPoll: true`，否则循环启动时的第一次
轮询会把 one-at-a-time 队列里的下一条也带进来，同一个回合出现两条插话。

---

## 2. 本次做了什么

### 2.1 文件映射

| 上游 | Python | 说明 |
|---|---|---|
| `agent.ts` 的 `PendingMessageQueue` | `braid_agent/queues.py` | 独立成文件：它有 `Agent` 和单测两个消费点 |
| `agent.ts` 的 `Agent` | `braid_agent/agent.py` | `Listener`、`default_convert_to_llm` 一并导出 |
| `types.ts` 的 `AgentState` | `braid_agent/types.py` | getter/setter 属性换成 property |
| `types.ts` 的 `AgentTurnContext` / `FinishTurn` | `braid_agent/types.py` | 决策用 `Literal["end", "continue"]` |
| `types.ts` 的 `getSteeringMessages` / `getFollowUpMessages` | `braid_agent/types.py` 的 `MessagePoller` | 两个钩子共用一个类型 |
| `agent-loop.ts` 的 `runLoop` | `braid_agent/loop.py` 的 `_run_loop` | 结构一一对应 |
| `agent.ts` 的 `handleRunFailure` | `braid_agent/agent.py` 的 `_handle_run_failure` | 消息形状与流边界一致（P-19） |

### 2.2 关键实现选择

- **归约在前、通知在后**。`_process_events` 先按事件改状态，再 `await` 监听者。顺序
  反过来，`message_end` 的监听者会读到还没有那条消息的转录。
- **`pending_tool_calls` 每次换成新的 `frozenset`**。订阅者手里那份是稳定快照，和
  P-20"事件里的消息是快照"是同一条规则在集合上的应用。
- **`wait_for_idle` 用 `asyncio.shield` 包住 done future**。调用方自己被取消时，不该
  连带取消它正在等的那个 run 的收尾。
- **`_finish_run` 放在 `finally`**。监听者抛异常、循环抛异常，运行时状态都要复位，
  否则 `is_streaming` 卡在 `True`，Agent 永远拒绝下一次 `prompt()`。
- **外部取消单独处理**。`except asyncio.CancelledError` 补一条 `Run was cancelled` 的
  失败消息之后继续 `raise`：调用方需要知道自己的 task 真的停了，但转录里不能留下没有
  终态的助手消息。

### 2.3 与原版的差异

五条有意差异全部记录在 PARITY，这里只列一句话版本：

| ID | 差异 | 一句话理由 |
|---|---|---|
| P-27 | 构造参数平铺，没有 `AgentOptions`/`AgentInitialState`，没有 `systemPrompt` 合成 | 合成首条系统消息要 S11 的工具声明重放 |
| P-28 | `finish_turn` 返回 `"end"`/`"continue"`/`None` | 单判别量的联合类型就是 `Literal` |
| P-29 | `reset()` 恢复构造时的消息快照，而非重放当前转录的首条系统消息 | 重放要 S11 的合并能力 |
| P-30 | `abort()` 用 `CancelToken`，协作式取消 | Python 没有同步 abort 通知 |
| P-31 | 监听器持续抛错时异常照实传播给 `prompt()` 调用方 | 失败消息也走事件通道，通道坏了就没有"能送达的失败消息" |

另外两处简化：`prepareRequest` / `prepareNextTurn` 没有建模（它们的调用方是 S12 的
会话恢复与 S15 的压缩，现在加进来只是一份没人验证的签名）；`steering_mode` /
`follow_up_mode` 可以随时改（上游同样如此），但只在下一次轮询时生效，正在进行的
轮询不会中途换语义。

---

## 3. 提炼出的 Agent 知识

**① 队列管存取，循环管时机。**
steering 和 follow-up 用的是同一个队列类，行为差别全部来自"在循环的哪个位置调用
`drain()`"。想加第三种注入点（比如压缩后的重述消息），不需要新队列，只需要在循环里
找到那个位置。反过来的设计（队列自己带"什么时候允许取出"的规则）会让注入点的
清单散落在数据结构里，读循环时看不出一次 run 到底有几次取数。

**② 内外两层循环就是"打断"与"等待"的语义边界。**
把 follow-up 放进内层，它会和 steering 一样在每次工具批次后注入，"等它干完"就退化成
"打断它"。这两层循环是上游结构里少有的"结构即语义"的例子：读代码时先看这一层，比
读任何注释都准。

**③ 空闲点晚于最后一个事件点。**
`agent_end` 之后订阅者还要跑，`is_streaming` 覆盖到那一刻。这是契约：
订阅者被允许做事务性收尾（写盘、刷 UI），调用方必须等它们。少等一步的 bug 表现形式
是"偶发读到半个会话文件"，极难复现，因为竞态窗口就是最后一个监听器的执行时间。

**④ 事件、状态、订阅者是同一个入口的三件事。**
`processEvents` 先归约状态再通知，监听者永远看到"事件生效后"的世界。这个顺序是
"转录是唯一历史"能成立的前提：状态就是事件序列折叠出来的视图，没有第二个真相来源。
多个订阅者之间按注册顺序串行 `await`，加上并发批次的事件发送锁（009 §3.2），
"一条事件的分发完整走完才轮到下一条"在两条路径上都成立。

**⑤ 取消是数据，异常是异常。**
用户按 Ctrl+C（`abort()`）和外部取消整个 task（`task.cancel()`）走两条路：前者由
Provider 与工具在检查点识别，产出 aborted 消息，run 正常收尾；后者以 `CancelledError`
穿透，run 补一条 aborted 消息后让异常继续传播。混用两种语义（比如吞掉
`CancelledError`）会让调用方以为取消失败了。

---

## 4. 如何验证

### 4.1 命令与结果

```bash
# 离线全量
uv run pytest -q
# → 345 passed, 7 deselected

# 类型与静态检查
uv run ruff check . && uv run ruff format --check . && uv run pyright
# → All checks passed! / 54 files already formatted / 0 errors

# 真实端点（.env 提供密钥，3 次请求预算）
uv run --env-file .env pytest packages/braid-agent/tests/test_agent_state_live.py -m network -q -s
# → 2 passed
#   [live] 回合=2 首答='好' 追问后='42' usage=input:23->40
#   [live] 增量数=2 stop_reason=aborted error='Request was aborted'

# 离线演示
uv run python examples/s08_steering.py
# → 四段演示全部按预期输出（见 §4.3）
```

实测的三次请求分别花在：steering 用例的第一次提问（`usage.input=23`）与插话后的追问
（`usage.input=40`，多出的 17 个 token 就是第一回合回答加插话消息），以及取消用例那一次
被中途停掉的请求。`input` 的增长是"插话真的进了第二次请求"的直接证据：离线测试
只能证明消息进了 `TranscriptContext`，证明不了它被发出去。

### 4.2 反向实验

009 §4.4 留了一个承诺：事件发送锁（`_serialized_sink`）没有测试，因为当时没有会在
交付期间 `await` 的订阅者。S08 的 `Agent` 引入异步订阅者后补上了
`test_async_listener_delivery_is_atomic_during_parallel_tools`：两个工具并发执行，
订阅者处理每条 `tool_execution_end` 都 `await`，断言 enter/exit 严格成对。

验证它真的能失败：把 `_execute_tool_calls_parallel` 里的
`serialized = _serialized_sink(emit, lock)` 换成 `serialized = emit`，测试立刻变红，
`trace` 变成 `['enter:slow', 'enter:fast', 'exit:slow', 'exit:fast']`，慢事件的分发
中途被快事件插队。恢复锁后转绿。这条实验同时确认了锁的位置（包交付、不包执行）是
必要的：锁包住执行会让并发退化成串行。

### 4.3 离线演示的四段输出

`examples/s08_steering.py` 按顺序演示：工具执行中 steer（第 2 次请求的上下文末尾出现
插话）、工具执行中 follow_up（第 2 次请求没有它、第 3 次才有）、`agent_end` 监听器
执行期间 `is_streaming=True`、abort 后转录末尾是一条 `stop_reason="aborted"` 的消息
且 Agent 回到空闲。

### 4.4 尚未覆盖

- **`prepare_request` / `prepare_next_turn` 没有实现**，因此"准备钩子跑很久期间补问
  steering"这条上游规则（§1.2 第二条）也没有对应物。S12/S15 引入钩子时要一起补。
- **队列消息不参与工具装载声明**。上游注入 pending 前会过 `declareToolChanges`，把
  可执行工具与转录声明的差异写进系统消息；Python 侧要到 S11。当前 Agent 若在 run
  中途改 `state.tools`，模型不会被告知。
- **`continue()` 尾部为助手消息且队列恰好有消息**的路径在离线测试里只覆盖了 steering
  一路；follow-up 一路（`_run_prompt_messages` 不跳过首询）没有独立用例，靠
  `test_follow_up_runs_after_the_agent_would_stop` 间接覆盖。
- **真实端点只测了 DeepSeek**。协作取消依赖端点连续产帧；如果某个端点把整个回答放进
  一个 SSE 帧，取消检查要等下一帧，最坏情况是这次响应完整跑完。

---

## 5. 下一步

S09 会话树：把 `Agent` 的内存转录变成 JSONL 持久化、可分支的会话树。`Agent` 这一层
已经把"转录是唯一历史"立住了，S09 要做的是让这同一份历史能落盘、能恢复、能分叉。
`state.messages` 的归约路径（`message_end`）不变，多出来的只是入口与出口。
