# 016 — 重试与溢出恢复：让"失败"变成可以被分类和处置的数据

对应切片 **S14**（PLAN §5 P4）。上游参照：

- `pi/packages/ai/src/utils/retry.ts`（全文）— 错误分类、退避公式、重试循环
- `pi/packages/ai/src/utils/overflow.ts`（全文）— 溢出识别的三种路径
- `pi/packages/coding-agent/src/core/agent-session.ts` 的 retry/overflow 段落
  （`_handlePostAgentRun`、`_prepareRetry`、`_checkCompaction` 的溢出分支、
  `_omitRecoveryAttempt`、`_willRetryAfterAgentEnd`、`_summarizationRetryCallbacks`）
- `pi/packages/coding-agent/docs/json.md` — `auto_retry_start`/`auto_retry_end`
  与 `agent_end.willRetry` 的协议形状
- `pi/packages/coding-agent/src/core/settings-defaults.ts` — `retry` 默认值
  （`enabled: true`、`maxRetries: 3`、`baseDelayMs: 2000`、`maxAgentDelayMs: 60_000`）

Python 侧交付：

| 上游 | Python | 职责 |
|---|---|---|
| `ai/src/utils/retry.ts` | `braid_ai/retry.py` | `RetryPolicy`、`retry_delay_ms`、`retry_assistant_call`、`is_retryable_assistant_error`、可取消退避 |
| `ai/src/utils/overflow.ts` | `braid_ai/overflow.py` | `is_context_overflow`、`is_recoverable_length`、模式表与排除表 |
| `agent-session.ts` retry/overflow 段落 | `braid_coding_agent/session/agent_session.py` | 会话级收尾循环、`auto_retry_*` 事件、`_failed_response`、溢出恢复钩子 |
| `modes/json-event.ts`（retry 事件） | `braid_coding_agent/modes/json_mode.py` | `auto_retry_*` 与 `agent_end.willRetry` 的 wire 形状 |

---

## 1. 原项目如何实现

### 1.1 两层失败处置，住在两个包里

Pi 把"失败"分成两类，处置机制分属两层，这个分层是 S14 最重要的结构事实：

```mermaid
flowchart TD
    E[助手消息 stop_reason=error] --> C{分类}
    C -->|"isRetryableAssistantError<br/>瞬时：5xx/429/网络/断流"| R["会话层自动重试<br/>指数退避，auto_retry_* 事件"]
    C -->|"isContextOverflow<br/>显式报错/静默超窗/length+0"| O["溢出恢复<br/>压缩一次 + 重试一次"]
    C -->|"配额/账单/认证<br/>NON_RETRYABLE 模式"| F[快速失败<br/>错误就是终态]
    C -->|aborted| A[永不重试<br/>取消是终态]
    R --> S[agent.continue 续跑]
    O --> S
    F --> T[run 结束<br/>agent_settled]
    A --> T
```

- **`braid_ai` 的 `retryAssistantCall`** 是一个**通用原语**：接一个"产出助手消息"的
  异步函数，按策略包上退避与回调。会话层的 agent-turn 重试**不经过它**——
  agent 级重试需要发事件、可取消、与压缩协同，这些是会话的职责；这个原语的
  真实调用点是**压缩摘要调用**（S15 的 `compact()`，配 `_summarizationRetryCallbacks`），
  让一次瞬时的流中断不再毁掉整个压缩操作。
- **`coding-agent` 的 AgentSession** 持有真正的 agent-turn 重试：run 结束后检查
  最后一条助手消息，可重试就 `_prepareRetry` → `_failedResponse` → `agent.continue()`。

### 1.2 会话级收尾循环：`agent_end` 之后的那段间隙

S13 的学习文档留了一个伏笔："自动恢复机制（S14/S15）发生在 agent_end 与
agent_settled 之间的间隙"。上游用一条 while 循环填满它：

