# 003 — 事件流与 Faux Provider（S02）：把 Provider 的不确定性关进协议

> 对应 PLAN.md：**S02 事件流与 Faux Provider**
> 上游基线：Pi 1.4.0（见 [source-baseline.md](./source-baseline.md)）
> 本次提交范围：`braid_ai/event_stream.py`、`braid_ai/providers/faux.py`、`braid_ai/cancel.py`、
> `braid_ai/utils/clock.py`、`braid_ai/types.py`（增补）、`test_event_stream.py`、`test_faux.py`、
> `fixtures/events/text_basic.json`、`examples/s02_stream.py`、PARITY P-07…P-11

---

## 1. 原项目如何实现

### 1.1 一次响应不是"一个返回值"，而是一条事件序列

上游的 Provider 接口签名是"同步返回一个流"：

```ts
// packages/ai/src/types.ts:396
export type StreamFunction = (model, context, options?) => AssistantMessageEventStream;
```

调用方拿到的**不是消息**，而是一个还没开始产生内容的流对象。真正的产出发生在
`queueMicrotask` / 网络回调里，通过 `push()` 逐条交付。事件协议只有 12 种
（`types.ts:821`）：

```text
start                        partial（空内容，stopReason="pending"）
├─ thinking_start           contentIndex
│  ├─ thinking_delta        delta
│  └─ thinking_end          content（权威全文）
├─ text_start
│  ├─ text_delta
│  └─ text_end              content
├─ toolcall_start            partial.arguments 可能是 {} 或前缀
│  ├─ toolcall_delta        delta（一段 JSON 文本）
│  └─ toolcall_end          toolCall（完整参数）
└─ done | error              携带最终 AssistantMessage
```

为什么不是"同步返回最终消息 + 若干回调"？三个理由，决定了后面所有设计：

1. **增量必须能被同一套机制表达**。文本、思考、工具参数都是"边生成边到"，把它们
   塞进回调就把 UI、JSON 模式、RPC 分成三套实现；统一成事件后，三者只是不同的消费者。
2. **失败也是序列的一部分**。`error` 事件携带一条完整的 `stopReason="error"` 消息，
   所以"失败"能进转录（PLAN §1.3 不变量 2）。如果失败是 `throw`，调用方要在每个
   `await` 外面重建那条消息，重建出来的东西通常和成功路径长得不一样。
3. **流是背压的自然单位**。生产者的速度由网络决定，消费者的速度由渲染决定，两者之间
   必须有一个缓冲区；有了缓冲区，"慢消费者不丢事件"就变成一个可测试的契约。

### 1.2 `EventStream` 的内部只有两条队列

`packages/ai/src/utils/event-stream.ts`（全文 135 行）的骨架：

```text
                     ┌───────────────────────────────┐
   push(event) ─────►│ 有挂起的等待者吗？              │──是──► 直接交给最老的那个
                     └───────────────┬───────────────┘        （FIFO，不经过缓冲）
                                     │ 否
                                     ▼
                     ┌───────────────────────────────┐
                     │ 事件缓冲区（FIFO）              │
                     └───────────────┬───────────────┘
                                     │
   __anext__() ──────────────────────┴──► 有事件就立刻返回；没事件就登记等待者

   isComplete(event) 为真时额外：done = true，解析 finalResult（只解析一次）
```

三处容易看漏、但直接决定正确性的细节：

| 细节 | 上游做法 | 不这么做会怎样 |
|---|---|---|
| `push()` 是**同步**的 | 只入队/只给等待者置值，不 `await` | 生产者被消费者拖死；一个不读的 UI 卡住整个网络流 |
| `push()` 在 `done` 之后静默丢弃 | `if (this.done) return` | 每个 finally 都要写 try/except；迟到的事件本来就没有意义 |
| `end()` 逐个唤醒**所有**等待者 | `while (waiting.length > 0) waiter({done:true})` | 单哨兵只能唤醒一个消费者，其余永久挂起 |

### 1.3 `done` 与流关闭是两件事

这是 S02 最容易混为一谈、又最影响上层的一处：

```text
    push(done, message)                  end(result?)
          │                                   │
          ▼                                   ▼
   ───────●───────────────────────────────────●────────►
       结果确定                            没有更多事件
       result() 可以解析                    async for 退出
       message 就是要落盘的那条
```

- `done` 是**语义终止**：结果确定了，`result()` 可以解析。
- 关闭是**迭代终止**：`async for` 结束。
- 两者在正常路径上同时发生（`stream.push(done); stream.end(message)`），但 API 上必须
  分开：`EventStream` 是泛型类，`Agent Loop` 的终止事件同样携带结果（S05），而
  "只关闭、不给结果"在取消/转发场景里是合法的。

### 1.4 `duration_ms`：为什么流要自己计时，以及什么时候不记

`AssistantMessageEventStream` 继承上面的泛型流，只多做一件事——给最终消息写耗时
（`event-stream.ts:97-130`）：

