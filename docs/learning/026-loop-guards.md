# 026 — 长任务护栏与完成证据：让"停不下来"和"没验证就说通过"都变成可诊断的状态

> 对应切片：S24（`plan/2026-10-30-existing-defects.md`）
> 实现：`packages/braid-agent/src/braid_agent/loop.py:327-455`（护栏状态与签名）、
> `loop.py:459-580`（三道闸门）、`loop.py:925-985`（重复调用分派）、
> `loop.py:1252-1284`（护栏收尾）、`packages/braid-agent/src/braid_agent/types.py:284-300,501-530`
> （默认值、配置字段、事件）、
> `packages/braid-coding-agent/src/braid_coding_agent/session/evidence.py`（改动与验证的判定）、
> `packages/braid-coding-agent/src/braid_coding_agent/session/agent_session.py:562-586,1238-1296`
> （事件、追问与结算）、
> `packages/braid-coding-agent/src/braid_coding_agent/prompt/system_prompt.py:291-330`（规则）
> 上游：`pi/packages/agent/src/agent-loop.ts:172-329`（`runLoop` 的全部出口）
> 参考实现：Claude Code 的 `maxTurns` 与 Stop hook、OpenHands 的 Stuck Detector 与
> goal 判据（见 §1.3，链接与结论来自 2026-10-31 的公开文档）
> 前置阅读：[007](./007-minimal-agent-loop.md)（回合与出口）、
> [010](./010-stateful-agent-queues.md)（两层循环与注入点）、
> [014](./014-agent-session-orchestration.md)（`_handle_post_agent_run` 与会话级续跑）、
> [016](./016-retry-overflow.md)（重试与溢出恢复是另一条"再跑一次"的路径）

---

## 1. 原项目如何实现

### 1.1 上游的循环只有语义出口

`runLoop`（`agent-loop.ts:172`）的结构与 ppi 的 `_run_loop` 一一对应：外层等 follow-up、
内层跑完一个回合看 steering。所有出口都由**语义**决定：

```ts
while (true) {                                    // :188
  let hasMoreToolCalls = true;
  while (hasMoreToolCalls || pendingMessages.length > 0) {   // :192
    ...
    const message = await streamAssistantResponse(...);       // :251
    if (message.stopReason === "error" || message.stopReason === "aborted") {
      await emit({ type: "agent_end", messages: newMessages });  // :263
      return;
    }
    ...
    if (decision?.action === "end") {                          // :298
      await emit({ type: "agent_end", messages: newMessages });
```

四个出口分别是：错误或取消、`finishTurn` 要求结束、没有工具调用且队列为空、整批工具
要求 `terminate`。没有计数器，没有"同一个调用连续几次"的记录，也没有请求预算。

`grep -rn "maxTurns|maxSteps|doom|loop_limit" pi/packages --include=*.ts` 在 1.4.0 的
全部包（agent / ai / coding-agent / tui / mcp）里零命中。循环何时停下，上游交给
使用者的任务描述与 `finishTurn` 钩子决定，harness 自己不设数字。

### 1.2 代价落在谁身上

没有上界时，一个"再试一次就能好"的模型会把成本线性地推到用户身上：

- 工具结果以 `is_error` 回到转录，模型看到失败，再发同一个调用，循环不会自己减速；
- 每一次重复都是一次完整的模型请求，费用与延迟按次数累加；
- 用户唯一的止损手段是 Ctrl+C，而取消之后转录里只有一条 `aborted` 消息，
  没有"为什么走到这一步"的记录。

`docs/learning/008` 里记过一句相似的判断："工具结果必须是消息，不能只发事件"，
否则模型会反复调用同一个工具。那条规则保证了**模型看得见失败**，没有保证
**循环会因此停下来**。

### 1.3 成熟 harness 的三种做法

公开文档里能读到的三种机制，共同点比差异更值得记：

| 实现 | 上界 | 触发后的表现 | 护栏自身的上界 |
|---|---|---|---|
| Claude Code | `maxTurns`（一次用户发起的循环内的模型调用次数） | 往历史里追加 `[max_turns_reached]`，SDK 返回 `error_max_turns`，界面明确显示"被安全上限停下" | Stop hook 连续阻断 8 次后强制放行（`CLAUDE_CODE_STOP_HOOK_BLOCK_CAP`） |
| Claude Code（Stop hook） | 没有工具调用、本该结束时再问一次"真的做完了吗" | hook 可以 `block`，把理由塞回消息流再跑一轮 | 同上：`stop_hook_active` 让 hook 知道自己已经干预过 |
| OpenHands | `max_iterations`；Stuck Detector 默认开启 | 同样的 action + observation 重复 4 次、同样的 action + error 重复 3 次即判定卡死 | 判定基于"最近一次用户消息之后"的窗口，用户说话即重置 |

