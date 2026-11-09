# 011 — 会话树与持久化：让"对话历史"成为一棵可以随时折返的树（S09）

> 对应 PLAN.md：**S09 会话树与持久化**
> 上游基线：Pi 1.4.0（见 [source-baseline.md](./source-baseline.md)）
> 本次范围：`braid_coding_agent/session/entries.py`、`session/projection.py`、`session/manager.py`、
> `braid_ai/wire.py`（4 个公共辅助）、`fixtures/sessions/basic.jsonl`、`examples/s09_session.py`、
> 三份离线测试 + 一份实测测试、PARITY P-32 至 P-37

---

## 0. 这次改动换来了什么

S08 之前，`Agent` 的转录只活在内存里：进程一退，对话就没了；想换一种问法，只能整个重开。
S09 之后，对话是一条**追加式 JSONL 树**：

| 能力 | 之前 | 现在 |
|---|---|---|
| 持久化 | 无 | 每次 `append` 追加一行 JSONL；崩溃后可以恢复 |
| 分支 | 无 | `move_to` 拨回任意条目再追加，旧分支原样保留 |
| 压缩 | 无 | compaction 条目替换模型上下文里的旧区间，历史一条不删 |
| 单条改写 | 无 | `context_edit` 只改"模型此后看到的样子"，原始条目不动 |
| fork / clone | 无 | 把任意路径复制成新会话，`parentSession` 记录血缘 |
| 恢复 | 无 | `SessionManager.open(path)` 读回树、叶子、label、会话名 |

一条根本的设计判断（PLAN §1.6-1）：**转录是事实来源**。模型看到什么由
"当前叶子 + 最新压缩 + 最新编辑"三个纯函数现算出来，磁盘上永远只有原始条目。
不另存一份"对话历史摘要状态"，压缩、分支、恢复才不会三处不一致。

## 1. 上游（Pi 1.4.0）怎么实现

上游代码集中在 `coding-agent/src/core/session-manager.ts`（2018 行），
自定义消息角色在 `core/messages.ts`。分六块读。

### 1.1 文件格式：一行一个条目，条目连成树

```text
第 1 行  {"type":"session", "version":3, "id", "timestamp", "cwd", "parentSession"?}   ← 头，不在树上
第 2 行+ {"type":"message"|"compaction"|"model_change"|..., "id", "parentId", "timestamp", ...}
```

- 条目共 11 种（`session-manager.ts:183-194` 的 `SessionEntry` 联合）：`message`、
  `thinking_level_change`、`model_change`、`usage`、`compaction`、`branch_summary`、
  `custom`、`custom_message`、`context_edit`、`label`、`session_info`。
- **两套时间**：条目的 `timestamp` 是 ISO 8601 字符串（`new Date().toISOString()`）；
  消息内的 `timestamp` 是毫秒整数。混用是 S09 最常见的坑。
- 系统消息既是提示词也是工具装载点（S01 的结论在会话层的兑现）：提示词或工具集
  变了就追加一条系统消息，重放整条转录即得"此刻的提示词与工具集"，
  所以会话格式里不需要单独的"提示词状态条目"（`session-format.md`）。
- 上游对条目**零运行时校验**：`JSON.parse` 出来什么就是什么，未知类型条目照样
  进树、照样被索引，只是不贡献上下文——这保证了"旧代码读新文件"不炸。

### 1.2 叶子指针：分支 = 拨指针，复制不存在

`SessionManager` 的核心状态只有五个：`fileEntries`（含头的全部条目）、`byId` 索引、
`labelsById`、`leafId`、`flushed` 标志。

```mermaid
flowchart LR
    A["appendMessage(msg)"] --> B["entry.parentId = 当前叶子"]
    B --> C["fileEntries.push(entry)<br>byId.set(id, entry)<br>leafId = entry.id"]
    C --> D["_persist(entry)"]
    D --> E["未 flushed？<br>· 没有对话 → 什么都不写<br>· 有对话 → 独占创建文件，<br>  一次写全头+已有条目"]
    D --> F["已 flushed →<br>appendFileSync 追加这一行"]
    G["branch(id)"] --> H["leafId = id<br>（历史条目一个不动）"]
    H --> A
```

两个容易被忽略的细节：

1. **懒落盘**（`_persist` + `_hasConversation`，1028-1189 行区域）：只有出现过
   user/assistant 消息才创建文件。只设置了模型、思考级别就关掉 pi 的会话不留垃圾文件；
   从 user 消息（而非第一条助手回复）开始落盘，保证首轮中断时提问已经在磁盘上。
2. **文件名**：`<ISO 时间戳，: 和 . 换成 ->_<sessionId>.jsonl`，天然按时间排序。

### 1.3 崩溃安全的边界（以及它止步于哪里）