```ts
readonly #startedAt = Date.now();                    // 墙上时间，用来比时间戳
readonly #startedAtMonotonic = performance.now();    // 单调时间，用来算耗时

#time(message) {
  if (this.done || message.durationMs !== undefined || message.timestamp < this.#startedAt) return;
  message.durationMs = Math.max(0, Math.round(performance.now() - this.#startedAtMonotonic));
}
```

四个条件缺一不可，各挡一类错误：

```text
  stream 创建            消息 timestamp           计时点
       │                       │                    │
   ────●───────────────────────●────────────────────●────►  时间
       │                                            │
       └────────── duration_ms = 计时点 − 创建点 ─────┘

  前提：timestamp ≥ stream 创建时间。否则说明这条消息不是这个流"看着开始"的
  （例如稍后回取的延迟结果），算出来的耗时不代表这次请求 → 不写。
```

- **`done` 之后不计时**：流关闭后推入的事件本来就被丢弃，给它们写耗时只会掩盖 bug。
- **已有 `durationMs` 不覆盖**：外层流转发内层流的结果时，内层的测量更准。
- **时间戳早于流创建不计时**：这是"转发别处开始的响应"的判据（PLAN S02 学习点第三条）。
- **用单调时钟而不是墙上时钟**：`Date.now()` 会被 NTP 校正/用户改表往回拨，算出来的
  耗时可能是负数。

### 1.5 Faux Provider：不是 mock，是一台可编程的 Provider

`packages/ai/src/providers/faux.ts`（733 行）里没有一行网络代码，但它实现了完整的
Provider 契约（`createProvider({api: {stream, streamSimple, ...}})`）。为什么值得这么重：

```text
                    ┌─────────────────────────────┐
   脚本队列 ─────────►│ createFauxCore              │
   [msg, fn, msg]    │  pendingResponses.shift()   │
                    │  callCount++                │
                    └──────────────┬──────────────┘
                                   │ queueMicrotask（不阻塞调用方）
                    ┌──────────────▼──────────────┐
                    │ resolve：fn() 或原值          │
                    │ structuredClone + 改写        │
                    │   api/provider/model         │
                    │ + withUsageEstimate          │
                    └──────────────┬──────────────┘
                    ┌──────────────▼──────────────┐
                    │ streamWithDeltas             │
                    │  partial = {...msg, content:[]}
                    │  逐块切分 → 逐块 push         │
                    └──────────────┬──────────────┘
                                   ▼
                        done / error（终态由 stopReason 决定）
```

关键行为清单（后面每条都有对应测试）：

| 场景 | 行为 |
|---|---|
| 队列没有脚本 | 推 `error`，`errorMessage="No more faux responses queued"`（不抛异常） |
| 工厂抛异常 | 同上，`errorMessage` 是异常文本 |
| `stopReason="pending"` | 到结尾才发现没有终态 → `error: "Faux response ended without a stop reason"` |
| `stopReason="error"/"aborted"` | 内容照常流出，最后是 `error` 事件 |
| 已经 aborted 的 signal | 直接一条 `error(aborted)`，连 `start` 都没有 |
| 中途 abort | 已流出的内容保留，没有 `*_end`、没有 `done` |
| 分块 | `tokensPerSecond` 未设置时 `queueMicrotask`（≈ 立即），设置了则按 token 数 sleep |
| 分块大小 | `charSize = max(1, tokenSize * 4)`，`tokenSize ∈ [min, max]` 随机 |

`charSize = tokenSize * 4` 这条"4 字符 ≈ 1 token"的约定在 S03 会再次出现（真实的
tokenizer 也是这个量级），faux 用它同时决定了分块和用量估算——所以两者在测试里能对上。

---

## 2. 本次做了什么

### 2.1 文件映射

| 上游 | ppi | 说明 |
|---|---|---|
| `ai/src/utils/event-stream.ts` | `braid_ai/event_stream.py` | `EventStream[T, R]` + `AssistantMessageEventStream` |
| `ai/src/types.ts:821`（事件联合） | `braid_ai/types.py` 末尾 12 个事件类 | 判别量用 `ClassVar`，与 S01 一致 |
| `ai/src/types.ts`（`TranscriptContext`/`StreamOptions`/`Model`） | `braid_ai/types.py` | 只取 Provider 签名真正用到的字段 |
| `ai/src/providers/faux.ts` | `braid_ai/providers/faux.py` | 去掉 deferred 与多模型目录，保留脚本队列与播放器 |
| `AbortSignal` | `braid_ai/cancel.py` | `CancelToken`：一次性、幂等、带 reason |
| `Date.now()` / `performance.now()` | `braid_ai/utils/clock.py` | `Clock` 协议 + `SystemClock` + `FakeClock` |
| — | `fixtures/events/text_basic.json` | 纯文本流的 event golden |
| — | `packages/braid-ai/tests/test_event_stream.py`（17 例）/ `test_faux.py`（23 例） | 契约 + 失败路径 |
| — | `examples/s02_stream.py` | 离线演示 + golden 对拍 |

### 2.2 六个关键决策

**① `push()` 保持同步：不模仿 `asyncio.Queue`，自己维护等待者队列。**

