# 007 — 最小 Agent Loop（S05）：把一次 prompt 变成一串事件和一条转录

> 对应 PLAN.md：**S05 最小 Agent Loop（无工具）**
> 上游基线：Pi 1.4.0（见 [source-baseline.md](./source-baseline.md)）
> 本次范围：`braid_agent/types.py`、`braid_agent/loop.py`、`braid_agent/__init__.py`、
> `packages/braid-agent/tests/test_agent_loop_text.py`、`test_agent_loop_trace.py`、
> `test_agent_loop_live.py`、`fixtures/traces/s05_text/`、`examples/s05_text.py`、
> PARITY P-19 ~ P-21

---

## 0. 一句话结论

回合状态机的全部职责可以压成一句：**在正确的时候、按正确的顺序，把消息放进转录，并把这件事说成事件。**

S05 的代码里，流式转发只占三分之一；真正需要判断的是另外两件事。失败与取消必须落成转录里的消息，否则恢复之后没人知道上一次尝试发生了什么；事件里的消息必须是快照，否则任何一个订阅者手欠，改坏的就是模型下一轮看到的上下文。

一次 run 的骨架：

```mermaid
flowchart TD
    A["agent_loop(prompts, context, config)"] --> B["后台任务：run_agent_loop"]
    B --> C["emit agent_start"]
    C --> D["emit turn_start"]
    D --> E["逐条 prompt：<br/>message_start + message_end<br/>并追加进转录"]
    E --> F["transform_context（可选）"]
    F --> G["convert_to_llm"]
    G --> H["get_api_key（可选）"]
    H --> I["stream_fn(model, 上下文, 选项)"]
    I --> J{"流事件类型"}
    J -- start --> K["partial 进入转录<br/>emit message_start"]
    J -- 内容块事件 --> L["按索引替换 partial<br/>emit message_update"]
    J -- done / error --> M["终态消息替换 partial<br/>emit message_end"]
    M --> N["emit turn_end"]
    N --> O["emit agent_end"]
    O --> P["stream.end(本次 run 的消息)"]
    K --> J
    L --> J
```

---

## 1. 原项目如何实现

### 1.1 三个入口，一条主循环

上游 `packages/agent/src/agent-loop.ts`（959 行）对外有三个东西：

| 入口 | 职责 | 本文对应 |
|---|---|---|
| `agentLoop` | 造事件流，后台跑 `runAgentLoop`，跑完 `stream.end(messages)` | `agent_loop` |
| `agentLoopContinue` | 从现有转录继续，不追加 prompt；先校验尾部不能是 assistant | `agent_loop_continue` |
| `runAgentLoop` / `runAgentLoopContinue` | 真正的控制流，接收 `emit` 回调 | `run_agent_loop` / `run_agent_loop_continue` |

`runAgentLoop` 只做三件事：发 `agent_start`、发 `turn_start`、把 prompt 逐条发 `message_start` / `message_end` 并写进上下文，然后把控制权交给 `runLoop`。

`runLoop` 是双层循环。外层等 follow-up（Agent 本来要停下来时才检查），内层处理工具调用与 steering。内层的每一次迭代就是一个回合：

```text
（只在本回合不是第一个时）emit turn_start
→ 注入 prepared / pending 消息（各自走 message_start/message_end）
→ prepareRequest（可替换上下文、模型、思考级别）
→ streamAssistantResponse
→ 若 stopReason 是 error / aborted：finishTurn → turn_end → agent_end → 直接返回
→ 收集 toolCalls
→ stopReason 是 length 时全部失败，否则执行
→ finishTurn → turn_end
→ 决策 end 则 agent_end 返回；否则轮询 steering，决定下一轮
→ 内层结束且没有 follow-up 时，才 agent_end
```

两个时序细节，读代码时不注意就会抄错：

