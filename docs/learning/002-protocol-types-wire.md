# 002 — 协议类型与 JSON 往返（S01）：让消息无损穿过 Python

> 对应 PLAN.md：**S01 协议类型与 JSON 往返**
> 上游基线：Pi 1.4.0（见 [source-baseline.md](./source-baseline.md)）
> 本次提交范围：`braid_ai/types.py`、`braid_ai/wire.py`、13 份 wire fixture、`test_wire.py`、
> `tests/test_import_boundary.py`、`examples/s01_wire.py`、`PARITY.md`（首版）

---

## 1. 原项目如何实现

### 1.1 一条消息就是一棵纯数据树

上游没有"消息类"，只有 TypeScript `interface`。所有消息都是普通对象，可以被
`JSON.stringify` 直接写进会话文件，也可以被 `structuredClone` 复制。形状如下
（`packages/ai/src/types.ts:561` 起）：

```text
AssistantMessage
├─ role: "assistant"            ← 判别量，决定这条对象是什么
├─ content: [                   ← 有序内容块数组
│    ├─ {type:"text",      text, textSignature?}
│    ├─ {type:"thinking",  thinking, thinkingSignature?, redacted?}
│    └─ {type:"toolCall",  id, name, arguments, argumentsError?, thoughtSignature?, namespace?}
│  ]
├─ api / provider / model      ← 产生这条消息的模型（历史上是谁就是谁）
├─ usage {input, output, cacheRead, cacheWrite, totalTokens, cost{...}}
├─ stopReason                  ← pending|stop|length|toolUse|error|aborted|deferred
├─ errorMessage? / responseId? / responseModel? / endTurn? / durationMs?
└─ timestamp                   ← Unix 毫秒整数
```

三个"看起来是细节、实际是契约"的地方：

1. **`content` 有两种合法形态**：`SystemMessage`/`UserMessage` 的 `content` 可以是
   `string`，也可以是内容块数组；`AssistantMessage`/`ToolResultMessage` 只能是数组
   （助手的文本也放在 `text` 块里）。这不是历史包袱，而是"简单文本不必包一层数组"。
2. **`stopReason` 有 7 个值**，其中 `pending` 是流式过程中的中间态，`deferred` 属
   延迟结果机制。写入会话的助手消息一定有终态。
3. **字段可缺省**：`JSON.stringify` 会省略 `undefined`，但保留 `null`。`sections` 的
   `null` 值有语义（"删除这一节"），必须与"没提这一节"区分开。

### 1.2 两层消息：封闭的四角色 vs 可扩展的角色

这是 S01 最容易被跳过、但最影响后续设计的一点：

```text
                  Provider 只认这四种角色
        ┌──────────────────────────────────────────┐
        │ Message = System | User | Assistant | ToolResult │   ← packages/ai/src/types.ts:659
        └──────────────────────────────────────────┘
                            ▲
                            │ convertToLlm()：过滤 + 改写
                            │ coding-agent/src/core/messages.ts
        ┌──────────────────────────────────────────┐
        │ AgentMessage = Message | 自定义角色        │   ← packages/agent/src/types.ts:374
        │   bashExecution / custom / branchSummary / compactionSummary
        └──────────────────────────────────────────┘
                            ▲
                            │ 转录（会话树的一条路径）
```

`AgentMessage` 用 TypeScript 的**声明合并**开放（`agent/src/types.ts:365` 的
`interface CustomAgentMessages`），`coding-agent` 在 `core/messages.ts` 里把四个自定义
角色注册进去。`convertToLlm` 是唯一的闸门：

- `bashExecution` → 用户文本（`excludeFromContext` 为真则整条丢弃）；
- `custom` → 用户文本/内容块；
- `branchSummary` / `compactionSummary` → 包着 `<summary>` 标签的用户文本；
- 四角色原样通过；
- 其余（不可能出现）→ 丢弃。

**为什么值得分两层**：`Message` 是 Provider 的输入契约，必须封闭，否则每个适配器都要
处理无穷角色；`AgentMessage` 是 Harness 的内部表示，必须开放，否则 UI 想记一条"用户
按了 Ctrl+C"就得污染模型上下文。把两者分开，才能在"模型看到什么"和"产品记住什么"
之间划出边界。