三条结论直接决定了本切片的形状：

1. **上界必须可配置**：交互式会话希望它大，批处理与 CI 希望它小，写死一个数字总有一
   半用户受害。
2. **触发必须可诊断**：`error_max_turns` 这种"结局是数据"的设计，让界面能显示"被上限
   停下"，用户不必对着一个没有解释的结束去猜。
3. **护栏本身要有上界**：会追问的机制必须记录"我已经问过了"，否则提醒会变成第二条
   无限循环。

---

## 2. 本次做了什么

### 2.1 三道闸门的位置

```mermaid
flowchart TD
    A["回合开始<br/>turn_start"] --> B["注入 steering / follow-up"]
    B --> C{"回合数 &lt; max_turns<br/>请求数 &lt; max_requests_per_run"}
    C -- 否 --> D["loop_guard_triggered<br/>+ error 助手消息<br/>+ turn_end + agent_end"]
    C -- 是 --> E["计数 +1，请求模型"]
    E --> F{"有工具调用?"}
    F -- 否 --> G["finish_turn / 队列判断"]
    F -- 是 --> H{"同一 tool_name + arguments<br/>连续第 3 次?"}
    H -- 是 --> I["loop_guard_triggered<br/>+ is_error 工具结果<br/>（这一次不执行）"]
    H -- 否 --> J["预检 → 执行 → 结果消息"]
    I --> G
    J --> G
    G -- 继续 --> A
    G -- 结束 --> K["agent_end"]
```

三道闸门都在 `_run_loop` 与 `_execute_tool_calls` 里，状态放在一个 `_LoopGuards` 对象上：
回合数、请求数、当前调用签名与连续次数、前几次的摘要。它是**一次 run 的局部状态**，
`run_agent_loop` 与 `run_agent_loop_continue` 各自新建一个。

### 2.2 为什么计数放在循环里，不放在会话里

会话层（`AgentSession`）能看见事件，看上去也能数 `message_start` 来得到请求数。
放在循环里的理由有三条，每条都能单独成立：

- **回合是循环的概念**。一个回合等于"一次请求 + 它引发的工具执行"，会话层看不到
  工具执行的边界在哪里（`tool_execution_end` 按完成顺序发，与回合不对齐）。
- **计数要在放行之前递增**。预算是"允许发起多少次"，用完成后的数字去比，会在越过
  上限之后才发现，而那次的花费已经产生。
- **重试与续跑必须被排除**。会话层的重试（S14）、溢出恢复、压缩摘要都会再发请求，
  它们属于"从失败里恢复"，性质与兜圈子不同。把它们算进同一个预算，一次 503 就能
  把预算吃掉三分之一。所以 `max_requests_per_run` 只数循环自己发起的请求，
  这一点写进了 `AgentLoopConfig` 的字段注释。

`max_turns` 与 `max_requests_per_run` 分开计数，即使当前实现里一个回合恰好一次请求。
两个数字的含义不同（"来回几次"与"花几次钱"），将来某个回合内部出现多次请求
（例如循环内的重试）时它们会分叉；现在就把它们写成两个字段，比事后再拆便宜。

### 2.3 重复调用的判定

签名是 `工具名 + 排序后的参数 JSON`（`_call_signature`）。排序是必要的：模型换个键
顺序重发同一个调用，仍然是同一个调用。调用 id 不参与签名，每次重发都有新 id。

连续次数在当前签名上累加，签名一变就清零。达到 `max_repeated_tool_calls`（默认 3）
时，这一次调用**不执行**，直接产出一条 `is_error` 结果，内容带上前几次的摘要：

```text
Tool call "read" was blocked: the same call with identical arguments has been requested
3 times in a row without progress. Change the arguments, use a different tool, or explain
why repeating it would help.

Previous attempts:
1. ok: 内容 {'path': 'README.md'}
2. ok: 内容 {'path': 'README.md'}
```

上面这三处选择直接影响误伤率与可诊断性：

- **拦在第 3 次**。第 1、2 次可能本来就是"再确认一下"，第 3 次相同调用几乎没有带来
  新信息的可能。OpenHands 的 Stuck Detector 对 action-observation 用的是 4 次、
  对 action-error 用的是 3 次，区别在于它还能观察 observation 是否相同；这里只看调用
  本身，所以取更紧的那个数。
- **拦截结果是一条工具结果**。模型必须看到"我被拦了、为什么"，否则它会以为调用
  还在排队，继续等或者重复发。这条规则与 008 的"工具结果必须是消息"是同一条。