```mermaid
flowchart TD
    P["agent.prompt&#40;messages&#41;"] --> W{收尾循环<br/>while !aborted}
    W --> H["_handlePostAgentRun&#40;&#41;"]
    H -->|取消| X[break]
    H -->|"最后一条助手消息可重试<br/>且 _prepareRetry 成功"| C["agent.continue&#40;&#41;<br/>（_failedResponse 已设置）"]
    C --> W
    H -->|"error 且 _retryAttempt>0"| FE["auto_retry_end&#40;success=false&#41;"]
    FE --> O{"_checkCompaction：<br/>溢出或可恢复 length？"}
    O -->|"是，未尝试过"| OC["省略失败尝试 → 压缩一次<br/>成功 → _failedResponse → continue"]
    OC --> W
    O -->|"否"| Q["return hasQueuedMessages&#40;&#41;"]
    Q -->|"有排队消息"| C
    Q -->|没有| X
```

三个关键细节：

1. **成功计数在 `message_end` 清零**，不在 run 边界。一个回合可能有多条助手
   消息（工具往返），第 2 条成功时就要发 `auto_retry_end(success=true)`——
   不能让第 1 条失败的计数漏到下一个回合。
2. **失败计数保留到"最终失败"才清零**。预算耗尽时 `_prepareRetry` 先把
   `_retryAttempt` 加回去再减掉，让外层能报出"第几次重试之后放弃的"。
3. **`_willRetryAfterAgentEnd` 在转发 `agent_end` 时计算**，塞进事件：
   `{"type":"agent_end", "messages":[...], "willRetry":true}`。订阅方据此决定
   是否把这次错误当终态展示——`willRetry=true` 意味着几秒后会自动重试。

### 1.3 `_prepareRetry`：省略先于等待

```mermaid
sequenceDiagram
    participant Loop as 收尾循环
    participant S as AgentSession
    participant SM as SessionManager
    participant AG as Agent

    Loop->>S: _prepareRetry(failedMessage)
    S->>S: _retryAttempt+1（超预算则回退并返回 false）
    S-->>Loop: emit auto_retry_start(attempt, maxAttempts, delayMs, errorMessage)
    S->>SM: appendContextEdit(失败消息的 entryId, null)
    Note over SM: 原始历史不动；投影从此不含这次失败
    S->>SM: 附带省略它引出的 toolResult（按 toolCallId 配对）
    S->>AG: _refreshFinalizedContext()（state.messages = 投影）
    S->>S: sleep(delayMs, retryAbortController)（可取消）
    alt 退避中被取消
        S-->>Loop: emit auto_retry_end(success=false, finalError="Retry cancelled")
    else 正常醒来
        S-->>Loop: true → 设置 _failedResponse → agent.continue()
    end
```

**省略（omit）是 S14 最精妙的一步**。失败响应已经写进会话文件（`message_end`
落盘，崩溃安全优先），但下一次请求不能把它发给模型——Provider 会看到一个
"助手说了半截话 + 用户重新提问"的错乱序列。上游的做法是追加
`context_edit(target, null)` 条目：原始历史保留这次失败（可审计），投影跳过它
（模型看不见），而且**省略是持久的**——进程崩溃后恢复会话，这次失败仍然不在
模型上下文里。附带效果：转录尾部的失败助手消息消失后，`agent.continue()` 的
"尾部必须是 user/toolResult"前置条件天然成立。

`_omitRecoveryAttempt` 还要配对清理：失败助手消息如果带 toolCall（`length`
截断的响应可能带），S06 的循环会为每个调用生成错误结果消息——省略时按
`toolCallId` 把结果一起省略，避免悬空的 toolResult 让下一次请求被 Provider 拒收。

### 1.4 overflow.ts：三种溢出，一张排除表

```mermaid
flowchart TD
    M[助手消息] --> E{"stop_reason=error<br/>且带错误文本？"}
    E -->|是| N{"命中排除表？<br/>Throttling error / rate limit / 429"}
    N -->|否| P{"命中 OVERFLOW_PATTERNS？<br/>25 条各厂商模式 + 413 前缀"}
    P -->|是| Y[溢出]
    P -->|否| CB{"provider=cerebras<br/>且 '4xx (no body)'？"}
    CB -->|是| Y
    E --> W{"传了 contextWindow？"}
    W -->|"stop 且 input+cacheRead > window"| Y2["静默溢出<br/>（z.ai：接受超长输入照常回答）"]
    W -->|"length 且 output=0<br/>且 input ≥ 99%×window"| Y3["截断式溢出<br/>（Xiaomi MiMo：裁到窗口正好塞满）"]
    E --> NO[不是溢出]
```

