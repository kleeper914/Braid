# 004 — `EventStream` 逐方法拆解：一个 135 行的原语如何定义"一次响应"

> 性质：**专题文档**（纯文档，无代码改动），不是新的功能切片。
> 对应实现：`packages/braid-ai/src/braid_ai/event_stream.py:58-195`
> 上游实现：`pi/packages/ai/src/utils/event-stream.ts:26-89`
> 关联阅读：[003 §1.2](./003-event-stream-faux.md)（结构图）、[003 §5](./003-event-stream-faux.md)（设计动机）。
> 本文回答"每个方法怎么写、为什么这么写"；003 §5 回答"为什么需要这个类"。

---

## 0. 一句话定义与方法索引

`EventStream[T, R]` 是**一次响应的句柄**：同一次响应同时提供"过程"（`T` 事件流）
和"结论"（`R` 终值）两个面，并且保证"事件顺序 = 生产顺序、终值只解析一次、
消费者一定退出"。

| 方法 | 调用方 | 一句话职责 | 失败模式 |
|---|---|---|---|
| `__init__` | 生产者 | 存两个策略函数，建两条队列 + 一个终值槽 | 策略函数非纯函数 → 生产者侧异常 |
| `closed`（属性） | 生产者 | 读 `_done`，用于 `finally` 兜底 | 被误读成"消费者读完了" |
| `push` | 生产者 | **同步**投递一个事件，必要时解析终值 | 关闭后静默丢弃；策略抛异常则事件丢失 |
| `end` | 生产者 | 关闭流，可选附带终值，唤醒全部等待者 | 只关不给 → `result()` 抛 `StreamEndedWithoutResult` |
| `__aiter__` | `async for` | 返回自身（共享同一个迭代状态） | 两次迭代分摊事件（不是各自一份） |
| `__anext__` | 消费者 | 取下一个：缓冲 → 判断关闭 → 登记等待者 | 取消后若不注销，队列增长 |
| `result` | 任意 | 等终值；终值定稿前挂起，无结果时大声失败 | 生产者既不推终态事件也不 `end()` → 挂起（合法的"还没结束"） |
| `_deliver` | `push` | 交给最老的**活着**的等待者，否则入缓冲 | 死 future 必须跳过，否则 `InvalidStateError` |
| `_resolve_result` | `push` / `end` | 幂等写入终值槽，并宣布终值定稿 | 后者覆盖前者（已挡住：只认第一次） |
| `_wake_waiters` | `end` / `push` 的终态分支 | 给全部挂起的消费者放哨兵 | 少了它，终态事件之后的等待者永久挂起 |
| `_discard_waiter` | `__anext__` 的取消分支 | 把已取消的等待者从队列摘掉 | `deque.remove` 找不到会抛（已 suppress） |

---

## 1. 类的形状：两个类型参数 + 两个策略函数

### 1.1 为什么需要第二个类型参数 `R`

事件类型 `T` 和终值类型 `R` **不是同一个东西**，而且在两个真实调用点上都能看出差异：

| 场景 | `T`（过程） | `R`（结论） |
|---|---|---|
| 一次 Provider 响应 | `AssistantMessageEvent`（12 种） | `AssistantMessage` |
| 一次 Agent 循环 | `AgentEvent`（10 种，`types.ts:518-532`） | `list[AgentMessage]` |

如果只有 `T`，有三种做法，都有代价：

1. **终值从最后一个事件里取** —— 每个调用方都要知道"哪个事件是终止事件、字段叫什么"。
   这本来就是 `is_complete` / `extract_result` 已经编码的知识，不该让消费者重复一遍。
2. **终值用 `Any`** —— 丢掉 `result()` 的类型，与 `pyright strict` 的取舍冲突。
3. **不提供终值，只留事件** —— 于是每个只想拿结果的调用方都要写"排空 + 记住最后一条"。

`R` 还允许"终值类型比事件类型更窄"：`EventStream[AgentEvent, list[AgentMessage]]`
里只有 `agent_end` 携带 `messages`，中间事件不携带，`R` 把这个事实放进类型里。

### 1.2 为什么 `is_complete` / `extract_result` 是构造参数

```python
def __init__(self, is_complete: Callable[[T], bool], extract_result: Callable[[T], R]) -> None:
```

这是**策略注入**，不是抽象方法。三条理由：

- **组合优于继承**：新增一种**协议**不需要新增子类，只要传两个函数。上游用同一个选择
  （`event-stream.ts:35-41`），于是 135 行同时支撑了 Provider 事件和 Agent 事件两种协议。
  （`AssistantMessageEventStream` 是子类，但它加的是**计时**，不是协议。）
- **可单测**：两个函数是纯函数，可以脱离流单独验证边界（比如"终态事件是否被
  `extract_result` 正确映射"）。
- **代价**：终态判定是运行时的，类型系统无法保证"每种事件都被覆盖"。缓解手段是
  在子类里写死一对模块级私有函数（`_is_terminal` / `_extract_final_message`，
  `event_stream.py:215-224`），让错误映射只可能出现在一处。

**隐含契约**（文档里没写、但必须遵守）：

- 两个函数在 `push()` 的调用栈里执行 → 必须快、**不能 `await`**（一旦 await，同步
  投递的保证就没了）；