- **用户说话就清零**。steering 与 follow-up 注入时 `reset_repeats()`。用户说"再读一遍，
  文件刚改过"时，同一个调用重新有了理由；护栏不该替用户否决这件事。

判定发生在**分派之前一次算完**（`_reject_repeated_calls`），不进入并发执行的任务。
预检本来就串行，护栏搭在这条路上，"第几次"才不会取决于工具完成的先后顺序。同一批里
发三个一样的调用，第三个当场就被拦下，不用等到下一回合。

### 2.4 完成证据：为什么在会话层

内核不认识 `write`、`edit`、`bash`，也不知道"改了文件要跑测试"。判定与追问都放在
`braid_coding_agent.session`：

```mermaid
sequenceDiagram
    participant M as 模型
    participant L as Agent 循环
    participant S as AgentSession
    participant F as 会话文件

    M->>L: toolCall write(path=app.py)
    L->>S: tool_execution_start(args)
    S->>S: 暂存 (tool_call_id → 参数)
    L->>S: tool_execution_end(is_error=False)
    S->>S: 记入 modified_paths
    M->>L: 文本"全部测试通过"
    L->>S: agent_end（本次 run 结束）
    S->>S: 有改动、无验证、没有追问过 → 排一条 follow-up
    S->>L: continue_()
    L->>M: 下一回合（上下文里多了那条追问）
    M->>L: 回答"这次没有验证"
    L->>S: agent_settled 之前结算
    S->>F: completion_evidence 事件（未验证）
```

判定用两条信息，都来自工具事件，不需要模型自报：

- `ToolExecutionStartEvent` 给出参数（`path` / `command`），`ToolExecutionEndEvent`
  给出成败，按 `tool_call_id` 配对。失败的 `write`/`edit` 不算改动，失败的 `bash`
  不算验证。
- "验证命令"按保守规则匹配（`evidence.py`）：可执行文件出现在命令位置上，且属于已知
  工具（`pytest`、`mypy`、`ruff`、`tsc`…），或者是"管理器 + 子命令"（`npm test`、
  `make verify`、`go test`），或者被 `uv run` / `sudo` / `bash -c` 包了一层。
  反过来，`grep pytest README.md`、`echo pytest`、`git commit -m "run pytest"` 都不算。

### 2.5 追问走 follow-up 队列

会话层已经有两条注入通道，追问没有新造第三条：

- `finish_turn` 钩子只能改变"继续还是结束"，要在其中塞消息得直接改循环的上下文，
  那条消息不会经过 `message_start` / `message_end`，既不落盘也不进 `Agent.state`；
- `Agent.steer` / `follow_up` 是既有通道，消息会作为普通用户消息走完整的事件与落盘
  路径，恢复会话时模型仍能看到"我被问过"。

走 `follow_up` 通道，因为时机正是"它本来要停下来"。会话在
`_handle_post_agent_run` 里排一条消息，返回值让 `_run` 的循环调用 `continue_()`，
这条路径本来就在处理重试与压缩后的续跑。

追问正文写成用户口吻（就是以用户消息的形式进转录的），并且给出三条出路：跑验证、
明说未验证、解释为什么不需要。只写"请验证"会让模型把它读成"再试一次"，然后在没有
新信息的情况下重复上一轮。

"标记未验证"做成事件而不改写最终回答的正文：助手消息是模型说的话，转录里的字必须
保持原样，否则下一回合、分支、导出看到的都是被会话层涂改过的历史。需要这份结论的地方
（文本模式的 stderr、REPL 的提示行、JSON/RPC 的 `completion_evidence`）都在读事件。

### 2.6 与上游和成熟实现的差异

| 层面 | 上游 Pi 1.4.0 | ppi | 理由与代价 |
|---|---|---|---|
| 回合与请求上界 | 没有 | `max_turns` / `max_requests_per_run`，默认 200/200 | 没有上界的循环在无人监督时能把账单推到任意大。代价：一个真的需要 300 回合的任务会在第 200 回合被叫停，用户得重发一次（会得到一条写明原因的失败消息） |
| 重复调用 | 没有 | 连续 3 次相同 `tool_name + arguments` 的第 3 次不执行 | 代价：轮询类用法（反复 `tail` 同一个日志）会被误拦一次；模型看到拦截原因后改变参数即可继续 |
| 护栏事件 | 没有 | `loop_guard_triggered`（JSON / RPC / REPL 都呈现） | 与 Claude Code 的 `error_max_turns` 同一立场：结局是数据。代价：事件协议多一个成员，所有 `match` 必须处理它（pyright 的穷尽性检查会强制） |
| 完成证据 | 没有；Stop hook 是扩展点，产品不带策略 | 会话层记录改动与验证命令，追问一次，`agent_settled` 之前发 `completion_evidence` | 比 OpenHands 的 judge 便宜（不额外调用模型），代价是判据是"有没有跑看起来像检查的命令"，不是"检查是否真的覆盖了改动" |
| 追问次数 | Stop hook 可连续阻断 8 次 | 一次 | 提醒的价值在第一次；第二次开始是会话在与模型对峙，成本由用户承担 |