### 1.3 系统消息是提示词的补丁流，不是一次性字符串

`SystemMessage`（`types.ts:561`）除了 `content`，还带三个补丁字段：

```text
首条系统消息（声明）                 后续系统消息（补丁）
┌────────────────────────┐          ┌────────────────────────────┐
│ content: ""            │          │ content: ""                │
│ sections:              │          │ sections:                  │
│   preamble: "You are…" │          │   skills: "<skills>…"      │  ← 替换/新增
│   tools:    "<tools>…" │          │   docs:   null             │  ← 删除
│   cwd:      "<cwd>…"   │          │ toolsRemoved: [{name:"write"}] │
│ toolsAdded: [read,bash]│          │                            │
└────────────────────────┘          └────────────────────────────┘
                └────────── 按顺序重放 ──────────┘
                              ↓
        此刻的提示词 = content + 所有非 null 的 sections（text.ts:15 getSystemMessageText）
        此刻的工具集 = toolsAdded 累加 − toolsRemoved
```

重放规则写在 `packages/ai/src/utils/text.ts`：

```ts
export function getSystemMessageText(message: SystemMessage): string {
  const parts = [contentText(message.content)];
  for (const text of Object.values(message.sections ?? {})) {
    if (text !== null) parts.push(text);
  }
  return parts.filter((part) => part.length > 0).join("\n\n");
}
```

**为什么这样做**：如果把提示词当成一个大字符串存起来，工具集变化、提示词分节替换、
会话恢复、分支切换、压缩重建就各需要一套 diff 逻辑。改成"补丁流"之后，这些场景全都
退化成"重放一遍"，没有第二份状态可以不一致（PLAN §1.6-6）。

### 1.4 上游"没有序列化层"意味着什么

| 机制 | 上游做法 | 后果 |
|---|---|---|
| 写 | 直接 `JSON.stringify(message)` | 零成本；但 `undefined` 被丢弃、`null` 保留，靠 JS 语义而非契约 |
| 读 | `JSON.parse(line)` 当作 `AgentMessage` | 零成本；但**运行时没有任何校验**，字段拼错要到 Provider 请求时才炸 |
| 前向兼容 | 未知字段天然保留（对象就是对象） | 旧版本读新会话不会丢字段，也不需要 schema 演进 |

Python 侧没有这个"免费午餐"：dataclass 不会自动认识 JSON 键名，也不会自动保留未知字段。
所以 `wire.py` 必须把这四件事显式写出来——这就是本切片 675 行的主要来源。

---

## 2. 本次做了什么

### 2.1 文件映射

| 上游 | ppi | 说明 |
|---|---|---|
| `ai/src/types.ts`（消息子集） | `braid_ai/types.py` | 内容块、Usage/Cost、四角色消息、Tool；`Model` 留到 S03/S04 |
| 隐式 `JSON.stringify` / `JSON.parse` | `braid_ai/wire.py` | `message_to_wire` / `message_from_wire` / `WireError` |
| `ai/src/utils/text.ts` | `braid_ai/wire.py` 的 `content_text` / `system_message_text` | 见 §2.3 ③ |
| — | `fixtures/messages/*.json`（13 份） | 上游 `JSON.stringify` 输出的形状，往返的 golden |
| — | `packages/braid-ai/tests/test_wire.py`（63 例） | 往返 / 形态 / 前向兼容 / 失败路径 |
| — | `tests/test_import_boundary.py` | 子进程断言依赖方向（S00 欠下的债） |
| — | `examples/s01_wire.py` | 离线演示：13 份 fixture 往返 + 提示词重放 |
| — | `PARITY.md` | 差异台账首版（6 条差异 + 未建模字段清单） |

### 2.2 五个关键决策

**① 读写不对称：读严格、写信任。**

读的时候对象来自磁盘或网络，是不可信输入，所以每个字段都校验、错误都带字段路径
（`user.content[0].type 未知: 'audio'`）。写的时候对象由内部构造，形状已由类型检查
保证，再校验一遍只是浪费。这条不对称写在模块 docstring 里，避免后人"统一一下风格"
把它抹平。