- **第一个 `turn_start` 由 `runAgentLoop` 发，不在 `runLoop` 里发。** `runLoop` 只在 `lastCompletedTurn` 存在时才补 `turn_start`（`agent-loop.ts:216`），因为第一回合的 `turn_start` 已经先发过了。
- **prompt 的 `message_start` / `message_end` 发生在第一个 `turn_start` 之后。** 顺序是 `agent_start → turn_start → 用户消息 → 助手消息`，与 `packages/agent/README.md` 的 "prompt() Event Sequence" 一致。

### 1.2 `streamAssistantResponse`：一个槽位与两处细节

这是整条链路里最容易写错的一段（`agent-loop.ts:390-479`）。它先做三道投影，再消费流：

```mermaid
sequenceDiagram
    participant L as runLoop
    participant S as streamAssistantResponse
    participant T as 转录 context.messages
    participant P as Provider 流
    L->>S: 上下文 + 配置 + emit
    S->>S: transformContext → convertToLlm → normalizeContext
    S->>S: getApiKey(provider)（每次请求都解析）
    S->>P: streamFn(model, context, {...config, apiKey, signal})
    P-->>S: start(partial)
    S->>T: push(partial)
    S-->>L: emit message_start
    P-->>S: text_delta(partial)
    S->>T: 按最后一条替换 partial
    S-->>L: emit message_update
    P-->>S: done(final)
    S->>T: 按最后一条替换 final
    S-->>L: emit message_end
```

两处细节常被漏掉：

1. **没有 `start` 就直接 `done` 的 Provider**：`addedPartial` 为假，循环要补一个 `message_start`，否则订阅者只看到 `message_end`，UI 上这条消息会"凭空出现"。
2. **`thinkingLevel` 是循环写上去的**：`Object.assign(await response.result(), { thinkingLevel: config.reasoning ?? "off" })`。记录的是**请求的**级别，Provider 实际用没用是另一回事。

### 1.3 事件顺序来自代码结构

上游没有"事件顺序表"这种东西，顺序是控制流的副产品。四条硬约束可以从代码直接读出来：

- `agent_start` 在第一个 `turn_start` 之前（`runAgentLoop` 里两行连续 emit）；
- 同一条消息的 `message_start` 一定先于它的 `message_update` / `message_end`（后两者都在流的消费循环里）；
- `turn_end` 在该回合所有工具结果消息之后（`executeToolCalls` 返回后才 emit）；
- `agent_end` 是最后一条（`runLoop` 的所有出口都只 emit 它一次）。

### 1.4 失败收尾在 `Agent` 层，不在循环里

`runAgentLoop` 不捕获 `convertToLlm` 抛出的异常，也没有 `try` 包住 `streamFunction` 的调用。异常一路冒到 `Agent.runWithLifecycle`（`agent.ts:517`）的 `catch`，由 `handleRunFailure`（`agent.ts:542`）造一条失败消息并补事件：

```text
message_start(failure) → message_end(failure) → turn_end(failure) → agent_end(messages=[failure])
```

失败消息的字段是固定的：空文本块、`EMPTY_USAGE`、`stopReason` 取 `aborted` 或 `error`、`errorMessage` 放异常文本。

这解释了上游为什么"低层循环会抛、上层不崩"：`Agent` 是循环的宿主，它负责把一个编程错误翻译成一条可读的转录记录。S05 还没有 `Agent`（那是 S08），但 Python 侧不能照抄这个分层，原因见 §2.2。

---

## 2. 本次做了什么

### 2.1 文件映射