最省事的写法是 `queue: asyncio.Queue` + `queue.put_nowait(event)`，然后 `end()` 时
`put_nowait(None)` 当哨兵。问题是哨兵只唤醒**一个**消费者，第二个消费者永久挂起；
用"每个消费者一个哨兵"又需要知道消费者数量。所以这里直接照着上游的两条队列写：

```python
def push(self, event):                 # 非 async：生产者永远不等待消费者
    if self._done: return
    if self._is_complete(event):
        self._done = True
        self._resolve_result(self._extract_result(event))
    self._deliver(event)               # 给最老的等待者置值，否则入缓冲

def end(self, result=None):
    ...
    while self._waiters:               # 全部唤醒，不是只唤一个
        waiter = self._waiters.popleft()
        if not waiter.done(): waiter.set_result(_END)
```

`_deliver` 还会跳过 `waiter.done()` 的等待者：消费者被 cancel 后 future 处于已取消
状态，`set_result` 会抛 `InvalidStateError`。跳过而不是删除，是为了让"取消中的消费者"
不阻塞后面的消费者。

**② `result()` 只能解析一次，且"关闭但无结果"要大声失败。**

`done` 事件与 `end(result)` 都会解析结果，顺序不定；重复 `set_result` 会抛异常，
所以统一走 `_resolve_result`（幂等）。另一半更重要：上游在没有结果时返回一个**永不
resolve** 的 Promise。TS 里那是一个"泄漏的 Promise"，Python 里那是**测试死锁**——
`await stream.result()` 会一直等下去，CI 只显示超时。这里改成抛
`StreamEndedWithoutResult`（PARITY P-08）。

**③ `partial` 每次 emit 前深拷贝。**

上游是 `{...partial}`：浅拷贝共享 `content` 数组，且内容块对象被原地累加。结果是
**先前发出的事件里的 partial 会随着流推进而变化**——订阅者回头读第一个 `text_delta`
时，看到的可能是全文。Python 侧改成 `copy.deepcopy(partial)`，让每个事件拿到真正的
快照（PARITY P-11）。代价是 O(n²) 的拷贝量；S03 若在长回复上成为瓶颈，正确解法是
"不可变内容块 + 结构共享"，而不是退回浅拷贝。

**④ 计时用注入的整数毫秒时钟，不在下游再舍入。**

`Clock` 只有 `now_ms()` 与 `monotonic_ms()`，都返回 `int`。好处是 `duration_ms` 不需要
`Math.round` 那一层，也不存在"两处舍入规则不一致"的问题。`FakeClock` 让计时测试不再
依赖 `sleep(20)`——那种断言的失败率在 CI 上高得离谱。

**⑤ 生产者是后台任务：必须持引用、必须兜底关闭。**

`stream()` 里 `asyncio.create_task(...)`，任务句柄存在 `self._background`，结束即移除
（`add_done_callback`）。两处兜底：

```python
except Exception as exc:       # 只捕 Exception：CancelledError 是 BaseException，让它传播
    ...                        #   → 取消不该被伪装成"上游失败"
finally:
    if not stream.closed: stream.end()   # 生产者怎么死，都要把消费者叫醒
```

注意这里**没有** `except asyncio.CancelledError: raise`：它在 Python 3.8+ 里是多余的
（`CancelledError` 继承 `BaseException`），写上去反而让读者以为"不写就会被 `Exception`
吞掉"。

`finally` 那一行是"没有幽灵挂起"的保证：无论生产者怎么死，消费者的 `async for` 都会
结束（随后 `result()` 抛 `StreamEndedWithoutResult`，而不是卡住）。

**⑥ 保留用量估算，去掉 prompt cache 模拟。**

估算让 faux 的响应"像真的"：`usage.input` 由整段 prompt 的字符数推算，`output` 由输出
文本推算。这让 S15 压缩测试能用 faux 构造"接近上下文上限"的场景，也让 S01 的
`system_message_text` 得到第二个真实调用点。缓存模拟（`cacheRead`/`cacheWrite`）需要
会话级缓存策略，属 S14，直接不做并记账（PARITY P-10）。

### 2.3 与 PLAN 草图的差异

| PLAN S02 草图 | 本次实现 | 原因 |
|---|---|---|
| `FauxProvider(*, seed=0, chunk_size=(3,5))` | 额外 `models` / `clock` / `api` / `provider` 关键字 | 时钟必须可注入（PLAN §2.3-4）；多模型与 api 改写是 S04 `Models` 注册的前置（上游 `registerFauxProvider({models})` 已有） |
| `FauxResponse` 是带 `text=`/`thinking=`/`tool_call=` 字段的类型 | `faux_message(content, ...)` + `faux_text`/`faux_thinking`/`faux_tool_call`，`FauxResponse` 是 `AssistantMessage \| 工厂` 的别名 | 块**顺序**是协议的一部分（`content_index` 由顺序决定），字段式 API 表达不了 `[thinking, text, toolCall]` 这种交错；这与上游 `fauxAssistantMessage(content, options)` 一致 |
| `EventStream.push` 返回 `None`（未明说） | 显式写明并测：非 `async`、返回 `None` | "生产者不能 await 消费者"是契约，值得一条测试固定它 |
| 事件类型未指定归属 | 放 `braid_ai/types.py` | 上游 `types.ts` 就是事件协议的家；`event_stream.py` 只依赖 types，不产生循环导入 |
| `AssistantMessageEventStream` 无时钟参数 | `clock: Clock \| None = None` | 同 ①：可复现性优先 |