排除表的存在理由写在注释里：Bedrock 把限流格式化成
`"Throttling error: Too many tokens, please wait before trying again."`——字面命中
`too many tokens`，但限流该重试，压缩是错误的处置。**分类器的保守方向是：
宁可漏判（下次再判），不可误判（把限流压缩掉毫无意义）。**

`isRecoverableLength` 处理第三种情形的变体：`length` 停止且输出低于期望上限。
不管根因是上下文挤压还是 Provider 截断，处置都是同一个：一次有界的
compact-and-retry。

### 1.5 错误文本正则：三个防误报细节

`retry.ts` 的两张模式表（可重试 / 不可重试限额）沉淀了几十个真实事故：

- **状态码两侧的字母数字断言**：`(?<![a-z0-9])(?:429|500|...)(?![a-z0-9])`。
  否则请求 id 里的 `...429...`、字节数 `4290` 都会触发重试（#11057）。
- **限额模式优先于瞬时模式**：订阅限额常伪装成 429（`GoUsageLimitError`），
  不先排除就会重试到天荒地老。
- **溢出词不属于重试分类**：`too many tokens` 走 overflow，重试只会原样再撞一次。

---

## 2. 本次做了什么

### 2.1 文件映射与实现选择

- **`braid_ai/retry.py` 与上游逐函数对应**：`RetryPolicy`（dataclass 对应 interface）、
  `retry_delay_ms`（指数先钳制到 62 再求幂——Python int 不溢出，但 `2**10000`
  会卡死，PLAN 坑位提示）。`retry_assistant_call` 的循环结构、回调时机、
  取消归一化（`replace(response, stop_reason="aborted", error_message=None)`）
  与上游一致。**差异**：`backoff_sleep` 按 50ms 间隔轮询 `CancelToken`（见 2.2）。
- **`braid_ai/overflow.py`**：模式表逐条搬运（含每条的厂商注释），行为函数三个
  分支的顺序与判定阈值（99%）一致。模式用 `re.IGNORECASE` 对齐 TS 的 `i` flag。
- **AgentSession 接入**（对齐 `_handlePostAgentRun` 全流程）：
  - 收尾循环进 `_run` 的 `try` 块：`while not aborted: _handle_post_agent_run() → continue_()`；
  - `message_end` 记账：`_last_assistant_message`、成功清零计数 + 发
    `auto_retry_end(success=true)`、`user` 消息开始时复位溢出恢复标记；
  - `_prepare_retry`：预算检查 → `auto_retry_start` → `_omit_recovery_attempt`
    （context_edit 条目 + 投影刷新）→ 可取消退避；
  - `_check_overflow_recovery`：识别（显式/静默/截断）→ 一次性预算
    （`_overflow_recovery_attempted`）→ 钩子 → `_failed_response` + 续跑。
  - **"执行压缩"抽成注入的 `overflow_recovery` 钩子**：S14 交付恢复骨架，
    S15 的 `compact()` 接住 `OverflowRecoveryRequest(kind, will_retry)` 即成为
    标准实现。这让全部编排分支可以离线测试（PARITY P-53）。
- **JSON 模式**：`AgentEndWithRetryEvent`（`AgentEndEvent` 子类，加 `will_retry`）
  让 wire 形状与上游一致（`agent_end` 恒带 `willRetry`）；`auto_retry_start`/
  `auto_retry_end` 两个 case 按协议文档逐字段输出。子类方案让既有订阅者的
  `isinstance`/`event.type` 判断全部透明。

### 2.2 与上游的差异（细节见 PARITY.md P-51..P-55）

1. **重试默认关闭**（P-51）。上游 settings 默认 `enabled: true`；Python 侧
   `retry_policy=None` 等于关闭，显式传入才启用——没有 settings 管理器的库，
   默认行为必须可预测，真实退避（2s/4s/8s）出现在不知情的调用方与离线测试里
   就是事故。
2. **轮询式退避取消**（P-52）。`CancelToken` 是纯标志位（S00 的设计取舍），
   `backoff_sleep` 每 50ms 检查一次；上游 `AbortSignal` 是事件式唤醒。语义
   等价：退避中取消同样归一化为 `aborted`、发 `auto_retry_end(success=false)`。