`loadEntriesFromFile`（627-670 行）用 1MB 缓冲 + `StringDecoder` 分块读，逐行
`JSON.parse`；**解析失败的行一律静默跳过**（`parseSessionEntryLine` 返回 null 就丢）。
唯一的安全措施：读完发现最后有"没有换行符结尾的尾巴"就补一个 `\n`，
让下次追加从新行开始。头部校验只查一件事：第一个解析出的条目是 `type:"session"`
且有字符串 `id`，否则整个文件按"不是会话"处理（返回空，由调用方决定报错）。

### 1.4 上下文是投影：三个函数层层叠加

```mermaid
flowchart TD
    P["buildSessionPath(entries, leafId)<br>从叶子回溯到根 → 根→叶路径"] --> C["buildContextEntries<br>路径上找最新的 compaction"]
    C -->|"没有压缩"| R["路径原样返回"]
    C -->|"有压缩"| K["[compaction]<br>＋ firstKeptEntryId 起的保留区间<br>（区间内的系统消息丢弃，已折进检查点）<br>＋ 压缩之后的条目"]
    R --> E["buildSessionProjection"]
    K --> E
    E --> E1["对选中条目应用 context_edit：<br>同一目标的最新编辑胜出；<br>replacement null = 从上下文省略；<br>编辑只找活动条目，天然分支相对"]
    E --> E2["从完整路径读设置：<br>thinkingLevel 默认 off；<br>model_change 与助手消息后者胜"]
    E1 --> X["buildSessionContext：messages + thinkingLevel + model"]
    E2 --> X
```

三个精确的语义（`build-context.test.ts` 固定）：

- **压缩只认路径上最新的一个**；更早的压缩条目如果恰好落在保留区间里，仍占树位
  但贡献零消息（`buildSessionProjection` 里 `index > 0` 的 compaction 直接给空）。
- **保留区间的边界**：从 `firstKeptEntryId` 起到压缩条目为止；"一条都不保留"的压缩
  把 `firstKeptEntryId` 存成自己的 id（构造时 id 已定，引用自己是唯一解）。
- **孤儿条目**：parentId 断链的条目自成一根，`buildSessionContext(entries, "orphan")`
  只返回它自己；`leafId` 查不到时退回最后一个条目（宽容语义）。

### 1.5 fork / clone：createBranchedSession

`createBranchedSession(leafId)`（1632-1748 行）把"根到 leafId 的路径"复制成新文件：
新头带 `parentSession` 指回源文件；路径上的 **label 条目被摘出来重挂到链尾**——
label 是真实树节点，后继条目可能以 label 为父，直接复制会产生孤儿，所以要先摘再
按原时间戳重挂；compaction 的 `firstKeptEntryId` 若指向被摘掉的 label 也要换算。
注意它**原地替换当前对象**（`this.fileEntries = ...`），返回值只是文件路径。

### 1.6 迁移：v1 线性 → v2 树 → v3 角色更名

`migrateToCurrentVersion`（337-347 行）：v1 没有树结构，`migrateV1ToV2` 给每个条目
分配 id/parentId 串成链，并把 compaction 的 `firstKeptEntryIndex` 换算成
`firstKeptEntryId`；v2→v3 只做一件事，把 `hookMessage` 角色更名为 `custom`。
迁移发生在装载时，**落了盘的文件会被重写**成 v3。

## 2. 这次做了什么

### 2.1 文件映射

| 上游 | Python | 说明 |
|---|---|---|
| `session-manager.ts:43-197`（entry 类型） | `session/entries.py` | 11 种条目 + 头 + `UnknownEntry` 的 dataclass；编码层消息（`CustomMessage`/`BranchSummaryMessage`/`CompactionSummaryMessage`）也在这里 |
| `core/messages.ts`（自定义角色） | `session/entries.py` | `StorableMessage` / `ProjectedMessage` 两个联合代替 TS 的声明合并 |
| `entry` 的 JSON 读写（隐式） | `session/entries.py::entry_to_wire / entry_from_wire` | 上游直接 `JSON.stringify` 对象，Python 显式双向映射；嵌套的四种 LLM 角色复用 `braid_ai.wire` |
| `buildContextEntries` / `buildSessionProjection` / `buildSessionContext` / `sessionEntryToContextMessages` | `session/projection.py` | 纯函数，逐行对齐语义 |
| `SessionManager` 类 + 文件读写 + 迁移 | `session/manager.py` | `create` / `open` / `in_memory` 三个构造入口 |
| `createBranchedSession` | `manager.py::fork / clone / _branched_session` | 返回新对象而非原地替换（PARITY P-32） |
| `migrateV1ToV2` / `migrateV2ToV3` | `manager.py::migrate_session_entries` | 作用在 raw dict 上，与上游同序 |
| `loadEntriesFromFile` | `manager.py::load_entries_from_file` | 坏行策略收紧（PARITY P-33） |
| `getCurrentSystemMessage`（压缩检查点） | `braid_ai.transcript.get_current_system_message` | S01 已有，直接复用 |