### 2.4 与 Pi 的行为差异

全部记在 [PARITY.md](../../PARITY.md)（P-07…P-11），其中两条值得单独说明：

- **P-08（关闭但无结果）**：不是"偷懒"，而是把 TS 的"永久 pending"换成 Python 里
  可诊断的失败。两个运行时对"泄漏的 Promise"的可见性完全不同。
- **P-11（partial 深拷贝）**：这是**故意比上游更严格**。上游的行为在"边流边读历史
  事件"的 UI 下会产生"内容自己会变"的诡异现象；契约里写的是"副本"，那就给副本。

### 2.5 行数核算

| 文件 | 总行 | 代码行（去 docstring/注释/空行） |
|---|---:|---:|
| `braid_ai/cancel.py` | 59 | 20 |
| `braid_ai/utils/clock.py` | 77 | 30 |
| `braid_ai/event_stream.py` | 239 | 129 |
| `braid_ai/providers/faux.py` | 621 | 436 |
| `braid_ai/types.py`（S02 增量约 180 行，全文件） | 567 | 252 |
| 测试 `test_event_stream.py`（250）+ `test_faux.py`（528） | 778 | 506 |

生产代码约 745 行（含 `types.py` 的 12 个事件类），超过 PLAN §2.2 的"约 600 行"护栏。
说明两点：其一，事件类与 `Model` 是**声明**，12 个类各占 6–8 行，没有逻辑可删；其二，
`faux.py` 的 436 行里约 110 行是"消息 → 文本"的用量估算，唯一调用者是 `FauxProvider`，
拆出去只会得到两个互相 import 的文件。等 S03 的 `streaming_json` 与 faux 共享参数解析时，
真正的模块边界才会出现——那时再拆。

---

## 3. 提炼出的 Agent 知识

### 3.1 "失败是数据"在 Provider 边界上的具体形态

一条失败响应必须同时满足三个条件，否则上层没法处理：

```text
   ① 是事件          → 消费者用同一个 async for 就能看到，不需要第二个错误通道
   ② 是消息          → stopReason + errorMessage 能直接写进转录，恢复后可见
   ③ 带用量          → 失败也消耗了 token；不带用量，成本统计会漏
```

反例（很多 SDK 的默认行为）：抛 `HTTPError`，调用方 catch 后自己拼一条"抱歉，出错了"
的用户消息。这样做的后果是：转录里没有失败记录，模型下一轮还以为上一次请求不存在；
而且"失败消息"的形状是自己发明的，各种 Provider 各不相同。

### 3.2 事件顺序是公共 API，不是实现细节

S02 之后，至少有四个消费者依赖同一套顺序：TUI（S16）、JSON 模式（S13）、RPC（S17）、
测试（本切片）。这意味着：

- 事件顺序的任何调整都是**破坏性变更**，不能"只在 UI 层适配"；
- 顺序必须能被穷举断言（`fixtures/events/text_basic.json` 就是为此存在的）；
- 新增事件类型时，旧消费者必须能安全忽略（`case _` 或按需过滤），否则每次加事件都要
  改所有消费者。

### 3.3 partial 的所有权：订阅者模型决定的契约

事件流的订阅者通常做两件事：渲染（读一次就不管）和记录（存下来稍后对比）。如果 partial
是共享引用，第二类订阅者拿到的东西会"自己变"，于是：

- 回放/重放测试无法断言中间态（读到的是最终态）；
- 任何"把 partial 存进列表稍后处理"的代码都拿到同一份对象，出现经典的"列表里全是
  最后一个值"的 bug。

**规则**：跨边界的可变结构，要么复制，要么不可变。这里是复制（深拷贝），代价是 O(n²)；
不可变方案（每个 delta 生成新块）代价也是 O(n²)，但省掉拷贝，是 S03 之后的优化方向。

### 3.4 计时的归属问题：谁"看着"这次响应开始

`duration_ms` 的判定条件（时间戳是否早于流创建）回答的其实是一个产品问题：**这个耗时
该算在谁头上**。延迟结果（deferred）在另一个时间点被回取，它的耗时是"生成耗时"，
不是"回取流的耗时"；如果回取流给它记 3 毫秒，会话统计会得出"模型很快"的错误结论。

这条规则可以迁移到任何"转发/代理"场景：**计时属于真正发起请求的那一层**，中间的转发层
只搬运，不重新计时。

### 3.5 面试问题

> **"如果 Provider 直接抛异常而不是发 error 事件，会出什么问题？"**

回答要点分三层：
（1）**控制流**：异常会穿透 Agent Loop 的 `turn_end`，UI 卡在"执行中"，会话里没有
终止记录；要修就得在每一层写 try/except，漏一层就丢状态。
（2）**数据完整性**：失败消息不是转录的一部分，恢复后模型看到的是"上一轮凭空消失"，
于是重复调用工具或编造结果。
（3）**可测试性**：异常路径的测试只能断言"抛了什么"，无法断言"事件序列到此为止"；
而事件序列恰恰是 UI 与 JSON 模式共享的契约。