3. **恢复钩子替代内建压缩**（P-53）：检测与编排同构，执行者待 S15。
4. **恢复耗尽不发 `compaction_end`**（P-54）：该事件属 S15 的事件面；错误本身
   经 `agent_end`/`agent_settled` 可见。
5. **发送前的压缩检查不做**（P-55）：`_prepareRun`/`prepareRequest` 的阈值压缩
   检查整体属 S15。

### 2.3 一个实现要点：消息对象 → 会话条目的映射

`_omit_recovery_attempt` 要写 `context_edit(target_id, None)`，就得知道"这条
内存里的消息对象对应哪个会话条目"。Python 的做法：

- `SessionRecorder.record` 在 `message_end` 时返回条目 id，
  AgentSession 记 `id(message) → entry_id`（record 时的对象、转录里的对象、
  会话条目里的对象是**同一个引用**——`SessionManager` 存对象不拷贝）；
- 恢复的历史消息（没经过本进程的 `message_end`）退回按**对象身份**反扫分支。

TS 侧用 `WeakMap` 实现同样的事。`id()` 方案的成立条件是"查表的消息都活着"——
查表只发生在转录消息与事件消息上，它们被转录引用着，id 不会复用。

## 3. 提炼出的 Agent 知识

- **失败是数据，但数据要分类**。Harness 对"模型调用失败"至少要区分四种处置：
  重试（瞬时）、恢复（溢出）、快速失败（配额/认证）、终止（取消）。把所有错误
  塞进一个"报错"通道，用户看到的就是"偶尔坏了，重开一下就好"。
- **重试在会话层，不在 Provider 层**。退避期间要能取消、要发事件让 UI 显示
  "将在 N 毫秒后重试"、要和压缩恢复协同（溢出优先于重试）——这些都需要会话
  的上下文。Provider 层只做传输归一化，重试放那里等于把策略焊死在传输上。
- **省略是持久的**。失败尝试的处理方式是追加 `context_edit(null)` 而不是删除
  消息：原始历史不可变（可审计、可分支），模型上下文是投影。任何"从历史里
  删点东西"的需求，在追加式会话树上的正确形态都是投影层排除。
- **一次性恢复预算**。溢出恢复只尝试一次（`_overflowRecoveryAttempted`）：
  压缩没能救回来说明问题不是"旧消息太多"，再压一次只是烧钱。有界的自愈
  是 Harness 和"永远重试的 while 循环"的区别。
- **成功即复位**。重试计数在成功响应的 `message_end` 清零、溢出标记在新用户
  输入时复位——自愈状态机的复位点必须比 run 边界更细，否则一个回合内的
  多条消息会互相污染计数。

## 4. 如何验证

### 4.1 离线测试（新增 68 个，全过）

```bash
uv run pytest packages/braid-ai/tests/test_retry.py packages/braid-ai/tests/test_overflow.py \
    packages/braid-coding-agent/tests/session/test_agent_session_retry.py -q
# 68 passed in 1.07s
```

覆盖 PLAN S14 测试清单的每一条：延迟序列（注入假 sleep）、配额快速失败、
取消退避（`auto_retry_end(success=false, finalError="Retry cancelled")`）、
预算耗尽、溢出钩子触发重试、静默溢出（`input+cache_read > window`）、
`length`+0 识别、压缩失败保留错误、`agent_end.willRetry` 与 retry 事件的
wire 形状、恢复失败无残余。

### 4.2 全量回归

```bash
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q
# ruff: All checks passed!；pyright: 0 errors (filesAnalyzed=55)；
# pytest: 714 passed, 14 deselected（14 = network 标记，默认离线）
uv run python examples/s14_retry.py   # 四段离线演示，全过
```

### 4.3 真实端点实测（DeepSeek，`.env` 凭证，共 10 次请求）

实测文件：`packages/braid-coding-agent/tests/session/test_retry_live.py`
（`RequestBudget(3)` 硬约束 + 调试探针，累计 10 次，达到预算上限即停）。

**实测 1-3 —— 首轮三连跑**（`test_retry_live.py -m network`，3 次请求）：

```bash
uv run --no-sync --env-file .env pytest \
    packages/braid-coding-agent/tests/session/test_retry_live.py -m network -q -s
```