- 必须无副作用、不修改事件对象（`extract_result` 返回的是引用，后续会被 `result()`
  的每个调用方共享）；
- `extract_result` 只会在 `is_complete(event)` 为真的分支里被调用，所以它可以假定
  事件形状（子类里直接 `raise TypeError` 兜底）。

### 1.3 都做成泛型了，为什么还继承一个子类

`AssistantMessageEventStream` 只做两件事：把 `is_complete`/`extract_result` 固定成
"12 种事件里的 `done`/`error`"，以及在 `push`/`end` 里加计时钩子。

继承在这里合理，是因为子类**只需要改两个钩子、且需要读 `_done`**：换成组合就要
把 `push`/`end`/`closed` 全部转发一遍，或者开放一个 hook 列表。反过来说，如果将来
出现第三个、第四个变体，就该把"计时"抽成回调参数，而不是继续加深继承树。

### 1.4 五个字段的分工

| 字段 | 类型 | 含义 | 谁能改 |
|---|---|---|---|
| `_events` | `deque[T]` | 已生产、尚未交付的事件 | `push`（入队）、`__anext__`（出队） |
| `_waiters` | `deque[Future[T \| object]]` | 挂起在 `__anext__` 上的消费者，FIFO | `__anext__`（登记/注销）、`_deliver`、`_wake_waiters` |
| `_done` | `bool` | 不再接受新事件（语义终止**或**显式关闭） | `push`、`end` |
| `_result` / `_has_result` | `R \| None` + `bool` | 终值槽 + 是否已解析 | `_resolve_result` |
| `_settled` | `asyncio.Event` | **终值通道**的唤醒器，与事件通道无关 | `_resolve_result`、`end` |

前四个字段和上游一一对应（上游把 `_result`/`_has_result` 合成一个 Promise），
第五个字段是 Python 侧新增的：TS 的 `result()` 可以直接返回一个 Promise，
Python 里要"多个 `await result()` 同时挂起"，就得有一个可广播的唤醒器。

**关键：`_done` 服务迭代，`_settled` 服务 `result()`，两条通道分开置真，但由同一批动作驱动。**

```text
   push(终态事件) ──┬──► _done = True ──────────────────────────► __anext__ 退出
                    ├──► _resolve_result() ──► _settled.set() ──► result() 返回终值
                    └──► _wake_waiters() ───────────────────────► 其余等待者收到哨兵

   end(result) ─────┬──► _resolve_result() ──► _settled.set() ──► result() 返回终值
                    └──► _wake_waiters() ───────────────────────► 全部等待者收到哨兵

   end()（无结果） ─┬──► _settled.set() ─────────────────────────► result() 抛 StreamEndedWithoutResult
                    └──► _wake_waiters() ────────────────────────► 全部等待者收到哨兵
```

**`_settled` 的语义是"终值已定稿"**，两种定稿方式（有结果、确定没有结果）都要置真。
名字里带 `closed` 会误导：`end()` 之前终值就可能已定稿，而 `end()` 本身不一定带结果。

---

## 2. 状态机：四个状态、一张转移表

```text
  S0 OPEN          done=F  buffer=任意  result=F
  S1 SEALED        done=T  buffer≠∅      result=T/F     ← 还能迭代，但不再收新事件
  S2 DRAINED_OK    done=T  buffer=∅      result=T
  S3 DRAINED_EMPTY done=T  buffer=∅      result=F       ← "关闭但没结果"
```

| 起点 | 触发 | 终点 | 副作用 |
|---|---|---|---|
| S0 | `push` 非终态，有活等待者 | S0 | 直接交付，不入缓冲 |
| S0 | `push` 非终态，无活等待者 | S0 | 入 `_events` |
| S0 | `push` 终态 | S1/S2 | `_done=T` → 解析终值 → 投递该事件 → 给其余等待者放哨兵 |
| S0 | `end(r)` | S1/S2 | `_done=T` → 解析 `r` → `_settled` → 唤醒全部 |
| S0 | `end()` | S1/S3 | `_done=T` → `_settled` → 唤醒全部 |
| S1 | `__anext__` 且缓冲非空 | S1/S2 | 出队并返回 |
| S1/S2/S3 | `__anext__` 且缓冲空 | 不变 | 抛 `StopAsyncIteration` |
| S1/S2/S3 | `push` | 不变 | 静默丢弃 |
| S2 | `result()` | — | 立即返回 `_result` |
| S3 | `result()` | — | 抛 `StreamEndedWithoutResult` |

两个容易被忽略的结论：

- **S1 是一个真实存在的状态**：`end()` 之后 `closed` 已经是 `True`，但缓冲里还有
  事件没被读走。所以"已关闭"≠"已读完"，`closed` 不能用来判断消费进度。
- **`end()` 在成功路径上不是必需的**：终态事件同时完成"语义终止"和"终值定稿"，
  所以只 `push(终态事件)` 也能让 `async for` 退出、让已挂起的 `result()` 返回。
  `end()` 真正不可替代的场景是"没有终态事件"：取消、崩溃、上游超时。

---

## 3. 逐方法拆解

### 3.1 `__init__`（`event_stream.py:75-91`）

```python
def __init__(self, is_complete, extract_result) -> None:
    self._is_complete = is_complete
    self._extract_result = extract_result
    self._events: deque[T] = deque()
    self._waiters: deque[asyncio.Future[T | object]] = deque()
    self._done = False
    self._result: R | None = None
    self._has_result = False
    self._settled = asyncio.Event()
```