---

## 4. 如何验证

### 4.1 命令与真实输出

```bash
$ uv run pytest packages/braid-ai/tests/test_event_stream.py packages/braid-ai/tests/test_faux.py -q
........................................                                 [100%]
40 passed in 0.12s
```

```bash
$ make verify
uv run ruff check .              → All checks passed!
uv run ruff format --check .     → 18 files already formatted
uv run pyright                   → 0 errors, 0 warnings, 0 informations
uv run pytest -q                 → 108 passed in 0.85s
```

pyright 确实分析了新增文件（不是空跑）：

```bash
$ uv run pyright --outputjson | python3 -c "import json,sys; print(json.load(sys.stdin)['summary'])"
{'filesAnalyzed': 11, 'errorCount': 0, 'warningCount': 0, 'informationCount': 0, ...}
```

离线演示（同时是一次 golden 对拍，失败时退出码 1）：

```bash
$ uv run python examples/s02_stream.py
── 1. 纯文本流（固定 12 字符一块）──────────────────────────────────
  start          stop_reason=pending blocks=[]
  text_start     [0]
  text_delta     [0] +'The quick br'  partial='The quick br'
  text_delta     [0] +'own fox jump'  partial='The quick brown fox jump'
  text_delta     [0] +'s over the l'  partial='The quick brown fox jumps over the l'
  text_delta     [0] +'azy dog.'  partial='The quick brown fox jumps over the lazy dog.'
  text_end       [0] 'The quick brown fox jumps over the lazy dog.'
  done           reason=stop usage=2+11=13 0ms
  → result() 与 done.message 是同一条消息: 'The quick brown fox jumps over the lazy dog.'

── 2. thinking + text + toolCall（块的顺序就是 content_index 的顺序）────
  start          stop_reason=pending blocks=[]
  thinking_start [0]
  thinking_delta [0] +'先看文件'  partial='先看文件'
  thinking_end   [0] '先看文件'
  text_start     [1]
  text_delta     [1] +'读一下配置'  partial='读一下配置'
  text_end       [1] '读一下配置'
  toolcall_start [2] arguments={}
  toolcall_delta [2] +'{"path":"con'
  toolcall_delta [2] +'fig.json"}'
  toolcall_end   [2] read id=call-1 arguments={'path': 'config.json'}
  done           reason=toolUse usage=2+10=12 0ms

── 3. 在第一个 delta 之后取消（没有 text_end，也没有 done）────────────
  start          stop_reason=pending blocks=[]
  text_start     [0]
  text_delta     [0] +'abcdefghijkl'  partial='abcdefghijkl'
  error          reason=aborted message='Request was aborted'
  → 终止原因=aborted 已流出='abcdefghijkl'

── 4. 脚本耗尽（失败进流，不抛异常）──────────────────────────
  error          reason=error message='No more faux responses queued'
  → stop_reason=error error_message='No more faux responses queued'

── 5. golden 对拍 ok   fixtures/events/text_basic.json
  8 个事件，最终消息 44 字符
```

### 4.2 覆盖了什么

| 契约 | 测试 |
|---|---|
| 事件顺序（`start` → 块 → `done`）与 partial 内容 | `test_golden_text_stream_matches_fixture`（fixture 对拍） |
| `result()` 与 `done.message` 是同一条消息 | `test_result_equals_the_done_message` |
| 缓冲/后到事件不插队、`done` 后事件被丢弃 | `test_drains_buffered_events_…`、`test_keeps_order_…`、`test_push_after_end_is_a_no_op` |
| 多消费者按注册顺序分摊事件 | `test_delivers_to_waiting_consumers_in_registration_order` |
| `end()` 唤醒全部等待者 | `test_end_wakes_all_waiting_consumers`（1 秒超时，见 §4.3） |
| `result()` 未关闭时等待、无结果时抛错 | `test_result_waits_until_the_stream_ends`、`test_result_raises_when_ended_without_result` |
| `push` 非阻塞、同步 | `test_push_is_synchronous` |
| 慢消费者不丢事件（50 条） | `test_slow_consumer_does_not_drop_events` |
| 消费者被取消不影响流 | `test_cancelled_consumer_does_not_break_the_stream` |
| `duration_ms` 四条件 | 6 条 `test_*time*` / `test_*duration*` |
| 块顺序与 `content_index` | `test_thinking_then_text_keeps_block_order_and_content_index` |
| 工具参数增量与完整参数 | `test_tool_call_deltas_carry_json_and_partial_arguments_stay_empty`、`test_multiple_tool_calls_…` |
| partial 是快照 | `test_partial_is_a_snapshot_not_a_shared_reference` |
| 取消（开始前 / 首个 delta 后） | `test_abort_before_the_first_chunk_…`、`test_abort_after_the_first_delta_…` |
| 失败路径：脚本耗尽 / 工厂抛错 / 缺终态 / 显式 error+aborted | 4 个用例（显式 error/aborted 由参数化展开为 2 例） |
| 用量估算（含缓存恒 0） | `test_usage_estimate_uses_the_whole_prompt_and_output_text` |
| 模型信息改写、脚本队列语义、`stream_simple` | `test_api_provider_and_model_are_rewritten_…`、`test_set_append_and_pending_count`、`test_stream_simple_behaves_like_stream` |
| 脚本消息可重放且不泄漏 `duration_ms` | `test_scripted_message_can_be_replayed_without_leaking_duration` |