- **成功请求零误重试**（1 次请求）：重试策略开启，正常回答，
  `retry_events == []`、`agent_end.willRetry=False`、预算 1/3。
- **真实 401 快速失败**（1 次请求）：注入错误 Key，服务端真实错误文本
  `"401: Authentication Fails (no such user)."`（`<status>: <body>` 形状），
  `is_retryable_assistant_error(真实消息) == False`，零 `auto_retry_start`，
  一次请求即终态——**分类器对真实错误文本的判定**得到验证。

**实测 4-5 —— 溢出探针**（`.scratch/pi-live/overflow_probe.py`，2 次请求）：

```bash
uv run --no-sync --env-file .env python .scratch/pi-live/overflow_probe.py          # 476,652 字符
uv run --no-sync --env-file .env python .scratch/pi-live/overflow_probe.py 18750    # 825,000 字符
```

结果推翻了"端点会报溢出错误"的预期：476k 字符 ≈ 86,669 tokens（DeepSeek 对
重复英文约 5.5 字符/token，不是 4），**还没超 128k 窗口**，正常回答；
825k 字符 ≈ 150k tokens 超窗后，服务端**静默截断输入**照常服务
（`input=63,349, output=16, total=150,021, stop_reason="length"`，无错误文本）。
这正是上游 overflow.ts 文档里 "Unreliable detection" 一档——DeepSeek 与
Ollama 的静默截断同类，**不返回可匹配的溢出错误**。

**实测 6-8 —— 修正后的三项实测**（改断言以匹配真实行为，3 次请求）：
成功路径与 401 路径再次通过；溢出项按"静默截断"事实改写。

**实测 9-10 —— `length` 截断的确定性实测**（2 次请求）：
第一次发现输出预算 64 tokens 内模型自然说完（`stop`），于是把该项的输出预算
压到 1（服务端必然以 `length` 截停）；第二次通过：

```bash
uv run --no-sync --env-file .env pytest packages/braid-coding-agent/tests/session/\
test_retry_live.py::test_live_truncating_endpoint_triggers_length_recovery -m network -q -s
# [live] usage: input=150022 output=1 total=150151
# [live] 截断后的输出头部：'收到'
# 1 passed
```

断言链条：`stop_reason == "length"` → `is_recoverable_length(真实消息, 8192)`
为真 → 恢复钩子收到 `("truncated_length", will_retry=True)` → 钩子返回 False →
零重试 → **原始历史保留该消息、投影里已被省略**（这次实测顺带验证了省略的
持久性：投影中找不到这条助手消息）。

**实测结论**：`retry` 的分类器在真实错误文本上判定正确（401 不可重试、成功
零误判）；DeepSeek 属于"静默截断"型端点，显式溢出错误路径（`error_overflow`）
在本端点无法触发，由离线测试覆盖；可恢复截断路径（`truncated_length`）在
真实端点上端到端生效。

### 4.4 尚未覆盖 / 已知限制

- **真实瞬时错误（503/429）的退避重试**无法确定性制造，`retry_assistant_call`
  的退避行为由离线测试覆盖；实测只验证了"不误重试"与"不重试"两个方向。
- **显式溢出错误（`error_overflow`）**在 DeepSeek 上不可触发（该端点静默截断），
  需要 Anthropic 类端点才能实测；离线测试覆盖全部三条识别路径。
- **发送前的压缩检查**（`_prepareRun` 的 `_checkCompaction`）按 P-55 推迟到 S15；
  上一次 run 以溢出告终后直接发新 prompt，错误会再发生一次。
- **graphify 索引未同步**：`graphify update` 的重build需要 Python tempfile
  （建探测文件再删除），会话后期环境的删除动作被安全策略统一拦截，
  重建失败（graph.json 仍停留在旧版，其中还残留着一次更早的 S14 尝试的符号，
  与当前代码不一致）。环境恢复后执行
  `graphify update /Users/roy/Workspace/ppi --force` 即可同步。
- 同一安全策略在工作区根目录留下了若干 4 字节的 tempfile 探针残留文件
  （`5xyntubv`、`mcj3x0m_` 等随机名，未被 git 跟踪），删除同样被拦截，
  需要手动清理。