**为什么是 `deque` 而不是 `list`**：两端都要 O(1)。`_events` 只在一端进、一端出；
`_waiters` 既要 FIFO 出队，又要在取消时**按值删除**（`deque.remove` 是 O(n)，但取消
是异常路径，可以接受）。用 `list` 的话 `pop(0)` 是 O(n)，而 delta 事件的量级是每次
响应几百到几千条。

**为什么 `_result` 要配一个 `_has_result`，而不是用哨兵**：`R` 可能是任何类型，
哨兵要么污染类型（`R | object`），要么需要在每个读点 `cast`。一个布尔标志最简单，
也让"结果就是 `None`"和"还没有结果"在存储层可区分——虽然在 `end()` 的 API 上仍不
可区分（见 L-01）。

**为什么 `asyncio.Event()` 可以在同步 `__init__` 里创建**：Python 3.10 起
`asyncio.Event` 不再在构造时绑定事件循环，`_get_loop()` 是第一次 `await wait()` 时
惰性调用的。所以"在生产者线程/同步代码里创建、在消费者协程里等待"是安全的。
代价是它**绑定到第一次等待它的那个 loop**：跨线程、跨 loop 使用会在 `wait()` 时抛
`RuntimeError`（见 L-04）。

**为什么不用 `asyncio.Queue`**：`Queue` 的 `put_nowait` 看起来正好，但 `Queue` 没有
"终值"概念，也没有"关闭"概念——你得自己加哨兵、加 Future、加幂等解析，最后得到的是
一个用约定拼起来的 EventStream，而且哨兵只能唤醒一个消费者（003 §2.2-①）。

### 3.2 `closed`（`event_stream.py:86-89`）

```python
@property
def closed(self) -> bool:
    return self._done
```

**职责**：给生产者一个幂等的关闭判据，标准用法是

```python
finally:
    if not stream.closed:
        stream.end()
```

**为什么暴露它**：生产者的退出路径有三条（正常、异常、取消），每条都要关闭流；
不提供 `closed`，就得让每个生产者自己维护一个布尔，或者在 `end()` 上做"重复调用
无害"的隐式约定（`end()` 确实是幂等的，但"我现在该不该 end"是另一个问题）。

**陷阱**：`closed` 只表示"不再接受新事件"，不表示"消费者读完了"（S1 状态）。
把它当后者用，会在 `end()` 之后误判"没有事件可读了"，从而漏掉缓冲里的事件。

### 3.3 `push`（`event_stream.py:98-115`）

```python
def push(self, event: T) -> None:
    if self._done:
        return
    if self._is_complete(event):
        self._done = True
        self._resolve_result(self._extract_result(event))
    self._deliver(event)
    if self._done:
        self._wake_waiters()
```

五步，顺序都有理由：

1. **`if self._done: return`** —— 关闭后静默丢弃。为什么不是抛异常？因为"迟到的事件"
   在真实路径上很常见（取消后网络回调仍然到达、并行任务的上报晚于终态事件），
   抛异常会逼每个生产者写 `try/except`，而这类事件本来就没有语义。上游同样如此
   （`event-stream.ts:44`），回归用例是上游 issue #9055。
2. **先判终态、再投递**：`_done` 必须在投递**之前**置真，否则在投递过程中（比如
   消费者被同步唤醒的极端实现里）还能再 push 一条，终态就不唯一了。
3. **解析终值**：`_resolve_result` 幂等，`done` 事件与 `end(result)` 谁先到谁生效。
4. **投递**：`_deliver` **不检查 `_done`**，所以终态事件本身仍然会交给消费者——
   这是"消费者要能看到 `done`"的前提。
5. **给其余等待者放哨兵**：终态事件只交给一个消费者，而 `_done` 一旦为真，`push`
   就是空操作。剩下那些已经挂起的消费者再也等不到事件，只能靠哨兵退出——
   少了这一步，`async for` 会永久挂起。

**必须是普通函数**：`push` 不是 `async def`，内部没有 `await`。这不是风格问题：

- 若生产者 `await` 消费者，一个不读事件的 UI 会把网络流拖死（socket 缓冲填满 →
  Provider 超时）；
- 因为无 `await`，在单线程事件循环里每次 `push` 都是**原子的**：S05 的并行工具执行
  会让多个 task 同时 `emit`，但每条事件不会被撕成两半，也不需要锁。

**陷阱**：两个策略函数抛异常时，流会停在半开状态，而且两种半开不一样——
`_is_complete` 抛异常时 `_done` 还是假（流看起来完全正常，事件却没投递）；
`_extract_result` 抛异常时 `_done` 已经置真（流关了，但没结果、没投递）。
所以这两个函数必须是纯函数；生产者侧要有兜底（faux 的做法是 `except Exception` →
推 `error` 事件）。

**对应测试**：`test_push_is_synchronous`（返回 `None`）、`test_push_after_end_is_a_no_op`、
`test_drains_buffered_events_in_order_and_ignores_events_after_completion`（推 4 只读到 3）。

### 3.4 `end`（`event_stream.py:117-124`）