| 上游 | Python | 说明 |
|---|---|---|
| `agent/src/types.ts` 的 `AgentContext` / `AgentLoopConfig` / `AgentEvent` | `braid_agent/types.py`（257 行） | 只留 S05 需要的字段与七个事件类 |
| `agent/src/types.ts` 的 `AgentMessage`（声明合并） | `braid_agent/types.py` 的 `AgentMessage` | 改用联合类型，见 §2.2-1 |
| `agent-loop.ts` 的 `agentLoop` / `agentLoopContinue` | `braid_agent/loop.py` 的 `agent_loop` / `agent_loop_continue`（427 行） | 事件流包装 + 后台任务 |
| `agent-loop.ts` 的 `runAgentLoop` / `runLoop` / `streamAssistantResponse` | `run_agent_loop` / `_run_turn` / `_stream_assistant_response` | 无工具版本 |
| `agent.ts` 的 `handleRunFailure` | `loop.py` 的 `_emit_run_failure` | 位置换了，规则不变，见 §2.2-2 |
| `agent-loop.ts` 的 `declareToolChanges` / `executeToolCalls` | 无 | S06 与 S11 |
| `agent/src/stream-fn.ts` 的 `getDefaultStreamFn` | 无 | 不做全局默认，见 §2.2-6 |

### 2.2 六个关键决策

**① `AgentMessage` 用联合类型，不用 Protocol。**

PLAN S05 写的是"`AgentMessage` 要允许应用自定义角色"，上游用 TypeScript 的声明合并实现。Python 侧的直觉写法是 `Protocol`，但 pyright strict 连着否掉了三种：

| 写法 | pyright 的拒绝理由 |
|---|---|
| `class AgentMessage(Protocol): role: str` | `role` 是可变属性，因此不变；`Literal["assistant"]` 与 `str` 双向都要成立，做不到 |
| `@property def role(self) -> str` | 实现方把 `role` 声明成 `ClassVar`，与 `protocol` 里的实例属性不匹配 |
| `role: ClassVar[str]` | `ClassVar` 同样按可变处理，`Literal["assistant"]` 仍然不是 `str` |

根因是 `braid_ai.types` 的判别量是 `ClassVar[Literal["assistant"]]`（PARITY P-06），它比协议里声明的类型窄，可变属性不接受窄化。最终采用与上游同构的形状：

```python
class CustomAgentMessage(Protocol):
    role: str

type AgentMessage = Message | CustomAgentMessage
```

`Message` 的四个成员直接是联合的成员，不需要结构性匹配；自定义消息只要有一个 `role: str` 字段就能进来。代价写在协议上方：自定义消息的 `role` 注解必须写成 `str`，写成 `Literal[...]` 会被类型检查拒绝（可变属性不变）。

**② 失败收尾放在流边界，`Agent` 层留到 S08。**

PLAN S05 的契约写着"低层循环会中断，`Agent` 层捕获后生成 error 消息"。S05 没有 `Agent`，而 Python 的 `EventStream` 没有"拒绝"这个概念：后台任务抛了异常，`agent_end` 永远不会来，消费者的 `async for` 会一直挂着。

上游也有同样的问题（`void runAgentLoop(...).then(...)` 的拒绝没人接），只是 Node 会打印一条 unhandled rejection 警告。Python 侧把这个风险提前消掉：`_drive` 捕获异常，发一条失败消息并补齐事件，再 `stream.end()`。规则与 `handleRunFailure` 一致，宿主不同。

S08 的 `Agent` 会直接调用 `run_agent_loop` 并保留自己的 `try/except`，走同一条规则。两层各有一份"失败变消息"的代码，看着重复，实际是分层的结果：谁来接收异常，谁就负责把异常翻译成消息。

**③ 事件里的消息是深拷贝快照。**

上游对 `message_start` / `message_update` 只做对象展开（浅拷贝），所有事件共享同一个 `content` 数组。S02 的 P-11 已经在 Provider 层改成深拷贝，这里沿用同一条规则并扩到循环：订阅者拿到事件后随手 `content.clear()`，转录不受影响。

`test_event_messages_are_snapshots` 就是照这个场景写的。例外只有 `agent_end.messages`：它是本次 run 的产出，顶层列表复制、消息本体与 `stream.result()` 相同。

**④ partial 在转录里的位置用索引，不用"最后一条"。**