给 `braid_ai/wire.py` 加了 4 个公共辅助：`content_to_wire`、`user_content_from_wire`、
`usage_to_wire`、`usage_from_wire`——会话条目（`custom_message`、`context_edit`、
`usage`、`compaction`）携带的内容/用量形状本来就该由协议层拥有，复制一份块解析
逻辑只会让两边漂移。

### 2.2 关键实现选择

1. **`leaf_id` 的三态用哨兵表达**。上游靠 JS 的 `undefined`（用默认）与 `null`
   （显式空路径）区分两种"没有叶子"；Python 只有一个 `None`，`projection.py` 定义
   `UNSET` 哨兵：`UNSET` → 用最后一个条目（模块级）或当前叶子（manager 级），
   `None` → 显式空路径，字符串 → 按 id 找、找不到退回最后一个。`resetLeaf()` 的
   语义就是 `move_to(None)`。
2. **`UnknownEntry` 显式建模**。上游的零校验在 Python 的类型系统里必须落成一个
   具体类型：保留 id/parentId/timestamp 和原始 wire dict，参与树与索引，不贡献
   上下文，写回时原样输出。这是"旧代码读新文件不炸"的等价物。
3. **时钟与 id 全部注入**：条目时间戳来自 `braid_ai.Clock`（测试用 `FakeClock` 得到
   确定的 ISO 串）；条目 id 与会话 id 各自一个工厂函数，碰撞检查循环与上游一致
   （8 位 hex 重试 100 次退回完整 uuid）。
4. **fsync 默认开启**（可关）：上游 `appendFileSync` 只到 OS 缓冲；PLAN S09 契约
   要求"写完 flush + fsync（可配置）"，实测对交互频率无感（PARITY P-34）。
5. **PLAN 签名优先**：`append_compaction` 用关键字参数并增加 `system_message`
   覆盖位；不传时仍按上游从当前投影计算检查点。`first_kept_entry_id=None`
   保留上游"一条都不保留 → 存自己 id"的语义（PARITY P-36）。
6. **投影角色在写入侧强制**：`append_message` 拒收 `branchSummary` /
   `compactionSummary`——上游只是 docstring 说"不允许"，运行时不拦；这两种消息
   是投影产物，混进 `message` 条目会破坏"摘要只由条目生成"的单一来源
   （PARITY P-37 的另一半：读入侧遇到未知 role 直接抛错，不静默透传）。
7. **单写者由文件锁强制**（S30）：`open()` 在读文件之前取锁，`create()` 在第一次
   真正落盘之前取锁，`_rewrite_file()` 在整份重写之前确保已持有；锁是
   `<会话文件>.lock` 上的非阻塞 `flock`，第二个持有者拿到 `SessionLockedError`，
   文件本身不会被写坏。`AgentSession.dispose()` 与进程退出是两条释放路径。
   细节见 [`035`](./035-session-lock-and-signal-shutdown.md)。

### 2.3 与上游的行为差异（详见 PARITY.md）

- **P-32**：`fork`/`clone` 返回新 `SessionManager`，原会话不动（上游原地替换自身）。
  PLAN S09 的签名就是这么写的，且"不变量：追加式"用不可变语义表达更干净。
- **P-33**：坏行策略收紧。上游对所有解析失败的行静默跳过；ppi 只忽略"没有换行符
  结尾的坏尾行"（真正的写入中断），**已终止的坏行抛 `SessionFormatError`**——
  能写完整一行说明不是截断，是真实损坏，静默跳过等于悄悄丢历史。
- **P-34**：fsync 默认开。上游不 fsync。
- **P-35**：会话 id 用 uuid4（上游 uuidv7）。PLAN §2.4 明确"ID 生成器"允许不同；
  文件名带 ISO 时间戳前缀，排序不受影响。
- **P-36/P-37**：见 2.2 的第 5、6 点。

## 3. 提炼出的 Agent 知识

1. **"转录是事实来源"落到存储层就是：文件里只有原始条目，上下文是三个纯函数的
   投影**。任何"另外存一份摘要/历史/状态"的设计，都会在压缩、分支、恢复三者之间
   至少坏一处。代价是每次构建上下文要 O(路径深度) 的回溯——相对一次模型请求
   完全可以忽略。
2. **分支的代价是 O(1)**：树 + 叶子指针让"换一种问法"不需要复制任何历史。
   线性存储做到同样的事要么复制整个前缀，要么丢掉旧分支；旧分支保留才有
   `branch_summary`（离开分支时对被放弃路径的概括）这种"带着教训走"的机制。