```python
def end(self, result: R | None = None) -> None:
    self._done = True
    if result is not None:
        self._resolve_result(result)
    self._settled.set()      # 没有结果时也要置真，否则 result() 会挂到进程结束
    self._wake_waiters()
```

四步：

1. **无条件置 `_done`**：`end()` 是"没有更多事件"的断言，不依赖是否给结果。
2. **`if result is not None`** —— 注意这里必须是 `is not None` 而不是真值判断。
   `end([])` 是真实场景（循环在产出任何消息之前就结束），`end(0)`、`end("")` 同理；
   写成 `if result:` 会把它们当成"没给结果"，症状是 `result()` 抛
   `StreamEndedWithoutResult`，而且很难查。
3. **`_settled.set()`** —— 唤醒所有 `result()` 的等待者。`_resolve_result` 内部已经
   置过一次，这里再置一次是为了覆盖"关闭但没结果"：那种情况下终值永远不会来，
   等待者必须被放行去收到 `StreamEndedWithoutResult`。放在唤醒事件等待者之前：
   `end` 是同步函数，同一 tick 内不会交错，先后不影响可见结果；但语义上应该是
   "先宣布终值定稿，再叫消费者停"，将来若在中间插入 `await`，这个顺序就是正确性
   的一部分。
4. **唤醒全部等待者** —— 只放一个哨兵只能叫醒一个（003 §2.2-②）。`_wake_waiters`
   逐个 `set_result(_END)`，用对象身份而不是 `None` 当哨兵，避免和真实事件混淆
   （`event_stream.py:41`）。

**幂等性**：重复调用安全——`_done` 重复置真无害，`_waiters` 已空，`_settled` 重复
`set()` 无害，`_resolve_result` 有 `_has_result` 守卫。

**对应测试**：`test_end_wakes_all_waiting_consumers`（3 个等待者，外层套
`wait_for`，因为失败模式是挂起而不是报错）、`test_end_drains_buffer_and_resolves_explicit_result`、
`test_pending_result_raises_when_ended_without_result`。

### 3.5 `__aiter__` / `__anext__`（`event_stream.py:128-151`）

```python
def __aiter__(self) -> AsyncIterator[T]:
    return self

async def __anext__(self) -> T:
    if self._events:                      # ① 先排空缓冲
        return self._events.popleft()
    if self._done:                        # ② 再判断关闭
        raise StopAsyncIteration
    loop = asyncio.get_running_loop()     # ③ 登记等待者
    waiter: asyncio.Future[T | object] = loop.create_future()
    self._waiters.append(waiter)
    try:
        event = await waiter               # ④ 挂起
    except asyncio.CancelledError:
        self._discard_waiter(waiter)
        raise
    if event is _END:
        raise StopAsyncIteration
    return cast("T", event)
```

**`__aiter__` 返回 `self` 的后果**：Python 里 `aiter(stream) is stream`，不存在"独立
游标"这种东西。两个 `async for` 同时跑，会各自在 `__anext__` 里登记等待者，于是
**分摊**事件（与上游"每次 `[Symbol.asyncIterator]()` 新建一个 generator、但共享
同一对队列"的行为一致）。这也是为什么"多消费者"绝不能当广播用（003 §5.4）。

**① 为什么缓冲优先于关闭判断**：`end()` 之后缓冲可能还有事件（S1）。先判 `_done`
就会把这些事件直接丢掉。上游是同一个顺序（`event-stream.ts:74-77`），由
`test_end_drains_buffer_and_resolves_explicit_result` 钉住。

**② 检查 `_done` 与登记等待者之间不能有 `await`**：这是一个**脆弱不变量**。两者之间
若有任何挂起点，`push` 就可能正好落在缝隙里——事件被写进缓冲、消费者却已经挂起，
而 `_deliver` 只在"有人等着"时才直接交付，于是缓冲里的事件要等到下一次 `push`/`end`
才会被看见，消费者在这之前一直挂着。当前实现里 `loop.create_future()` 和
`append` 都不让出控制权，所以安全。**改这段代码时必须保留"检查与登记在同一 tick 内
完成"这个性质。**

**③ 为什么用 `loop.create_future()` 而不是 `asyncio.Future()`**：前者显式绑定当前
运行中的 loop；后者会隐式去取当前事件循环，在没有运行 loop 时依赖全局策略。
本仓库的 3.12 上实测会直接告警（`-W error::DeprecationWarning` 下抛
`DeprecationWarning: There is no current event loop`）。

**④ 取消清理**：`CancelledError` 发生时，future 已经被 Task 取消（`waiter.done()`
为真）。若不摘掉，它会留在 `_waiters` 里，只能等下一次 `push`/`end` 顺手把它弹掉；
更糟的是"反复取消 + 没有新事件"会让队列单调增长。`_discard_waiter` 用
`contextlib.suppress(ValueError)` 包住 `deque.remove`——取消与 `_deliver` 竞争时，
future 可能已经被 `_deliver` 弹走。

**陷阱：取消窗口内会丢一条事件。** 如果 `push` 已经把事件 `set_result` 给了某个
future，而那个 future 所属的 Task 在这之后、恢复之前被取消，asyncio 会丢弃这个结果
——事件消失。这是"分摊"语义 + 取消的固有代价，上游同样存在。要彻底避免只能让
`end()` 之后仍然可重放（那是另一套抽象）。