上游写的是 `context.messages[context.messages.length - 1] = partialMessage`。S05 没有工具，这条写法碰巧不出错；但 S06 之后，流进行中随时可能有别的消息进来（工具结果、steering），按"最后一条"替换会改到别人的槽位。循环在 `start` 事件时记下索引，之后所有替换都打在这个索引上。

**⑤ 请求选项是显式字段，不从配置对象展开。**

上游 `AgentLoopConfig extends SimpleStreamOptions`，请求时把整个配置对象展开进选项，再覆盖 `apiKey`、`identity`、`signal`。Python 侧用 `stream_options: SimpleStreamOptions` 一个字段承载请求参数，循环只覆盖两个值：`api_key`（来自 `get_api_key`）与 `signal`。

这样做的收益是 `AgentLoopConfig` 与 `SimpleStreamOptions` 的字段集合可以各自演化，`dataclasses.replace` 也不会把循环不认识的字段带进请求。

**⑥ 没有全局默认 `stream_fn`。**

上游 `stream-fn.ts` 有一个进程级的 `setDefaultStreamFn`，给省略 `streamFn` 的调用方兜底。Python 侧把 `stream_fn` 设成必填的关键字参数。少一处进程级可变状态，测试之间不会互相污染；代价是每个调用点都要显式给出，而这恰好是希望调用方想清楚的地方（faux 还是真实端点）。

### 2.3 与 PLAN 草图的差异

| PLAN 草图 | 实现 | 原因 |
|---|---|---|
| `AgentContext(messages, tools)` | 只有 `messages` | S05 没有工具，`AgentTool` 与执行路径一起在 S06 引入 |
| `agent_loop(prompts, context, config, signal, stream_fn)` | `agent_loop(prompts, context, config, *, stream_fn, signal=None)` | `stream_fn` 必填、`signal` 可选，位置参数排不出这个顺序 |
| `AgentLoopConfig.model` + `convert_to_llm` + `transform_context` + `get_api_key` | 多加 `stream_options` 与 `clock` | 请求参数与失败消息时间戳都需要注入点（PLAN §3.6） |
| `run_agent_loop(...)` 返回 `list[AgentMessage]` | 同 | 未变 |
| `agent_loop_continue` | 另加 `run_agent_loop_continue` | 与上游一致；校验放在两个入口各做一次，因为两条路径都可能被直接调用 |

### 2.4 与 Pi 的行为差异

三条，已记入 [PARITY.md](../../PARITY.md)：

- **P-19**：`agent_loop` 在流边界把 run 级异常编码成失败消息（`message_start` → `message_end` → `turn_end` → `agent_end`）。上游低层循环让 Promise 拒绝，`agent_end` 不会发出，收尾由 `Agent` 层完成。
- **P-20**：`message_start` / `message_update` / `message_end` / `turn_end` 里的消息是深拷贝。上游是浅拷贝，多个事件共享同一个 `content` 数组。
- **P-21**：`turn_end.message` 的类型是 `AssistantMessage`。上游声明成 `AgentMessage`，运行时永远是助手消息。

### 2.5 行数核算

| 文件 | 行数 | 构成 |
|---|---:|---|
| `braid_agent/types.py` | 257 | 模块文档 40 + 类型与协议 60 + 七个事件 130 + 导出 |
| `braid_agent/loop.py` | 427 | 模块文档 45 + 四个入口 110 + 回合与流 120 + 失败收尾 70 + 内部工具 80 |
| `test_agent_loop_text.py` | 456 | 13 个用例 + 装配用的 Harness |
| `test_agent_loop_trace.py` | 219 | fixture 装载、事件投影、golden 比对 |
| `test_agent_loop_live.py` | 202 | 2 个真实端点用例（3 次请求） |
| `examples/s05_text.py` | 328 | 三个演示段落 + 事件打印器 |
| `fixtures/traces/s05_text/` | 80 | input / events / final / meta |

`loop.py` 里真正的控制流大约 150 行，其余是解释"为什么这么写"的注释。上游对应部分是 959 行，差在工具执行、并行、钩子与队列。