3. **追加式 + 行级原子性 = 崩溃安全的最小实现**。崩溃只会留下"最后半行"，
   尾行修复（补换行）后文件仍然成立；这套保证建立在"写入者只有一个"上：
   `parentId` 必须相对同一份内存快照才好接，多进程各持一份快照就会长出两棵树。
   所以并发写会话要在写入之前收敛到单写者（S30 用文件锁做到了这一点），
   写完再检查已经晚了。
4. **两套时间戳是有意的**：条目时间是"人在看"的（ISO 带毫秒，方便 diff 和排序），
   消息时间是"协议在用"的（毫秒整数，与 wire 一致）。入口各只有一个换算函数
   （`iso_from_ms` / `ms_from_iso`），让"哪个字段该是哪种时间"可以被类型检查逼问。
5. **校验的松紧要分方向**：读磁盘/读网络是严格校验 + 快速失败（坏行、未知 role
   立刻报错，错误带条目 id）；未知**条目类型**反而是宽容保留——前者是数据损坏，
   后者是版本差异。把这两种"未知"混为一谈，要么误杀新版本文件，要么吞掉损坏。

## 4. 如何验证

### 4.1 离线测试（74 个用例）

```bash
uv run pytest packages/braid-coding-agent/tests/session -q
```

结果：`74 passed in 1.12s`。三份文件分工：
`test_entries.py`（wire 往返、未知字段/未知类型/未知 role）、
`test_projection.py`（移植上游 `build-context.test.ts` 全部场景 + context_edit
四个场景 + 更早压缩条目零贡献）、`test_manager.py`（持久化、懒落盘、坏尾行修复、
中途坏行报错、分支、压缩、context_edit、fork/clone、label 重挂、v1/v2 迁移、
in_memory 语义、树排序）。全量回归：

```bash
make verify
```

结果：`ruff check / ruff format --check / pyright(strict, 0 errors) / pytest` 全绿，
`419 passed, 7 deselected`（deselect 的是 network 标记的实测）。

### 4.2 离线演示

```bash
uv run python examples/s09_session.py
uv run python examples/s09_session.py --replay fixtures/sessions/basic.jsonl
```

默认模式打印六步演示（懒落盘、分支后 `u1 的孩子数：2`、压缩后上下文只剩
`system → compactionSummary → 保留区间 → 之后`、fork 头的 parentSession 指回源文件、
重载后条目数/叶子/树三者一致）。replay 模式打开 14 条目的样例文件，
当前叶子在分支上时压缩条目正确地不在上下文里（分支相对性）。

### 4.3 真实端点实测（3 次请求，DeepSeek）

```bash
uv run --env-file .env pytest packages/braid-coding-agent/tests/session/test_session_live.py -m network -q -s
```

结果：`1 passed in 4.02s`。三次请求的 `usage.input` 是**会话树语义的直接证据**：

| 请求 | 前置状态 | usage.input | 证明 |
|---|---|---|---|
| 1 | 新会话（system+user） | **18** | 首次提问，文件此刻创建（4 行） |
| 2 | `SessionManager.open()` 全新对象重载后追问 | **68** | 重载的 system+user+assistant 确实发给了模型（18→68，历史在磁盘上，不在内存里） |
| 3 | `move_to(第一条 user)` 后再问 | **27** | 分支真的裁掉了旧回答（68→27），旧分支 8 行全在文件里，fork 文件的 parentSession 指回源文件 |

三次回答内容同样自洽：回答 2 是对回答 1 的对比展开，回答 3 在被裁剪的上下文里
给出独立的比喻版本。

## 5. 尚未覆盖

- **会话发现**：`continueRecent` / `findMostRecentSession` / `findById` / `list` /
  `forkFrom` 都没移植，属 CLI resume（S13/S16）的范围。
- **`fromHook` 参数**：`CompactionEntry`/`BranchSummaryEntry` 的字段可读写，
  但 `append_compaction` / `append_branch_summary` 还没暴露该参数（扩展机制在 S18）。
- **编码层 `convert_to_llm`**：`bashExecution` / `custom` / 两类摘要角色到 LLM 消息的
  转换在 `core/messages.ts:148-196`，S12 接 `AgentSession` 时随 `convert_to_llm`
  一起移植（含 `COMPACTION_SUMMARY_PREFIX/SUFFIX` 的包裹文本）。
- **BashExecutionMessage**：`!` 命令的产物，等 REPL（S16）。
- **多进程并发追加**：S30 起由 `<会话文件>.lock` 上的 `flock` 独占锁保护，第二个
  写入者在打开阶段拿到 `SessionLockedError`（见
  [`035`](./035-session-lock-and-signal-shutdown.md)）。