**② `content` 两种形态：读入时不改写。**

`sections`/`content` 的双形态最容易写出的"聪明"实现是"读入就归一化成数组"，好处是
下游只处理一种形状。代价在测试上：一旦往返结果不一致，你分不清是"归一化造成的合法
差异"还是"映射写错了"。所以 `from_wire` 保留原形态，归一化只发生在 `content_text`
这一个函数里。测试 `test_user_text_content_stays_string` 与
`test_content_text_is_form_agnostic` 成对固定这一点。

**③ `extra` 而不是"整个 dict 直通"。**

把未知字段塞进 `extra`（而不是保留整份原始 dict）有两个好处：`__eq__` 只比显式字段 +
`extra`，测试不会因为键顺序或无关字段而假失败；写回时"显式字段优先"，避免 `extra`
被塞进同名键后覆盖真实值。代价：`extra` 里的字段没有类型，写代码时没有补全。

**④ 判别量用 `ClassVar` 而不是字段。**

`type`/`role` 描述"这个类是什么"，不是"这个对象现在是什么"。做成类常量后，构造不出
`TextContent(type="image")` 这种自相矛盾的对象，`__eq__` 也不会把判别量算进去。wire
形状完全不变（`_block_to_wire` 里显式写 `"type": "text"`）。

**⑤ 不建模 `Model` / `AgentMessage` / `DeferredHandle`。**

PLAN 的 S01 上游源码清单里有 `Model`，但没有任何消息 wire 形状包含模型目录项——它属于
S03/S04 的 Provider 边界。`AgentMessage` 的可扩展角色在 Python 里更适合用 `Protocol`
表达（`braid_agent`，S05），`DeferredHandle` 在 PLAN §2.6 明确不移植。三者都不出现在本
切片，避免"提前为未来切片搭抽象"。

### 2.3 与 PLAN 草图的差异

| PLAN S01 草图 | 本次实现 | 原因 |
|---|---|---|
| `timestamp: int = 0` | 必填字段（无默认值） | 时间戳是"这件事发生在什么时候"的唯一记录，给默认值等于允许忘记注入时钟（PLAN §3.6-1）。必填能让遗漏在第一次构造时就暴露 |
| `type: Literal["text"] = "text"`（字段） | `ClassVar` | 见 ②④ |
| `system_message_text` 在 `wire.py`、`text.py` 另立 | 两个文本函数都放 `wire.py` | 目前只有 `system_message_text` 一个调用点，`utils/text.py` 要等 S03（Provider 需要 `renderSystemMessageUpdate`）才有第二个用户 |
| — | `WireError` 公开异常 | 失败路径必须有可捕获的类型；`ValueError` 子类，调用方可以粗粒度捕获 |
| 契约"`None` 省略，除非 TS 明确写 null" | `details` 的 `null` 会被省略 | 见 PARITY.md P-01，已在测试注释里标成"已知差异" |
| S00 提到"ADR 推迟到 S01（`docs/adr/0001-parity-contract.md`）" | 不单独建 ADR | 契约内容已经落在 PLAN §2.4（原则）与 PARITY.md（逐条差异 + 证据）里，ADR 只能复述二者。等真正出现"两个契约方案需要二选一"时再建，才符合"不引入未使用的抽象" |

生产代码 307 + 675 = 982 行，超过 PLAN §2.2 的"约 600 行"护栏。这不是行为膨胀：本切片
是纯数据契约，行数几乎全是逐字段映射与校验，没有可删的逻辑分支。若要拆分，天然边界是
"读（含校验）/ 写（信任）"两个模块；等 S09 需要复用给会话加载时再拆，现在拆只是把一个
文件变成两个互相 import 的文件。

### 2.4 与 Pi 的行为差异

全部记在 [PARITY.md](../../PARITY.md)：6 条有意差异（P-01…P-06）+ 6 个"保留但未建模"字段。
每条都有对应测试，回归时先跑证据再读理由。

---

## 3. 提炼出的 Agent 知识

### 3.1 为什么工具结果必须是"消息"，而不是日志或回调返回值