**对应测试**：`test_keeps_order_when_events_arrive_after_draining_starts`（缓冲排空后
新事件不插队）、`test_delivers_to_waiting_consumers_in_registration_order`、
`test_cancelled_consumer_does_not_break_the_stream`、`test_slow_consumer_does_not_drop_events`。

### 3.6 `result`（`event_stream.py:153-165`）

```python
async def result(self) -> R:
    await self._settled.wait()
    if not self._has_result:
        raise StreamEndedWithoutResult("流已关闭但没有最终结果")
    return cast("R", self._result)
```

**两种进入状态**：

| 进入时 | 行为 |
|---|---|
| 终值已定稿（有结果） | `Event.wait()` 立即返回，读到 `_result` |
| 终值未定稿 | 挂起在 `_settled` 上，等 `push(终态)` 或 `end()` 放行 |
| 终值已定稿但没结果 | 抛 `StreamEndedWithoutResult` |

**为什么是独立通道，而不是"消费事件直到终态"**：`result()` 若走迭代，一个只想拿
终值的调用方会把 UI 的事件偷走（这正是"分摊"语义的后果）。所以 `result()` 读的是
`_has_result`，不碰 `_events`，也不登记到 `_waiters`。

**为什么等待的是 `_settled` 而不是迭代关闭标志**：上游的 `result()` 返回
`finalResultPromise`，`push` 里的 `resolveFinalResult(...)` 一执行它就 settle，
`end()` 只是另一条触发路径。用"迭代是否关闭"当等待条件，就把 `push(终态事件)`
这条合法路径漏掉了：终值明明已经定了，等待者却还在等一个永远不会到来的 `end()`。
`_settled` 与 Promise 的 settle 语义一一对应，两条写入点（`_resolve_result` 与
`end`）都要置真。

**为什么用 `asyncio.Event` 而不是 `Future`**：`result()` 允许同时有多个等待者
（例如一个读增量的 UI 加一个只等终值的 RPC 桥），`Event` 天然广播、无值、可重复
`set()`；`Future` 只能有一个结果，且重复 `set_result` 会抛。注意这是"设计上允许"，
当前仓库里还没有 `result()` 的并发调用点。

**为什么"关闭但无结果"要抛异常**：上游返回一个永不 resolve 的 Promise。TS 里那是
"泄漏的 Promise"，浏览器/Node 的开发者工具会提示；Python 里没有这种可见性，表现为
测试超时（PARITY P-08）。抛异常是把这个失败模式变成可诊断的错误。

**对应测试**：`test_result_waits_until_the_stream_ends`（先挂起、再 `end`）、
`test_result_wakes_on_terminal_event_without_end`（先挂起、只 `push(终态)`）、
`test_pending_result_raises_when_ended_without_result`、
`test_result_raises_when_ended_without_result`、`test_assistant_result_wakes_on_done_event_without_end`
（子类的计时钩子在同一条路径上仍然生效）。

### 3.7 `_deliver`（`event_stream.py:169-176`）

```python
def _deliver(self, event: T) -> None:
    while self._waiters:
        waiter = self._waiters.popleft()
        if waiter.done():
            continue
        waiter.set_result(event)
        return
    self._events.append(event)
```

**职责**：把事件交给"最老的、还活着的"等待者；没有就入缓冲。

- **为什么循环而不是只看队首**：队首可能是一个已取消的 future。跳过它，把事件顺延
  给下一位——否则一条事件会被一个死消费者吞掉。
- **为什么只给一个**：这是"分摊"语义的实现点。要广播就得复制事件并唤醒所有人，
  那是另一套契约（003 §5.4）。
- **不检查 `_done`**：终态事件也要能被消费者看到（见 3.3）。
- **`waiter.done()` 包含三种情况**：已取消、已出结果、已抛异常。三种都不该再
  `set_result`（会抛 `InvalidStateError`），跳过是统一处理。

**一个可证明的稳态不变量**：`_events` 非空 ⇒ 没有活等待者。因为 `__anext__` 只在
缓冲为空时登记等待者，而 `_deliver` 只在没有活等待者时才入缓冲。有了它，"先看缓冲、
再挂起"就不会出现"我在等，但缓冲里其实有货"的死锁状态。

### 3.8 `_resolve_result`（`event_stream.py:178-185`）

```python
def _resolve_result(self, result: R) -> None:
    if self._has_result:
        return
    self._has_result = True
    self._result = result
    self._settled.set()
```

**幂等点**：`push(终态)` 与 `end(result)` 都可能解析终值，顺序不定（正常路径是先
`push(done)` 再 `end(message)`）。第一次生效，后来者丢弃。**不做"后者覆盖前者"**是
有意的：`end(result)` 在正常路径上只是兜底转发，它没有比终态事件更权威的信息。

**为什么置真 `_settled` 写在这里而不是调用方**：解析终值与"宣布终值可读"是同一件
事的两个面。写在唯一的写入点上，`push` 与 `end` 两条路径自动一致，新增调用点时
也不会漏。

**为什么不直接把结果塞进队列**：终值不是事件。把它当事件投递会让"只想拿结果的
调用方"必须消费事件，也会让 `T` 和 `R` 两个类型参数合并成一个。

### 3.9 `_wake_waiters`（`event_stream.py:187-192`）