### 4.3 反向验证（确认测试不是假通过）

| 故意引入的缺陷 | 结果 |
|---|---|
| `text_delta` 的 `partial` 不做深拷贝 | `test_golden_…` 与 `test_partial_is_a_snapshot_…` 同时失败（第一个 delta 的 partial 变成了全文） |
| `end()` 只唤醒一个等待者 | `test_end_wakes_all_waiting_consumers` 在 1 秒后以 `TimeoutError` 失败 |

第二条值得单独说：修之前那条测试是"永远挂起"，跑起来只看到 pytest 卡住，误判成"慢"。
给等待加 `asyncio.wait_for(..., 1)` / `asyncio.timeout(5)` 之后，同一个缺陷变成一条
明确的失败——**测试也要为"失败得好读"设计**。

### 4.4 尚未覆盖 / 已知限制

- **没有和真实 TS 输出对拍**：golden 是照 `faux.ts` 的行为手写并核对的，不是 Pi 跑出来的
  trace。等 S13 有 `--mode json` 之后可以用 `tools/parity/` 生成真 trace 复核（PLAN §6.3）。
- **`toolcall_delta` 期间 `partial.arguments` 恒为 `{}`**：S02 不做 streaming JSON 解析
  （PLAN 明确留给 S03）。因此"参数快照逐步增长"这条上游行为，本切片无法断言。
- **`FauxProvider` 不支持 `tokensPerSecond` 节流与多轮脚本的时间间隔**：取消测试靠
  `await asyncio.sleep(0)` 提供的协作点，而不是真实延迟。真需要"慢流"时（S13 的 SIGINT
  测试）再加。
- **`Model` 只是 Provider 签名需要的最小子集**：`inputLimits`/`samplingParams`/
  `thinkingLevelMap`/`compat` 都留给 S04，届时可能要把 `Model` 拆成"目录项 + 传输配置"。
- **深拷贝的性能没有基线**：单条消息 1 万字符、200 个 delta 时，O(n²) 拷贝约 200 MB 内存
  流量（估算，未实测）。S03 真实流上线前应补一条基准。

---

## 5. 设计追问：为什么是"单生产者、多消费者"的异步事件流

> 2026-10-26 追加，纯文档，无代码改动。证据都在上游
> `pi/packages/ai/src/utils/event-stream.ts`、`pi/packages/ai/test/event-stream.test.ts`
> 和本切片的 `test_event_stream.py` 里。
>
> 本节只讲"为什么需要这个形状"；每个方法怎么实现、有哪些陷阱，
> 见 [004 — EventStream 逐方法拆解](./004-event-stream-design.md)。

### 5.1 先拆一个说法：它不是消息总线，是"一次响应的句柄"

`EventStream` 对外只有两个面，**同一个对象**上：

```text
        ┌─────────────────────── EventStream ───────────────────────┐
        │                                                           │
push() ─┤  过程面：AsyncIterable[T]       结论面：result() -> R      ├─ end(result?)
  同步  │  async for 拿增量                await 拿终值               │
        │                                                           │
        └───────────────────────────────────────────────────────────┘

  两个面回答两个不同问题：
    "现在到哪儿了？"（渲染、日志、RPC 推送）
    "最后是什么？"  （转录落盘、返回值、上报）
```

如果它只是 `AsyncIterator`，每个只想拿终值的调用方都得写"排空 + 记住最后一条"
的样板；如果它只是 `Future`，UI 就拿不到增量（首 token 时延 = 全程时延）。
两个面放在一起，是因为它们描述的是**同一次响应**，共享同一份"是否结束"的状态。

### 5.2 为什么必须是"流"：三个更简单的方案各自死在哪

| 方案 | 什么时候够用 | 在 Agent Harness 里死在哪 |
|---|---|---|
| `async def stream() -> Message`（直接返回终值） | 批处理、离线脚本 | 首 token 时延 = 全程时延；工具参数无法边到边显示；"正在生成"没有任何可观测状态；取消只能表现为"没有返回值" |
| 回调 `on_delta / on_done / on_error` | 单消费者、生产者驱动的内部逻辑 | ① 加一种事件就要改所有实现（或退化成 `except: pass` 的大杂烩）；② 慢回调**反向阻塞生产者**，想不阻塞就得自己加缓冲——那就是在重写 EventStream；③ "我不再关心了"无法表达，只能靠外挂 cancel；④ 事件顺序难穷举断言 |
| `asyncio.Queue` + `None` 哨兵 | 单消费者、无终值 | ① 哨兵只唤醒**一个**等待者；② 队列没有"终值"概念，得再挂一个 `Future`，于是又要处理"结果只解析一次"和"关闭但无结果"；③ 哨兵与真实事件（`None`/`0`）要靠约定区分 |