PARITY 台账：P-91 至 P-95。

---

## 3. 提炼出的 Agent 知识

### 3.1 "一定会停"是 harness 的责任

模型的输出空间里没有"我该停了"这个保证。它可以一直产出工具调用，每一次都合法、
都能过 schema 校验、都值得执行。harness 能提供的只有两件事：**把上限写进配置**，
以及**在触发时说明是哪一道闸门**。

这也解释了为什么"再调一次模型问问它要不要停"不是护栏：那只是把循环延长一轮。
判断必须由循环自己的状态做出，回合次数、调用签名与剩余预算都不依赖模型输出。

### 3.2 护栏的三要素

一个能用的护栏要同时具备三件事，缺一件就会变成新的麻烦：

- **上界**：可配置，且默认值要按"无人监督"来定，不按"理想任务"来定。
- **诊断**：触发时给出"哪一个上限、用了几次、卡在哪个工具"。只返回一句
  "loop detected" 的护栏，用户既不能调参也不能判断该不该重试。
- **可复位**：用户输入到达时重置计数。没有这一条，护栏会否决用户的明确指令
  （"再读一遍"），而它本来只想拦住无人监督的兜圈子。

### 3.3 终止也要走完整的事件序列

护栏结束一次 run 时发的是 `loop_guard_triggered → message_start → message_end →
turn_end → agent_end`，最后那条助手消息的 `stop_reason` 是 `error`。这个形状有三个
用处：

- 只发 `agent_end` 的订阅者会以为任务正常完成（`docs/learning/007` 的同一条规则）；
- 不写失败消息，恢复会话后就看不到"为什么停"，转录里只留下一串工具结果；
- 文本模式的退出码、JSON 的 `stopReason`、RPC 的 `errorMessage` 都挂在这条消息上。

### 3.4 完成证据的两级做法

"模型说测试通过"这句话的可信度，取决于 harness 愿意为验证花多少成本：

| 级别 | 做法 | 成本 | 能证明什么 |
|---|---|---|---|
| 零 | 什么都不做 | 0 | 模型的自述 |
| 一（本切片） | 记录工具事件，有改动没验证就追问一次，最终标记"未验证" | 最多一次额外请求 | "这次运行里有没有跑过检查" |
| 二（OpenHands 的 goal loop） | 另起一个判定模型，拿转录里的命令输出与文件内容判断目标是否达成 | 每次收尾一次模型调用 | "检查是否真的覆盖了改动" |
| 三（人） | 用户自己看 diff 与测试输出 | 人的时间 | 全部 |

级别一拦得住最常见的那种情况：模型写完文件、直接写"全部测试通过"。它拦不住"跑了
一个不相关的命令"或者"测试通过了但没覆盖改动"，后者需要级别二。

### 3.5 常见陷阱

- **把追问写成新的循环**。追问一次之后必须记住"问过了"。Claude Code 给 Stop hook
  传 `stop_hook_active`、并设 8 次上限，处理的是同一件事。
- **把计数放在看得见事件的那一层**。事件流里"一次请求"与"一个回合"并不一一对应
  （重试、续跑、压缩摘要都会再发请求），按事件计数得到的数字没人能解释。
- **让护栏静默生效**。拦截一次工具调用却不告诉模型，模型只会重发；叫停一次 run 却
  不写失败消息，用户只会以为程序崩了。
- **只按工具名去重**。同一个 `bash` 跑不同命令是正常的工作流，按名字去重会误伤；
  必须把参数算进签名。

---

## 4. 如何验证

### 4.1 最小相关测试

```bash
uv run pytest packages/braid-agent/tests/test_agent_loop_guards.py -q
```

```text
19 passed in 0.23s
```

覆盖：回合上限精确停在 2 次请求、请求预算与回合上限分开触发、无限工厂脚本在 6 个回合
内结束、第 3 次相同调用被拦且带上两次摘要、参数变化与键序变化重新计数、steering 重置
计数、顺序模式、单批三次调用、事件字段快照、配置校验（含 ``Agent`` 构造期的校验）。