---

## 3. 提炼出的 Agent 知识

### 3.1 转录是唯一的输入投影

循环里没有"当前对话"这种状态。每次请求都是同一条流水线：转录 → `transform_context` → `convert_to_llm` → `Message[]`。

```mermaid
flowchart LR
    A["AgentMessage 转录<br/>（可以是自定义角色）"] --> B["transform_context<br/>裁剪 / 注入"]
    B --> C["convert_to_llm<br/>过滤 / 降级"]
    C --> D["Message<br/>system / user / assistant / toolResult"]
    D --> E["Provider 请求"]
```

三个好处，都能在后续切片看到用处：压缩只需要在 `transform_context` 里替换旧区间（S15），分支只需要换一份转录（S09），自定义消息只需要在 `convert_to_llm` 里加一条分支（S12）。坏处也很直接：每一步都是"就地变换一个列表"，改错位置不会报错，只会让模型看到不同的东西。所以这两处回调的契约都写着"不得抛异常"，校验留给测试。

### 3.2 失败是数据，取消也是

一次 turn 有三种终态：`stop`、`error`、`aborted`。三者在事件层面完全同构：

```text
turn_end { message: stop_reason=stop | error | aborted, toolResults }
```

`error` 与 `aborted` 属于正常收尾。理由放到恢复场景里就清楚了：会话文件里存的是消息，没有"这次跑挂了"这种记录。如果失败只留一条日志，恢复之后模型看到一个没有回应的用户消息，会以为该继续回答；如果失败是一条助手消息，模型能看到"上一次试过、失败了、原因是这个"。

取消同理。用户按 Ctrl+C，`CancelToken` 置位，Provider 在下一个检查点发出 `stop_reason="aborted"` 的消息，里面保留已经流出的半句话。S05 的演示里，被取消的回答留在转录里，长度比完整回答短，`error_message` 是 `Request was aborted`。

### 3.3 顺序靠结构保证，靠测试固定

事件顺序这类契约，口头约定留不住。S05 用了两条手段：结构上把 emit 放在唯一的位置（`turn_end` 与 `agent_end` 各只有两处出口，正常收尾一处、失败收尾一处），测试上用 golden 逐条比对类型序列。

两种常见的改坏方式都会立刻被测试抓到：在 `turn_end` 前后插一个事件，`test_text_turn_event_order` 失败；把 `message_update` 换成 `message_end`，同一个测试失败。

### 3.4 90 秒面试表述

> 问题：一次 prompt 怎么变成一串可消费的事件和一条可恢复的转录？
>
> 约束：流式响应不能攒完再发；Provider 会失败；用户会取消；失败与取消之后转录仍然要能解释发生了什么。
>
> 方案：把循环拆成"投影、请求、转发、收尾"四步。投影是 `transform_context` 与 `convert_to_llm` 两道纯变换；请求把凭证解析放在每次调用之前；转发时用索引占住 partial 的槽位，增量只发事件、不进上下文；收尾时无论成功失败都发 `turn_end` 与 `agent_end`，失败与取消各是一条助手消息。
>
> 代价：多了一层消息类型（`AgentMessage` 与 `Message` 分开），多了一次深拷贝，失败消息会进模型上下文。换来的是：UI、JSON 模式、RPC 消费同一套顺序，恢复后模型知道上次为什么失败。

---

## 4. 如何验证

### 4.1 命令与真实输出