工具返回后，Harness 要做的事不是"打印结果"，而是"把结果放回模型的上下文"。如果结果
只写日志，恢复会话后模型看到的上下文会缺一段：它知道自己调用过 `read`，但不知道读到了
什么，于是会重复调用或凭空编造。`ToolResultMessage` 承担三件事：

1. **可重放**：它是转录的一部分，恢复后原样重放；
2. **可关联**：`toolCallId` 把它绑到某一次具体调用上（同一轮可能有多个同名工具）；
3. **可解释**：`isError` 让"失败"成为一种正常结果，而不是循环里的异常。

`details`（结构化，给 UI/后续工具）与 `content`（文本/图片，给模型）分开，是同一个思路
的延伸：**模型可见的东西和机器可见的东西不是一回事**，混在一起会导致要么模型看到一堆
JSON 噪音，要么 UI 拿不到结构化字段。

### 3.2 两层消息类型是"边界"的具体形态

Harness 里到处都有这种"宽进严出"的结构：内部表示尽量宽（可扩展角色、可带 UI 字段），
边界表示尽量窄（只有 Provider 认识的四种角色）。好处不只是类型安全：

- **测试可以分层**：`convertToLlm` 是纯函数，可以脱离 Provider 单测；
- **失败可以定位**：消息进不了 Provider，说明是转换层的问题，而不是"某处拼错了 body"；
- **演进可以不破坏兼容**：新增一种内部消息角色，不需要动任何 Provider 适配器。

PLAN §3.2 的包边界（`braid_ai` 不认识 Agent）是同一原则在模块粒度上的体现。

### 3.3 前向兼容的三种策略，以及为什么选"原样保留"

| 策略 | 做法 | 代价 |
|---|---|---|
| 丢弃未知字段 | 只反序列化认识的字段 | 会话降级后再升级，信息永久丢失 |
| 严格拒绝 | 遇到未知字段报错 | 旧版本读不了新会话，用户被迫升级 |
| **原样保留**（本次选择） | 未知字段进 `extra`，写回时合并 | 多一个字段、多一点内存；字段没有类型 |

选第三条的理由是**会话文件是用户资产**：它记录的是"模型当时看到了什么"。丢掉一个
字段，等于悄悄改了历史上下文；而严格拒绝会让"用旧版本打开昨天的会话"这种正常操作失败。
代价可以接受，因为这些字段本来就不参与语义。

### 3.4 两套时间戳是刻意的

消息内 `timestamp` 是 Unix 毫秒整数（模型请求/响应发生的时刻），会话 entry 的
`timestamp` 是 ISO 8601 字符串（文件里人类可读、时区明确）。混用是这类系统最常见
的 bug，而且往往在"看起来只是差 1000 倍"的地方静默出错。所以 `_as_int` 遇到字符串时
会在异常里直接点明"ISO 8601 属于会话 entry，不是消息"，并有一条测试固定它。

### 3.5 面试问题

> **"如果把 `AgentMessage` 去掉，让所有地方都用 `Message`，会出什么问题？"**

回答要点：短期能跑，长期有三处塌陷。（1）UI 状态无处安放，要么污染模型上下文，要么
在 Harness 外再存一份"影子历史"，恢复/分支/压缩时三处不一致；（2）`convertToLlm`
消失后，每个 Provider 适配器都要处理自定义角色，Provider 数量和角色数量相乘；
（3）工具结果、压缩摘要这些"给模型看的合成消息"没有合法的落点，只能塞进用户消息，
模型无法区分"用户说的"和"系统补的"。

---

## 4. 如何验证

### 4.1 命令与真实输出

```bash
$ uv run pytest packages/braid-ai/tests/test_wire.py -q
...............................................................          [100%]
63 passed in 0.68s
```