```python
def _wake_waiters(self) -> None:
    while self._waiters:
        waiter = self._waiters.popleft()
        if not waiter.done():
            waiter.set_result(_END)
```

两个调用点：`end()` 与 `push()` 的终态分支。前提都是 `_done` 已经为真——此时不会
再有事件进来，留在队列里的等待者只可能永久挂起。

- **为什么终态分支也要调**：终态事件只交付给一个消费者（分摊语义），其余等待者
  拿不到它。`push` 在 `_done` 之后变成空操作，它们等的那条事件永远不会出现。
- **为什么放在 `_deliver` 之后**：顺序反过来会把终态事件推进缓冲，让已经挂起的
  消费者先收到哨兵、从而看不到 `done`——REPL 依赖这条事件收尾。
- **`waiter.done()` 守卫与 `_deliver` 同源**：已取消的 future 再 `set_result` 会抛
  `InvalidStateError`。

### 3.10 `_discard_waiter`（`event_stream.py:194-195`）

```python
def _discard_waiter(self, waiter: asyncio.Future[T | object]) -> None:
    with contextlib.suppress(ValueError):
        self._waiters.remove(waiter)
```

只在一处调用：`__anext__` 的 `CancelledError` 分支。

- **为什么不在 `_deliver` 里顺手删除所有死 future**：`_deliver` 只在需要投递时运行；
  没有新事件时，死 future 会一直留着。取消路径主动摘掉，才能保证"取消 N 次、队列
  不增长"。
- **为什么 `suppress(ValueError)`**：`deque.remove` 找不到元素时抛 `ValueError`。
  竞争窗口是真实存在的：取消发生的同一 tick 里，`_deliver` 可能已经把该 future
  弹走。这不是"理论上不会发生"，而是"发生了也不该让取消路径再抛第二个异常"。

---

## 4. 五条关键时序

### 4.1 消费者先到（等待者路径）

```text
  consumer                    stream                     producer
     │                          │                          │
     ├─ __anext__ ─────────────►│                          │
     │                    缓冲空且未关闭                    │
     │                    登记 waiter                      │
     │◄──── await（挂起）───────┤                          │
     │                          │◄──────── push(e) ────────┤
     │                          ├─ _deliver: 交给 waiter    │
     │◄──── set_result(e) ──────┤                          │
     ├─ 返回 e                  │                          │
```

### 4.2 生产者先到（缓冲路径）

```text
  producer                    stream                     consumer
     │                          │                          │
     ├─ push(e1) ──────────────►│ 无等待者 → 入缓冲          │
     ├─ push(e2) ──────────────►│ 入缓冲                    │
     │                          │◄──────── __anext__ ──────┤
     │                          ├─ 缓冲非空 → 立刻返回 e1    │
```

### 4.3 `end()` 时缓冲未排空（S1 状态）

```text
  push(1)  push(2)  end()
     │        │       │
     ▼        ▼       ▼
  ───●────────●───────●──────────────────────────►
                  closed=True，但缓冲里还有 1、2
                  async for 仍会依次吐出 1、2，然后才 StopAsyncIteration
```

**这条时序是"`closed` ≠ 读完"的由来**，也是 `__anext__` 必须"先缓冲后判断关闭"的原因。

### 4.4 消费者被取消

```text
  consumer                    stream
     │                          │
     ├─ __anext__ ─────────────►│ 登记 waiter
     │◄──── await ──────────────┤
     ├─ cancel() ──────────────►│ waiter 被取消
     ├─ CancelledError         │
     ├─ _discard_waiter ──────►│ 从 _waiters 摘掉
     └─ raise                  │
                               │
  producer ── push(e) ────────►│ 队列里没有活等待者 → 入缓冲（事件不丢）
```

### 4.5 生产者只推终态事件（不调 `end()`）

这是"`done` 是语义终止"的唯一执行路径，也是终值通道与事件通道必须同时定稿的原因。

```mermaid
sequenceDiagram
    participant R as result() 等待者
    participant S as EventStream
    participant C1 as __anext__ 等待者 A
    participant C2 as __anext__ 等待者 B
    participant P as producer

    R->>S: await _settled（挂起）
    C1->>S: 登记 waiter
    C2->>S: 登记 waiter
    P->>S: push(DoneEvent)
    Note over S: _done = True
    S->>S: _resolve_result → _settled.set()
    R-->>R: 醒来，读到终值
    S->>C1: _deliver(DoneEvent)
    S->>C2: _wake_waiters → _END
    C2-->>C2: StopAsyncIteration
```

三条性质同时成立，缺一条就有一方永久挂起：

- `result()` 醒来靠 `_settled`，不是靠"迭代关闭"；
- 终态事件本身仍然可见（先 `_deliver` 再放哨兵）；
- 其余等待者靠哨兵退出，因为 `push` 从此是空操作。

---

## 5. `AssistantMessageEventStream`：继承只覆盖三个方法

（`event_stream.py:199-234`；另加一个私有助手 `_time`）

| 方法 | 额外职责 |
|---|---|
| `__init__` | 记录 `now_ms()`（墙上时间，用于比时间戳）与 `monotonic_ms()`（单调时间，用于算耗时）；接受可注入的 `Clock` |
| `push` | `done`/`error` 事件先 `_time(message)`，再 `super().push(event)` |
| `end` | 有 `result` 时先 `_time(result)`，再 `super().end(result)` |
| `_time` | 四个条件：`_done` 为真不计、已有 `duration_ms` 不计、`timestamp` 早于流创建不计、否则写入 |