```bash
$ uv run pytest packages/braid-agent/tests/test_agent_loop_text.py -q
.............                                                            [100%]
13 passed in 0.09s

$ uv run pytest packages/braid-agent/tests/test_agent_loop_trace.py -q
.                                                                        [100%]
1 passed in 0.12s

$ uv run python examples/s05_text.py
==================================================================
1. 一次 prompt 的完整事件序列（FakeClock + 固定分块）
==================================================================
[agent_start]
[turn_start]
[message_start] user 消息
[message_end]   user
[message_start] assistant 消息
  回合状态机决定一轮何时结束、下一轮何时开始。
[message_end]   assistant
[turn_end]      stop_reason=stop tool_results=0
[agent_end]

转录：
  0. user      '用一句话说明回合状态机管什么。'
  1. assistant stop     '回合状态机决定一轮何时结束、下一轮何时开始。'

golden 对拍：12 个事件，类型序列一致
...
[turn_end]      stop_reason=aborted error=Request was aborted tool_results=0
完成：以上全部离线运行，没有发出任何网络请求。
```

真实端点（DeepSeek `deepseek-chat`，`max_tokens=64`）。实测分三轮，每轮不超过 3 次请求，合计 6 次：第一轮 3 次（单回合用例通过，两回合用例挂在一条写错的断言上），第二轮 2 次（改完断言后通过），第三轮 1 次（补打用量输出）。

```bash
$ uv run --env-file .env pytest packages/braid-agent/tests/test_agent_loop_live.py -m network -q -k single_turn -s
[live] events=24 updates=16 chars=26 usage=input:19 output:14 duration_ms=1072
.
1 passed, 1 deselected in 1.19s

$ uv run --env-file .env pytest packages/braid-agent/tests/test_agent_loop_live.py -m network -q -k second_turn
.                                                                        [100%]
1 passed, 1 deselected in 1.29s
```

24 个事件里有 16 条 `message_update`，把 16 段 delta 拼起来与最终消息的 26 个字符完全相等。第二个用例把第一回合的助手消息带进第二回合，模型答出 42，且第二回合的 `usage.input` 大于第一回合。

```bash
$ make verify
uv run ruff check .            All checks passed!
uv run ruff format --check .   39 files already formatted
uv run pyright                 0 errors, 0 warnings, 0 informations
uv run pytest -q               258 passed, 2 deselected in 2.06s
```

### 4.2 覆盖了什么

| 契约 | 证据 |
|---|---|
| 事件顺序（12 个事件，含 4 条流式更新） | `test_text_turn_event_order` |
| prompt 先进入转录，再请求 | `test_prompt_messages_enter_the_transcript_before_the_request` |
| 第二次 prompt 从现有转录继续 | `test_second_prompt_continues_the_transcript` |
| Provider 报错变成助手消息 | `test_provider_error_is_a_message_not_an_exception` |
| 取消保留半句话、没有 `stop` 终态 | `test_abort_mid_stream_keeps_partial_text_and_ends_the_run` |
| `convert_to_llm` 违约 → error 消息，请求未发出 | `test_convert_to_llm_failure_becomes_an_error_message` |
| 流没有终态事件 → error 消息 | `test_stream_without_terminal_event_is_reported_as_error` |
| `transform_context` 先于 `convert_to_llm`，每次请求一次 | `test_transform_runs_before_convert_once_per_request` |
| `get_api_key` 覆盖显式 `api_key`，返回 `None` 时保留原值 | `test_get_api_key_wins_over_explicit_options` |
| 事件里的消息是快照 | `test_event_messages_are_snapshots` |
| `agent_loop_continue` 的两种非法尾部 | `test_agent_loop_continue_rejects_invalid_tails` |
| 不在事件循环内调用报错 | `test_agent_loop_requires_a_running_loop` |
| trace fixture 逐字段一致 | `test_trace_matches_golden` |
| 真实端点的流式一致性与多回合传递 | `test_live_single_turn_streams_text`、`test_live_second_turn_carries_the_transcript` |

golden 没有归一化步骤。时钟固定在 `input.json` 的 `clock_ms`，faux 分块固定成 16 字符，S05 也不产生工具调用 id，所以整条事件流可以逐字段相等。PLAN §6.3 给的归一化规则是给真实 Provider 录制用的；这里不用它，等于少了一层"看起来一样"的模糊地带。

### 4.3 反向验证

两处"删掉分支，看哪个测试变红"的实验，都是真实跑过的：