```bash
uv run pytest packages/braid-coding-agent/tests/session/test_completion_evidence.py \
  packages/braid-coding-agent/tests/repl/test_render.py -q
```

```text
56 passed in 0.79s
```

覆盖：写文件后声称通过会收到一次追问、第二次拒绝不再追问、验证命令压掉追问、
失败的 `edit` 不算改动、没有 bash 时不追问、只读 run 没有证据事件、失败收尾不追问、
跨 run 重置；以及 25 条 `is_verification_command` 正负样例与 6 条渲染断言。

```bash
uv run pytest tests/cli/test_loop_guard.py -q
```

```text
12 passed in 4.55s
```

覆盖：`--max-turns 2` 的进程在第三次请求前停下、JSON 流里 `loop_guard_triggered` 与
守卫事件相邻、会话文件最后一条是写明上限的失败消息、重复调用在事件流里
`isError: [false, false, true]`、未验证标记同时出现在 stderr 与 `completion_evidence`
事件里、参数面六条（4 条非法取值、缺值、帮助文本）。

### 4.2 全量

```bash
make verify
```

```text
uv run ruff check .             All checks passed!
uv run ruff format --check .    200 files already formatted
uv run pyright                  0 errors, 0 warnings, 0 informations
uv run pytest -q                1098 passed, 24 deselected in 32.62s
```

### 4.3 真实端点

```bash
uv run --env-file .env pytest tests/cli/test_loop_guard_live.py -m network -q -s
```

```text
[live] turn limit procs=1 stderr=Turn limit reached: this run used 1 of 1 allowed turns.
Report what is done and what is left; the remaining work needs a new run.
.
[live] completion evidence procs=2 modified=['notes.txt'] reply=[{'type': 'text', 'text':
'本次改动未经验证：按你的要求我没有运行任何 shell 命令，因此无法做检查（该文件只是纯文本
内容覆盖，也无项目测试可跑）。'}]
2 passed in 4.24s
```

两个进程共 4 次请求（进程上限 5）：

1. `--max-turns 1` + "用 bash 运行 `echo ppi-guard`"。DeepSeek 照做，工具结果回到转录；
   第二次请求在发出之前被拦下，进程退出码 1。这一条证明真实模型走完一次工具往返
   之后确实停得住；faux 脚本能否停住，离线用例已经证明过了。
2. 要求模型用 `write` 真的改一个临时文件、只用一句话回答、不跑任何命令。第一次回答
   没有任何验证命令，会话排出追问；模型在第二次回答里明确写了"改动未经验证"。
   这一条证明追问对真实模型是可理解的，而且只多花一次请求。

### 4.4 反向实验

| 撤掉的代码 | 结果 |
|---|---|
| `guards.admit_turn()` / `admit_request()` 两个调用 | 5 条用例变红；无限脚本那条被 `asyncio.timeout(5)` 掐断——正是这条护栏要防的症状 |
| `_reject_repeated_calls` 的返回值一律当作 `None` | 6 条用例变红（顺序、并发、单批、键序、steering、无限脚本） |
| `_should_remind_verification` 恒为 `False` | 4 条用例变红（2 条会话级、2 条进程级）；`unverified` 仍然为真，说明"标记"与"追问"是两条独立的路 |
| `reset_repeats()` 的调用 | steering 用例变红（第 3 次在执行前被拦，实际只执行 2 次） |
| 系统提示词里的验证规则 | golden 提示词用例变红 |

### 4.5 尚未覆盖与已知限制

- **重复判定只看"连续"**。`a, b, a, b, a` 这样的乒乓模式不会触发（每换一次签名就清零）。
  OpenHands 的 Stuck Detector 有专门的 alternating 检测（6 个来回），这里没做：
  多模型轮换参数重试是正常行为，误伤成本高于收益。
- **验证判定是"看起来像"**。`./scripts/check.sh` 这种项目自带脚本不会被识别，模型会
  收到一次追问，然后在回答里说明它跑的是什么。把识别规则做成项目配置（`.braid/config.toml`
  里的 `verify_commands`）要等 S26 的配置模型。
- **追问不检查工具集之外的验证方式**。没有 `bash` 时不追问，但也不会有别的证据来源；
  这种情况下 `unverified` 恒为真，用户需要自己判断。
- **预算不在会话层跨 run 累计**。用户在 REPL 里连续追问十次，每次都是一个新 run，
  每次都有完整的 200 回合预算。按会话累计会惩罚"长时间正常使用"，所以没做。
- **护栏的状态不落盘**。转录里留下的是结果（失败消息、被拦的工具结果），不是计数
  本身；恢复会话后是一次全新的 run。