注意第三种不是"更差的 EventStream"，它其实就是 EventStream——只是把
"事件队列 + 等待者队列 + 一次性终值 + 关闭标志"这四样东西用隐式约定拼起来。
上游把这四样显式写出来（135 行），换来的是每条约定都能被单独测试。

而 `AgentEventSink`（`agent-loop.ts:35`）说明这个仓库并不教条：**内部的、单消费者的、
生产者驱动的场景照样用回调**（工具执行进度就是回调）；只有跨层、消费者驱动的边界才用流。

### 5.3 为什么是"单生产者"：三层含义，缺一层就会出问题

**① `push()` 同步 —— 背压方向必须是"消费者等生产者"。**

`push()` 不是 `async def`，内部没有 `await`。这不是风格问题：如果生产者 `await`
消费者，一个不读事件的 UI 就会把网络流拖住，socket 缓冲区填满，最终 Provider 超时。
让 push 同步，生产者的节奏就只由网络决定，消费者的节奏只由渲染决定，两者之间隔着
一个缓冲区。

**② 唯一写入端 —— 不需要锁，也不存在"顺序仲裁"。**

`push()` 里没有 `await`，所以在单线程事件循环里，**每一次 push 都是原子的**：
两个协程交替 push，得到的一定是"A 的整条事件、B 的整条事件"的某种交错，绝不会
出现半条事件。这解释了看起来矛盾的一点：S05 的并行工具执行会让多个 task 同时
`emit`（`agent-loop.ts:656` 的 `Promise.all`），但那仍然是"单生产者"——因为
**逻辑上的写入端只有一个**（同一个 sink、同一条流），并发只发生在"调用 push 之前"。

真正的反例是**两个独立的响应写同一条流**：两套 `start/text_*/done` 会交织，
先到的 `done` 把 `_done` 置真，另一条流剩下的事件被静默丢弃（`push` 的
`if self._done: return`）。这不是 bug，是契约：**一条流只表达一次响应**。
所以"单生产者"不是限制，而是把一个本来无法定义的行为（两条响应交织算谁的）
排除在类型之外。

**③ 生命周期归属唯一 —— 谁 push，谁 `end()`。**

上游每个 Provider 适配器都是"`createAssistantMessageEventStream()` → 起一个后台
任务 → 在 `.then()/finally` 里 `end()`"；`agentLoop` 同理（`agent-loop.ts:57-69`）。
写入端唯一 ⇔ 关闭点唯一，于是"流一定会关闭"可以被静态地看出来，而不是靠"所有人
都记得关"。Python 侧把这条写成了 `finally: if not stream.closed: stream.end()`
（见 §2.2-⑤），理由相同。

### 5.4 为什么是"多消费者"：要的是"任意数量等待者"，不是广播

这一条最容易被误读，先把语义钉死：

```text
   上游 test/event-stream.test.ts:45
   "delivers events to waiting consumers in registration order"

   两个迭代器先登记等待，然后 push(1), push(2)
        → 第一个拿到 1，第二个拿到 2
        → 是"分摊"，不是"每人一份"
```

所以"多消费者"的准确含义是：**这个类不假设只有一个消费者，也不阻止第二个出现；
出现时按 FIFO 分摊，不复制。** 它解决的是三个具体问题，而不是"fan-out 功能"：

| 场景 | 如果只允许一个等待者会怎样 |
|---|---|
| 两个 `async for` 同时迭代（重复订阅、误用、测试） | 第二个要么抛异常，要么覆盖第一个的等待位；前者让"多看一眼"变成崩溃，后者让第一个永久挂起 |
| 消费者被取消（`CancelledError` / TS 里 `break` 掉迭代） | 等待位被一个已死的 future 占着，后续事件全被它吞掉（上游第 79 行的 `resolve` 就留在队列里没人管）。Python 侧 `_deliver` 跳过 `waiter.done()` 的等待者，正是为此 |
| `end()` 必须让所有人退出 | 单槽位只能唤醒一个，其余永久 pending。上游第 66 行 `while (this.waiting.length > 0)` 是显式的设计声明 |

那 `result()` 算不算第二个消费者？**算，但它不走等待者队列**——它是一条独立的一次性
Promise/Event（`finalResultPromise` / `_settled` + `_has_result`）。这正是关键设计：
**"等结果"不能消费事件**，否则一个只想拿终值的调用方会把 UI 的事件偷走。
于是同一个流上可以同时存在"读增量的"和"等结论的"，互不干扰。

**真正的广播在哪？在上一层，不在这个类里。**

```text
  Provider 流（1 个生产者）──► Agent Loop（唯一的消费者）
                                   │  重新发一条更粗粒度的 AgentEvent 流
                                   ▼
                            AgentEvent 流（1 个生产者）
                                   │
                    ┌──────────────┼──────────────┐
                    ▼              ▼              ▼
                  TUI          JSON 模式       会话落盘      ← 由 emit sink 扇出
```