1. **把失败编码的 `except Exception` 改成 `except ZeroDivisionError`**（等价于删掉这条分支）。`test_convert_to_llm_failure_becomes_an_error_message` 与 `test_stream_without_terminal_event_is_reported_as_error` 双双失败，失败方式是 5 秒超时：后台任务抛了异常，流永远不结束，消费者一直等 `agent_end`。这正好复现了 P-19 里说的"Python 没有未处理拒绝告警"的场景。
2. **把 `message_end` 的 `_snapshot(final)` 换回 `final`**。`test_event_messages_are_snapshots` 立刻失败，报错是 `assert '' == 'Hello, pi agent loop.'`，因为订阅者清空了内容块，清的就是转录里那一条。

另外两次失败来自断言写错，值得单独记一笔。

第一次运行 `test_agent_loop_text.py` 时有 1 个用例失败：`test_text_turn_event_order` 里我按 21 个字符手算 delta 边界，写成 `"Hello, pi agent l"` 与 `"oop."`，实际是 `"Hello, pi agent "` 与 `"loop."`。分块规则（4 token × 4 字符 = 16 字符）本身没写错，是手算错了位置，改的是测试里的期望值。

真实端点那一轮也失败过一次。`test_live_second_turn_carries_the_transcript` 里我断言调用方传进去的 `context` 会包含第二个 prompt，实际第二个 prompt 由循环在内部追加，调用方的 `context` 只有 3 条消息。断言改成"把本次 run 的产出拼回 `context` 再比对角色序列"，同时保留"第二回合输入 token 更多"这条结构性证据。这次改的是断言，因为它误把循环的内部行为安到了调用方对象上。

### 4.4 尚未覆盖 / 已知限制

- **`stop_reason="toolUse"` 的响应会被当成普通结束。** S05 没有工具执行，模型若返回工具调用，循环只把这条消息写进转录就收尾，不生成任何工具结果。S06 补齐。
- **`length` 没有特殊处理。** 上游在 `length` 且带工具调用时整批失败；S05 无工具，因此与 `stop` 同路。
- **steering / follow-up 队列与 `finish_turn` 已在 S08 补上**，双层回合循环的实现与验证见 `010-stateful-agent-queues.md`。
- **`prepare_request` / `prepare_next_turn` 仍等真实调用方**（S12 的会话恢复与 S15 的压缩）。它们的调用点已经清楚（每次请求前、下一回合前）。
- **失败消息的 `usage` 是零值。** 与上游一致，代价是用量统计里看不出失败请求，S14 做重试与成本统计时要复查。
- **`agent_loop` 的后台任务没有对外句柄。** 调用方只能通过 `stream.result()` 等结果，无法单独 `cancel` 那个任务。取消走 `CancelToken`，这是设计选择；如果将来需要任务级取消（例如事件循环收尾），要补一个返回句柄。
- **真实端点只用了一家。** DeepSeek 的 `deepseek-chat`，非推理模型。推理模型（`reasoning_content`）与 `length` 截断在 S03 的 fixture 里覆盖，S05 没有对真实推理模型跑过。

---

## 5. 下一步

S06 在 `_run_turn` 里长出工具批次，本切片的四个位置会成为落点：

- `AgentContext` 加 `tools`，`AgentTool` / `AgentToolResult` 进 `types.py`；
- `_run_turn` 在 `turn_end` 之前插入"收集 toolCall → 校验 → 执行 → 生成 `toolResult` 消息"，并把 `turn_end.tool_results` 填上；
- 失败分支第一次有了意义：`error` / `aborted` 的回合不能进入工具执行，也不能再请求下一轮；
- `message_update` 之外新增 `tool_execution_start` / `update` / `end` 三类事件，`types.py` 的事件联合要扩，`test_agent_loop_trace.py` 的投影要补工具调用那一段（现在遇到 `toolcall_end` 会主动报"未覆盖"，免得投影悄悄漏掉工具调用）。