**顺序陷阱（这段代码最容易改错的地方）**：

```python
def push(self, event):
    if isinstance(event, DoneEvent):
        self._time(event.message)     # ← 必须在 super().push 之前
    super().push(event)               # ← 这里会把 _done 置真
```

`_time` 的第一条守卫是 `if self._done: return`（"流关闭后推入的消息不计时"）。
如果把 `_time` 放到 `super().push()` 之后，终态消息自己就永远拿不到 `duration_ms`
——因为 `super().push()` 已经先把 `_done` 置真了。这不是假设：`test_done_event_times_the_final_message`
会直接失败。

同样的顺序在 `end()` 里也存在：`self._time(result)` 必须在 `super().end(result)` 之前。

**为什么时间戳是"墙钟"、耗时是"单调钟"**：前者要和消息自带的 `timestamp` 比较
（同一个来源），后者要防止 NTP 校正导致负数。两个时钟都从 `Clock` 注入，
`FakeClock` 让计时测试不依赖 `sleep`（003 §2.2-④）。

---

## 6. 与上游逐方法对账

| 方法 | 上游（TS） | ppi（Python） | 差异与原因 |
|---|---|---|---|
| `__init__` | 2 个策略 + `FifoQueue`×2 + 1 个 Promise | 2 个策略 + `deque`×2 + `Event` + `_has_result` | `deque` 天然双端 O(1)；`Event` 用来广播"终值已定稿" |
| `push` | `event-stream.ts:43-58` | `:98-115` | 形状相同；Python 用 `is_complete` 回调而非内联判断，另外显式给其余等待者放哨兵 |
| `end` | `:60-70`，`result !== undefined` | `:117-124`，`result is not None` | 语义相同；`is not None` 是为了让 `end([])`/`end(0)` 有效 |
| 迭代 | `async *[Symbol.asyncIterator]()`（每次新建 generator） | `__aiter__` 返回 `self` + `__anext__` | 行为一致（都是分摊）；Python 没有"独立游标"概念 |
| `result` | 返回 `finalResultPromise`，被 `push` 的 `resolveFinalResult` 或 `end` 任一路径 settle | 等待 `_settled`，两处写入点与 TS 的 settle 对应 | 上游无结果时永久 pending；ppi 关闭无结果时抛 `StreamEndedWithoutResult`（PARITY P-08） |
| 唤醒全部 | `while (waiting.length > 0)` | `_wake_waiters` | 相同 |
| 取消清理 | 无（`break` 后 resolver 留在队列里） | `_discard_waiter` | ppi 更严格：上游会吞掉一条事件 |
| 计时 | `#startedAt` / `#startedAtMonotonic` | `_started_at` / `_started_at_monotonic` + `Clock` | 可注入时钟，测试可复现 |
| 终值存储 | Promise（天然"只解析一次"） | `_result` + `_has_result` | Python 没有"Promise 已 settle"的内建查询 |

---

## 7. 已知限制

### L-01 `end(None)` 无法表达"结果是 `None`"

`R = None` 的流（测试里 `EventStream[int, None]` 就存在）永远拿不到结果：
`end(None)` 被当成"没给结果"。当前没有这种调用需求（终值都是消息/消息列表），
但如果将来出现"无返回值的事件流"，要么用哨兵，要么把 `end` 拆成
`end()` / `end_with(result)`。

### L-02 取消窗口会丢一条事件

见 3.5 末尾。事件已 `set_result` 给某个 future，该 Task 在恢复前被取消 → 结果被
asyncio 丢弃。属于"分摊 + 取消"的固有代价。

### L-03 `result()` 返回共享对象

`_result` 是引用，多个 `result()` 调用方拿到同一个对象。与 `partial` 的深拷贝策略
（PARITY P-11）不同：终值在语义上是"已定稿的最终消息"，按只读使用；要修改请自己
复制。这条没有测试，属于文档约定。

### L-04 跨 loop / 跨线程不安全

`_settled` 是 `asyncio.Event`，`_waiters` 里的 future 绑定创建时的 loop：

- 在 A loop 创建、B loop 等待 → `RuntimeError`；
- 从其他线程 `push` → 不是线程安全的（`Event.set` 会跨线程调度回调）。
  需要跨线程时用 `loop.call_soon_threadsafe` 把 `push` 投递回原 loop。

### L-05 无界缓冲

消费者不读，`_events` 无上限增长。这是"不丢事件"的代价（003 §5.6）。要背压，得先
定义"哪类事件可以合并"（`text_delta` 可以，`done` 不行），那是另一个设计。

### L-06 `closed` 与"消费完"不同义

见 3.2 / 4.3。S1 状态的存在使这两个概念分离。

### L-07 `result()` 的开销集中在"终值未定稿"这一段

`result()` 的第一行就是 `await self._settled.wait()`。已定稿时 `Event.wait()` 立即
返回，不创建 future、不让出控制权；未定稿时挂起一个 future。所以"先 push 再取结果"
和"先取结果再 push"两种调用顺序代价相同，不需要在调用侧做判断。