```bash
$ uv run python examples/s01_wire.py
ok   assistant_error.json               assistant stop=error blocks=[-] model=deepseek-chat
ok   assistant_text.json                assistant stop=stop blocks=[text] model=claude-sonnet-4-5
ok   assistant_thinking.json            assistant stop=stop blocks=[thinking,text] model=claude-sonnet-4-5
ok   assistant_tool_call.json           assistant stop=toolUse blocks=[text,toolCall,toolCall] model=deepseek-chat
ok   assistant_tool_call_unparsed.json  assistant stop=toolUse blocks=[toolCall] model=deepseek-chat
ok   system_instructions.json           system  sections=[-] toolsAdded=0
ok   system_prompt_sections.json        system  sections=[preamble,tools,cwd] toolsAdded=2
ok   system_section_patch.json          system  sections=[skills,docs] toolsAdded=0
ok   tool_result_error.json             tool    bash (error) text='ENOENT: no such file or directory, open '
ok   tool_result_success.json           tool    read (ok) text='import { runAgent } from "./agent";\n\nexp'
ok   user_future_fields.json            user    content=str text='hi'
ok   user_image.json                    user    content=blocks(2) text='What does this screenshot show?'
ok   user_text.json                     user    content=str text='Summarize src/main.ts in two sentences.'

13/13 份 fixture 往返结构相等
```

```bash
$ make verify
uv run ruff check .              → All checks passed!
uv run ruff format --check .     → 9 files already formatted
uv run pyright                   → 0 errors, 0 warnings, 0 informations
uv run pytest -q                 → 68 passed in 0.67s
```

pyright 确实分析了源码（不是空跑）：

```bash
$ uv run pyright --outputjson | python3 -c "import json,sys; print(json.load(sys.stdin)['summary'])"
{'filesAnalyzed': 5, 'errorCount': 0, 'warningCount': 0, 'informationCount': 0, ...}
```

反向验证（确认测试不是假通过）：把 `assistant_text.json` 往返结果里的 `stopReason`
改成 `length`，结构比较立刻失败——`test_round_trip_preserves_structure` 比较的是完整
结构，不是几个抽样字段。

### 4.2 覆盖了什么

| 契约 | 测试 |
|---|---|
| 13 份 fixture 往返结构相等 | `test_round_trip_preserves_structure`（参数化 13 例） |
| 角色 → 类映射 | `test_role_maps_to_expected_class`（13 例） |
| `None` 省略，`sections` 的 `null` 例外 | `test_wire_omits_none_values` |
| `content` 形态保持 + 语义归一 | `test_user_text_content_stays_string`、`test_content_text_is_form_agnostic` |
| 未知字段保留、显式字段优先、`extra` 参与 `__eq__` | `test_unknown_*`、`test_explicit_field_wins_over_extra`、`test_extra_takes_part_in_equality` |
| 时间戳毫秒整数（含 bool / float / ISO 字符串） | 5 条 `test_*timestamp*` |
| 系统消息重放顺序与跳过规则 | `test_system_message_text_*`（3 例） |
| 失败路径（role / 块类型 / 块位置 / stopReason / arguments） | 13 条 `test_*_rejected`、`test_*_required` |
| 依赖方向 | `tests/test_import_boundary.py`（2 例，子进程） |

### 4.3 尚未覆盖 / 已知限制

- **没有和真实 TS 输出对拍**：fixture 是照 `types.ts` 手写的形状，不是 `pi` 实际跑出
  来的文件。等 S13 有 CLI 之后可以用 `tools/parity/` 生成真 trace 来复核（PLAN §6.3）。
- **未建模字段没有类型**：`thoughtSignature`、`deferred` 等只能原样搬运，S02/S03 需要
  时再决定是否提升为字段。
- **`details: null` 会丢键**：PARITY.md P-01，测试固定了这是"已知差异"。
- **没有性能基线**：13 份 fixture 的往返耗时未测；会话文件大了以后（S09）值得加一条
  "加载 1 万条消息"的基准。
- **Windows 未验证**：路径与换行相关的问题本切片不涉及，但 golden 比较依赖字典序，
  与平台无关。

---

## 5. 下一步

1. **S02 事件流与 Faux Provider**：`AssistantMessageEvent` 的 11 种事件类型直接复用本切片
   的 `AssistantMessage`/`ToolCall`；需要新增的是"partial 必须在 emit 前深拷贝"这条契约。
2. 若 S02 发现 `AssistantMessage` 缺字段（例如 `durationMs` 的写入时机需要 `EventStream`
   参与），回到本文件补"与 Pi 的差异"，再改代码（AGENTS.md 第 3 条）。