每层都"一个流、一个主消费者"，扇出发生在叶子上的回调（`emit`）。这样每层的协议
可以不同粒度（`AssistantMessageEvent` vs `AgentEvent`），每种顺序保证只需在自己的
层里断言。

需要"多订阅者 + 断线重连 + 补历史"时，pi 没有把 `EventStream` 改造成广播，而是
另起了一套抽象：`durable/src/harness/events.ts:114` 的 `AgentEventStream`
（`snapshot` + `start(listener)` + `closed`，溢出时用快照替换未投递批次）。
理由很直接：广播必须回答"慢订阅者怎么办"——丢弃？无限缓冲？从哪补？每个答案都是
一套策略和一份存储，塞进 135 行的原语里，它就不再是原语。

### 5.5 设计思路归纳：三条不变量 + 两个终止维度

| 不变量 | 由什么保证 | 违反后的症状 |
|---|---|---|
| **顺序**：事件顺序 = push 调用顺序 | 单写入端 + 两条 FIFO 队列（上游 `FifoQueue` 双栈实现，`dequeue` 摊还 O(1)） | UI 出现"先有后无"的文本、`contentIndex` 错位 |
| **终态唯一**：结果只解析一次 | `_resolve_result` 幂等 + `done` 事件与 `end(result)` 共用同一入口 | 重复 `set_result` 抛 `InvalidStateError`；或两次结果不一致 |
| **不幽灵挂起**：消费者一定会退出 | `end()` 唤醒全部等待者 + 关闭后 `push` 是 no-op + 生产者 `finally` 兜底 | CI 只报超时；UI 永远停在"生成中" |

而 `done`（语义终止，结果可解析）与"关闭"（迭代终止）必须分开，是因为
**"只关闭、不给结果"是合法状态**：取消、转发、上游崩溃都会走到这里。合并成一个
标志，就得在 `result()` 里用 `None` 表示"没有结果"，而 `R` 本身可能是 `None`。

```text
    push(done, msg)              end(result?)
         │                            │
         ▼                            ▼
    ─────●────────────────────────────●─────►
     结果确定                     没有更多事件
     result() 可解析               async for 退出
```

### 5.6 代价：什么情况下不该用它

1. **无界缓冲**。消费者不读，内存就无上限增长。选"不丢事件"而不是"有界背压"，
   是因为丢一个 `delta` 会让转录与 UI 永久不一致，而"慢"只是慢。真要背压，
   得先定义"哪类事件可以合并"（`text_delta` 可以，`done` 不行），那是另一种设计。
2. **没有流控信号**。`push()` 同步返回 `None`，生产者无法知道消费者落后多少。
3. **同 loop 假设**。`asyncio.Future` / `asyncio.Event` 都绑定当前事件循环，
   **不能跨线程 push**；跨线程需要 `loop.call_soon_threadsafe`，本类不做。
4. **多迭代器会互相偷事件**。这是"分摊"语义的必然结果；需要广播请在上层做。
5. **不适合"多订阅者 + 回放"**。见 §5.4 末尾：那是 `watchEvents` 的职责。

一句话总结设计意图：**`EventStream` 把"一次响应的生命周期"封装成一个可以
"边看边等结论"的对象；单生产者消除并发写入的不确定性，多等待者消除"消费者迟到
或早退"的不确定性，同步 push 消除"消费者反向拖死生产者"的不确定性。**

### 5.7 这些性质分别由哪条测试钉住

| 性质 | 上游 | ppi |
|---|---|---|
| 顺序 + 完成后丢弃 | `test/event-stream.test.ts:7` | `test_event_stream.py:43`、`:131` |
| 边排空边到达仍有序 | `:26` | `:55` |
| 等待者按登记顺序分摊 | `:45` | `:71` |
| `end()` 唤醒全部等待者 | `:80` | `:85` |
| `end()` 后仍可排空缓冲 | `:62` | `:102` |
| `push()` 同步、慢消费者不丢事件 | 无（TS 无法直接断言） | `:139`、`:148` |
| 取消中的消费者不破坏流 | 无（上游会吞一条事件） | `:168` |

```bash
$ uv run pytest packages/braid-ai/tests/test_event_stream.py -q
.................                                                        [100%]
17 passed in 0.04s
```

---

## 6. 下一步

1. **S03 OpenAI-compatible Provider**：复用本切片的 `AssistantMessageEventStream`，
   新增 SSE 解析与 `streaming_json`。届时把 `toolcall_delta` 的 partial 参数补上，
   并删掉本切片"参数恒为 `{}`"的限制说明。
2. `StreamOptions` 在 S03/S04 会扩展（`temperature`/`max_tokens`/`headers`/`api_key`）。
   扩展时注意：**只有 `signal` 影响控制流**，其余字段都只是请求参数，不要混进取消判断。
3. S04 的 `Models` 需要 `FauxProvider` 满足 `Provider` 协议（`id` + `stream`/`stream_simple`）。
   当前 `FauxProvider` 已有 `api`/`provider`/`models`，但还没有统一的 `id`——到那时再定，
   避免现在猜一个 S04 会推翻的形状。