生产者既不推终态事件也不 `end()` 时，`result()` 会一直挂起——那表示"请求还在跑"，
是正常状态。多消费者同时 `await result()` 会在 `_settled` 上排队，`set()` 时全部
放行。

---

## 8. 如果要自己重写一遍

**最小骨架**（去掉类型与计时，可直接对照实现读）：

```python
class Stream[T, R]:
    def __init__(self, is_done, result_of):
        self._q, self._w = deque(), deque()
        self._done, self._result, self._has = False, None, False
        self._ready = asyncio.Event()

    def push(self, e):
        if self._done: return
        if is_done(e):
            self._done = True
            self._set(result_of(e))     # 顺带 _ready.set()
        self._give(e)                   # 同步，不 await
        if self._done: self._wake()     # 终态之后不可能再有事件，等待者只能靠哨兵退出

    def end(self, r=None):
        self._done = True
        if r is not None: self._set(r)
        self._ready.set()               # 没结果也要放行，否则 result() 永不返回
        self._wake()

    def _wake(self):
        while self._w:
            f = self._w.popleft()
            if not f.done(): f.set_result(END)

    def _set(self, r):
        if self._has: return
        self._has, self._result = True, r
        self._ready.set()

    def _give(self, e):
        while self._w:
            f = self._w.popleft()
            if not f.done():
                f.set_result(e)
                return
        self._q.append(e)

    async def __anext__(self):
        if self._q: return self._q.popleft()
        if self._done: raise StopAsyncIteration
        f = asyncio.get_running_loop().create_future()
        self._w.append(f)               # 与上一行之间不能有 await
        try:
            e = await f
        except asyncio.CancelledError:
            with suppress(ValueError): self._w.remove(f)
            raise
        if e is END: raise StopAsyncIteration
        return e

    async def result(self):
        await self._ready.wait()        # 幂等：已 set 时立即返回，不让出控制权
        if not self._has: raise StreamEndedWithoutResult
        return self._result
```

**自检清单**（每条都能对应一个失败模式）：

1. `push` 是不是普通函数？内部有没有 `await`？
2. 关闭后 `push` 是否静默返回，而不是抛异常？
3. 终态事件是否**仍然**被投递给消费者，且在给其余等待者放哨兵**之前**？
4. `end()` 是否唤醒**全部**等待者？终态事件之后是否也唤醒剩余等待者？
5. `__anext__` 是否"先缓冲、后判断关闭"？
6. "检查 `_done`"与"登记等待者"之间是否**没有** `await`？
7. `_deliver` 是否跳过 `future.done()` 的等待者？
8. 终值解析是否幂等？`_has_result` 与"宣布可读"是否在同一个写入点？
9. 无结果关闭时，`result()` 是否**大声失败**而不是挂起？
10. 取消路径是否把 future 从等待队列摘掉？
11. `end()` 的判断是 `is not None` 还是真值判断？（`end([])` 会暴露它）

---

## 9. 如何验证

```bash
$ uv run pytest packages/braid-ai/tests/test_event_stream.py -q
.....................                                                    [100%]
21 passed in 0.22s
```

方法 → 测试映射（名称指 `packages/braid-ai/tests/test_event_stream.py` 里的用例）：

| 方法 | 覆盖测试 |
|---|---|
| `push` | `test_push_is_synchronous`、`test_push_after_end_is_a_no_op`、`test_drains_buffered_events_in_order_and_ignores_events_after_completion`、`test_terminal_event_wakes_remaining_consumers_without_end` |
| `end` | `test_end_wakes_all_waiting_consumers`、`test_end_drains_buffer_and_resolves_explicit_result`、`test_pending_result_raises_when_ended_without_result` |
| `__anext__` | `test_keeps_order_when_events_arrive_after_draining_starts`、`test_delivers_to_waiting_consumers_in_registration_order`、`test_cancelled_consumer_does_not_break_the_stream`、`test_slow_consumer_does_not_drop_events` |
| `result` | `test_result_waits_until_the_stream_ends`、`test_result_wakes_on_terminal_event_without_end`、`test_result_raises_when_ended_without_result` |
| `_resolve_result` | `test_drains_buffered_events_in_order_and_ignores_events_after_completion`（推 `3` 与 `end` 只解析一次）、`test_end_drains_buffer_and_resolves_explicit_result` |
| `_wake_waiters` | `test_end_wakes_all_waiting_consumers`、`test_terminal_event_wakes_remaining_consumers_without_end` |
| `AssistantMessageEventStream._time` | `test_done_event_times_the_final_message`、`test_error_event_times_the_final_message`、`test_end_with_result_times_it`、`test_existing_duration_is_kept_so_forwarding_does_not_retime`、`test_message_started_before_the_stream_is_left_untimed`、`test_message_pushed_after_completion_is_not_timed`、`test_assistant_result_wakes_on_done_event_without_end` |

真实端点上的同一条路径由 `packages/braid-ai/tests/test_event_stream_live.py` 覆盖
（两个用例各发一次请求，见该文件头部说明）。

**未覆盖**：

- 跨 loop / 跨线程（L-04，属误用，不打算支持）；
- 背压与内存上限（L-05，未实现）；
- 两个 `async for` 同时迭代（§3.5 有说明，测试只用 `anext` 覆盖了两个等待者，
  没有覆盖两个完整 `async for` 循环）。
