# 005 — OpenAI-compatible Provider（S03）：把一家厂商的 SSE 归一化成事件协议

> 对应 PLAN.md：**S03 OpenAI-compatible Provider**
> 上游基线：Pi 1.4.0（见 [source-baseline.md](./source-baseline.md)）
> 本次提交范围：`braid_ai/sse.py`、`braid_ai/streaming_json.py`、`braid_ai/utils/json.py`、
> `braid_ai/transcript.py`、`braid_ai/providers/openai_compat.py`、`braid_ai/types.py`（`StreamOptions`
> 扩展 + `SimpleStreamOptions`）、三份测试、`fixtures/sse/*.sse`、
> `fixtures/events/s03_tool_single.json`、`examples/s03_stream.py`、PARITY P-12…P-16

---

## 0. 一句话结论

Provider 适配器的全部价值在**归一化**：把"厂商的字节流"变成"转录里的消息 + 12 种事件"，
并且保证翻译失败时**失败本身是一条消息**。它不做业务判断——不决定要不要调工具、不裁剪
上下文、不重试。把这条边界守住，S05 的 Agent Loop 才可能只依赖一种消息形状。

```text
   厂商 A ─┐
   厂商 B ─┼─► [适配器] ─► AssistantMessage + AssistantMessageEvent ─► Agent Loop
   厂商 C ─┘      归一化                      唯一形状
```

---

## 1. 原项目如何实现

### 1.1 请求方向：转录不是"聊天记录"，要重放成一份提示词

上游的请求构造分三步，顺序不能换：

```text
  TranscriptContext（只有消息）
        │
        │ ① resolveTranscript(context, supportsMidConvoSystemMessages)
        │      false → collapseSystemMessages：把 N 条系统消息折成开头一条
        ▼
  ┌──────────────────────────────────────────────────────────┐
  │ getCurrentSystemMessage(messages)                        │
  │   content  : 所有系统消息的 content 用 "\n\n" 连接        │
  │   sections : 按名字覆盖，值为 null 表示删除               │
  │   tools    : toolsRemoved 删、toolsAdded 加（保序）       │
  └──────────────────────────┬───────────────────────────────┘
                             │ ② convertMessages（逐角色映射）
                             ▼
  messages[]  +  tools[]  +  参数（max_tokens / temperature / reasoning_effort）
```

三条容易看漏的规则（`openai-completions.ts:1178` 的 `convertMessages`）：

| 规则 | 上游做法 | 为什么 |
|---|---|---|
| 助手文本用**字符串**，不是内容块数组 | `assistantMsg.content = assistantText` | 标准 Chat Completions 形状。发 `[{type:"text"}]` 会让某些模型把结构照抄进输出，产生递归嵌套 |
| 空助手消息**整条丢弃** | `if (!hasContent && !assistantMsg.tool_calls) continue` | 被取消的响应没有内容也没有工具调用，发出去会被服务端以 "content or tool_calls required" 拒绝 |
| 工具结果连续出现时，图片单独补一条 user 消息 | 循环扫连续的 `toolResult`，收集 `image_url` 后 push 一条 user | `role:"tool"` 只接受文本；图片没有别的合法位置（这是 P-15 不做的部分） |

`tools` 的声明也有一处反直觉的兼容处理：**没有可用工具但历史里出现过工具调用时，要发
`tools: []`**（`openai-completions.ts:845`）。原因是 Anthropic 经 LiteLLM 代理时会拒绝
"有 tool_calls 却没有 tools 参数"的请求。S03 没做这条（见 §2.4）。

### 1.2 响应方向：块是累积出来的，不是流出来的

一个 chunk 的 `delta` 里可能有三种东西：思考、正文、工具调用增量。它们进入**同一份
`output.content` 列表**，而列表顺序就是 `contentIndex`。

```text
  chunk.delta
     │
     ├─ reasoning_content ─┐
     │  reasoning           ├─► ensureThinkingBlock()   ← 必须在 text 之前处理
     │  reasoning_text     ─┘      thinking_start（首次）/ thinking_delta（每次）
     │
     ├─ content ─────────────► ensureTextBlock()
     │                             text_start（首次）/ text_delta（每次）
     │
     └─ tool_calls[i] ───────► ensureToolCallBlock()
                                   toolcall_start（首次）/ toolcall_delta（每次）

  流结束后统一收尾（顺序 = content 顺序）
     text_end / thinking_end / toolcall_end（此时参数才做一次权威解析）
```

三个设计点：

1. **`*_end` 在流结束后统一发**，不是"遇到下一个块就关上一个"。理由是工具参数可能
   **交错**到达（index 0 半截 → index 1 开始 → index 0 继续），提前收尾会把参数锁死。
2. **思考先于正文**：有些网关（LiteLLM）把思考和回答塞进同一个 delta。块顺序就是
   `contentIndex` 的顺序，先处理正文会让消息出现"回答在思考之前"这种不可能的顺序。
3. **工具调用的索引有两套**：`tool_calls[i].index`（后续 delta 只带它）和 `id`（有的
   网关只回 id）。上游维护 `toolCallBlocksByIndex` + `toolCallBlocksById` 两张表，并在
   新 index 出现时把已有块"收编"进去（`ensureToolCallBlock`）。

### 1.3 工具参数：原文与预览必须分开存

这是整个适配器里最容易写错的一处。工具的 `arguments` 是**增量 JSON 文本**：

```text
  delta 1:  {"pa          → 预览 {}
  delta 2:  th": "a.tx    → 预览 {"path": "a.tx"}
  delta 3:  t"}           → 预览 {"path": "a.txt"}   ← 只有结束时才可信
```

上游因此有两套解析器（`streaming-json.ts` / `json-parse.ts`），分工严格：

| | 时机 | 输入 | 失败时 | 用途 |
|---|---|---|---|---|
| `StreamingJsonParser.snapshot()` | 每个 delta | 累积文本的前缀 | 永不抛，只显示"能看见的部分" | 事件里的 `partial.arguments` |
| `parseToolCallArguments()` | 调用结束 | 完整文本 | 返回 `{}` + `argumentsError`（含原文） | 写进转录的参数 |

关键实现细节：**原文存在 `ToolCallArgumentsStream` 里，不存在内容块上**。如果原文进了
`ToolCall.arguments`，要么类型不对（块里是对象），要么事件体积随参数长度平方增长，
而且订阅者会看到两套互相矛盾的表示。

`parseToolCallArguments` 失败时返回 `{}` 而不是"尽力解析出半个对象"，理由很硬：
半个对象会让工具拿到语义不完整的参数并**真的执行**（删错文件、写错路径）。宁可让参数
校验拒绝它，把问题回给模型（S06）。

### 1.4 完成判定：`finish_reason` 是语义信号，`[DONE]` 是传输信号

```text
                     ┌──────────────────────────────┐
   收到 [DONE] ──────►│ 停止读取（剩下的字节不再解析） │
                     └──────────────┬───────────────┘
                                    ▼
                     ┌──────────────────────────────┐
   连接关闭（无 DONE）─►│ hasFinishReason ?            │
                     └──────┬───────────────┬───────┘
                        是  │               │ 否
                            ▼               ▼
                     done(reason)     error("Stream ended
                                             without finish_reason")
```

上游用 OpenAI SDK，SDK 在 `[DONE]` 处结束迭代；SDK 之后的检查是 `hasFinishReason`
（`openai-completions.ts:688`）。也就是说：**Pi 的完成判定以 `finish_reason` 为准**。
S03 照这个语义实现（PLAN 原文写"没有 `[DONE]` 按不完整流处理"，与 Pi 的实际行为不符，
这里以 Pi 为准，见 §2.3）。

`finish_reason` → `stopReason` 的映射（`mapStopReason`，`openai-completions.ts:1556`）：

| `finish_reason` | `stopReason` | 备注 |
|---|---|---|
| `stop` / `end` | `stop` | `end` 是某些网关的方言 |
| `length` | `length` | 输出被 `max_tokens` 截断；S06 会据此拒绝执行工具 |
| `tool_calls` / `function_call` | `toolUse` | |
| `content_filter` | `error` + message | 安全策略拦截，不是正常结束 |
| `null`（显式） | `stop` | 协议允许，但**没有该字段**不等于 `null` |
| 未知值 | `error` + message | 不猜：新方言可能意味着"被拒绝" |

### 1.5 错误：三种来源，一个出口

| 来源 | 上游处理 | S03 处理 |
|---|---|---|
| HTTP 非 2xx | `normalizeProviderError` 探 SDK 的字段形状，`formatProviderError` 拼成 `"<status>: <body>"` | 同样的形状（`_format_http_error`），截断 4000 字符 |
| 200 + `error` 帧 | SDK 不检查，退化成"没有 finish_reason" | 显式识别成 `ProviderError`（见 §2.2-⑥） |
| 坏 JSON 行 | SDK 会抛 | 跳过（传输噪声 vs 服务端明确失败，见 §2.2-⑥） |

---

## 2. 本次做了什么

### 2.1 文件映射

| 上游 | ppi | 说明 |
|---|---|---|
| `ai/src/api/openai-completions.ts`（1728 行） | `braid_ai/providers/openai_compat.py` | 去掉 40+ provider 的 compat 矩阵、缓存控制、grammar tools、OpenRouter/Vertex 路由 |
| `ai/src/utils/streaming-json.ts`（559 行） | `braid_ai/streaming_json.py` | 换成"每次快照重扫"的单遍扫描器（P-16） |
| `ai/src/utils/json-parse.ts` | `braid_ai/utils/json.py` | `repair_json` + `parse_tool_call_arguments` + `json_text` |
| `ai/src/utils/transcript.ts` | `braid_ai/transcript.py` | 只保留 `getCurrentTools` / `getCurrentSystemMessage` / `collapseSystemMessages` |
| —（SDK 内部） | `braid_ai/sse.py` | SSE 分帧：字节 → 行 → 帧 → `data` 载荷 |
| `ai/src/types.ts` 的 `StreamOptions`/`SimpleStreamOptions` | `braid_ai/types.py` | 补齐请求参数与 `reasoning` |
| `ai/src/utils/error-body.ts` | `openai_compat._format_http_error` | 只保留 `"<status>: <body>"` 的形状 |
| — | `fixtures/sse/*.sse`（8 份） | 录制的响应流 |
| — | `fixtures/events/s03_tool_single.json` | 工具参数事件 golden |
| — | `examples/s03_stream.py` | 离线演示 + golden 对拍 |

### 2.2 六个关键决策

**① 手写 SSE 分帧，而不是用 `response.aiter_lines()`。**

`aiter_lines` 能做行切分，但它把"空行 = 帧边界"这件事留给了调用方，而且 CR 单独换行
（SSE 规范允许）会被当成两行。自己实现后，`SseDecoder` 是一个纯对象：喂字节、取载荷，
不碰 HTTP，于是"一帧跨多个块""CRLF 被切成 `\r` + `\n`""UTF-8 多字节字符跨块"这三类
边界可以在 0.1 秒内测完（`test_sse.py` 17 例）。

```python
class SseDecoder:
    def feed(self, chunk: bytes) -> list[str]: ...   # 能交付的完整帧
    def flush(self) -> list[str]: ...                # 连接结束，收尾最后一帧
```

两条刻意的宽松：UTF-8 用 `errors="replace"`（一个坏字节不该作废整次响应）、流结束时
没有空行结尾的帧也交付。不完整的判定交给 `finish_reason`，不交给分帧层。

**② 工具参数的预览用"重扫"，不用增量状态机。**

上游那套增量解析器约 340 行（整个文件 559 行），带写时复制和"复制配额"账本，为的是让总开销与文本长度
线性相关。S03 选择每次 `snapshot()` 重扫累积文本：

| | 上游增量 | 本实现重扫 |
|---|---|---|
| 复杂度 | O(总文本) | O(文本 × 快照次数) |
| 代码量 | 约 340 行 | 约 150 行（`_Scanner`） |
| 可验证性 | 状态迁移多 | 单一纯函数，可与 `json.loads` 逐值对拍 |

工具参数是几十到几千字符、几十个 delta，重扫的成本可以忽略。真正需要优化时，正确的
做法是**降低快照频率**（每 N 个 delta 或每 16ms 一次），而不是把状态机搬过来——预览
本来就不需要逐字符精确。

**③ 快照仍然深拷贝，接受 O(n²)。**

与 S02 的 `partial` 保持一致（PARITY P-11）。上游是浅拷贝共享引用，于是"边流边读历史
事件"的 UI 会看到内容自己变化。S03 的每条 delta 都 `copy.deepcopy(output)`；一条 4k
token 的回答约 500 个 delta、几 MB 拷贝量，可以接受。**这是已知的性能债**，记在 §4.4。

**④ `content_index` 在块创建时定格。**

直觉写法是 `content_index = len(blocks) - 1`，但它在**交错的流**里会错：思考块创建后
又插进一个文本块，后续 `thinking_delta` 的 `len(blocks) - 1` 就指向文本块了。所以
`text_index` / `thinking_index` 在创建时记下来，之后一直用它。工具调用把下标存在
`_ToolCallState.content_index` 里，理由相同。

**⑤ 工具调用用"双索引 + 单例兜底"定位。**

```text
  delta.index ──► by_index ──┐
  delta.id    ──► by_id    ──┼──► 命中则续写
  两者都没有  ──► 只有一个未完成调用 → 就是它
                 否则 → 新建块（toolcall_start）
```

比上游多了一条"单例兜底"：少数网关两个定位信息都不给，如果每次都新建块，一条调用会
被拆成 N 条。

**⑥ 坏帧跳过，错误帧失败。**

两种"坏"必须分开：

- `data: {not json}` —— 传输层噪声（代理插了心跳、日志行）。跳过，继续读。
- `data: {"error": {...}}` —— 服务端在 200 里明确说了这次失败。必须变成 `error` 消息，
  否则会退化成"没有 finish_reason"，用户只看到一个笼统的"响应不完整"。

### 2.3 与 PLAN 草图的差异

| PLAN S03 | 本次实现 | 原因 |
|---|---|---|
| 交付物只有 `openai_compat.py` + `streaming_json.py` | 多了 `sse.py`、`transcript.py`、`utils/json.py` | 三者都是**有独立测试面的协议边界**：分帧、转录重放、JSON 修补。塞进 Provider 会让那个文件变成 900 行且每类 bug 都混在一起 |
| `StreamingJsonParser.append() -> None`、`snapshot()` | 一致（PLAN 已把上游的"返回变更列表"去掉） | 没有增量写入方，变更列表是无用信息 |
| `ToolCallArgumentsStream.finish() -> tuple[dict, str \| None]` | 一致 | 比上游的 `{arguments, argumentsError}` 更适合 Python 解构 |
| "没有 `[DONE]` 但连接关闭，按不完整流处理" | **以 `finish_reason` 为准**：有 `finish_reason` 就正常结束 | Pi 用 OpenAI SDK，SDK 在 `[DONE]` 结束迭代、之后的检查是 `hasFinishReason`；有的端点不发 `[DONE]` 却给了 `finish_reason`。以 Pi 的实际行为为准（文档已在此说明，不改 PLAN 正文，因为这是措辞粒度问题而非路线变更） |
| 非目标："不做图片输入（先留接口）" | 用户消息的图片**已实现**（`image_url` data URL） | 请求映射表里点名了这条，成本只有 6 行；工具结果里的图片仍是占位文本（P-15） |

### 2.4 与 Pi 的行为差异

全部记在 [PARITY.md](../../PARITY.md)（P-12…P-16）。三条值得单独说明：

- **P-12（thinking 不回传）**：不是省事，是"默认安全"。DeepSeek 要求输入不带
  `reasoning_content`，llama.cpp 反而要求带；上游按 40+ provider 的 compat 矩阵分别处理。
  在矩阵实现之前，**不发**比**发错**好。
- **P-13（总是折叠 system）**：目标端点的共同子集就是"开头一条 system"。折叠用
  `getCurrentSystemMessage` 重放，工具声明和 sections 都不会丢——丢的只是"补丁框架文本"
  这种只有兼容层才需要的表达。
- **P-14（不做兼容矩阵）**：`max_tokens` 字段名做成配置项而不是按 URL 猜。按 URL 猜的
  失败方式是"线上才发现的 400"，显式配置的失败方式是"启动时报错"。

### 2.5 行数核算

| 文件 | 总行 | 代码行（去 docstring/注释/空行） |
|---|---:|---:|
| `braid_ai/sse.py` | 131 | 38 |
| `braid_ai/streaming_json.py` | 387 | 148 |
| `braid_ai/transcript.py` | 109 | 28 |
| `braid_ai/utils/json.py` | 149 | 49 |
| `braid_ai/providers/openai_compat.py` | 933 | 522 |
| `braid_ai/types.py`（S03 增量，diff 计） | +38 | +35 |
| 测试 `test_sse.py`(102) + `test_streaming_json.py`(213) + `providers/test_openai_compat.py`(945) | 1260 | 约 800 |

生产代码约 820 代码行，超过 PLAN §2.2 的"约 600 行"护栏。两点说明：

1. **PLAN 自己的 S03 交付物就超过它自己的护栏**：`OpenAICompatConfig`、
   `OpenAICompatProvider`、`StreamingJsonParser`、`ToolCallArgumentsStream` 已是 4 个
   公开类型（护栏说 3 个）。S03 天生是"一个协议 + 两个方向"的切片。
2. **拆分点选在协议边界，不选在行数上**：`sse.py` / `streaming_json.py` /
   `transcript.py` 都能单独测试、也都会被后续切片复用（Anthropic Provider 用同一个
   SSE 解码器与 transcript 重放；压缩用同一份 JSON 修补）。`openai_compat.py` 里剩下的
   522 行是**同一份 wire 协议的两个方向**，拆开会让"请求构造"和"响应解析"互相传中间
   结构——那个拆分的收益是行数，代价是理解成本。

---

## 3. 提炼出的 Agent 知识

### 3.1 适配器的边界：什么该归一化，什么不该

```text
  该做（归一化）                     不该做（业务）
  ─────────────────────────         ─────────────────────────
  角色映射  system/user/...          决定要不要调工具（S05/S06）
  形状归一  str ↔ 内容块数组          裁剪上下文（S11/S15）
  错误归一  HTTP/帧/截断 → error      重试/退避（S14）
  参数归一  增量 JSON → 对象          选模型/解析凭证（S04）
```

判断标准只有一条：**"换个厂商，这件事还要不要做"**。角色映射要重做（Anthropic 的
`tool_result` 是内容块不是消息），所以要进适配器；"工具调用失败要不要继续"不随厂商
变化，所以留在循环里。

反过来，**只要一件事需要"厂商矩阵"才能做对，它就说明这一层的抽象还不够**。上游的
`compat` 是 24 个布尔开关，本质是承认"OpenAI 兼容"并不是一个协议，而是一族方言。
Python 侧 S03 的选择是：实现共同子集，把方言留给配置项（`max_tokens_field`）或后续
切片，并把每一处省略记进 PARITY。

### 3.2 流式工具调用的三段状态机

任何"边生成边到达的结构化数据"都有同样的三段结构：

```text
   start ──────────────► delta* ──────────────► end
   （建壳，参数可能为空）  （累积，允许不可解析）  （一次权威解析）
      │                     │                      │
   不可执行              不可执行                可执行
```

三条不变量，换到任何协议（OpenAI tool_calls / Anthropic tool_use / MCP）都成立：

1. **start 的载荷不可信**：它只承诺"这里有一个工具调用"，参数可能是 `{}`。
2. **delta 只能累积，不能解释**：中间态可能不是合法 JSON；把它当"当前参数"去校验，
   会让每一个多块参数都失败一次。
3. **end 是唯一可信点**：解析失败也要有确定结果——`{}` + 错误说明，而不是异常。

### 3.3 为什么"预览"和"终值"要用两个解析器

一个自然的疑问：既然最后要严格解析，为什么中间还要容错解析？

因为两者**服务不同的消费者**：

- 预览服务"渲染"（UI 上参数要边到边显示），它需要"现在大概是什么"，错一点也不致命；
- 终值服务"执行"（工具真的会动文件），它需要"到底是不是合法对象"，宁可空着。

把两者合成一个"尽力解析"的函数，会出现两种事故：UI 卡在最后一个合法状态（体验差），
或者执行层拿到半个对象（危险）。分成两个，代价只是多一个类。

### 3.4 完成判定要选语义信号，而不是传输信号

`[DONE]` 是"别读了"，`finish_reason` 是"生成完了"。选错会出两类 bug：

- 只认 `[DONE]`：不发哨兵的端点永远"不完整"；而且 `[DONE]` 之后如果还有内容，你也不
  知道该不该收。
- 只认"连接关闭"：被中间设备掐断的响应会被当成正常结束，模型看到半句话，下一轮基于
  半句话继续推理。

规则：**用协议里"表达语义"的字段做判定，用传输层的信号做优化**（`[DONE]` 用来提前
停止读取）。

### 3.5 面试问题

> **"流式工具调用里，参数是一段段 JSON 文本。你在什么时候解析它？解析失败怎么办？"**

回答分三层：

1. **中间态只做展示**：每个 delta 做容错解析，得到"目前能解析出的对象"，允许为空、
   允许落后；它唯一的用途是渲染。
2. **结束时做一次权威解析**：完整文本用严格解析；不是合法对象就 `arguments = {}` +
   `argumentsError`（带原文）。
3. **失败要变成可执行的反馈**：Agent Loop 会把 `argumentsError` 当成参数校验失败，
   生成一条 `isError=true` 的工具结果回给模型，模型据此重发。**不要**在解析层抛异常——
   那会把"模型写坏了参数"升级成"这次对话崩了"。

追问："为什么不把参数原文放进消息里？"——因为消息是**要被重放**的：原文进了
`ToolCall.arguments`，序列化时要么类型不对（对象 vs 文本），要么每条事件都携带全文导致
体积平方增长；而且下一轮请求需要的是对象（要 `JSON.stringify` 后发给服务端），原文没有
消费者。

---

## 4. 如何验证

### 4.1 命令与真实输出

```bash
$ uv run pytest packages/braid-ai/tests/test_streaming_json.py packages/braid-ai/tests/test_sse.py packages/braid-ai/tests/providers -q
92 passed in 0.50s
```

```bash
$ make verify
uv run ruff check .              → All checks passed!
uv run ruff format --check .     → 27 files already formatted
uv run pyright                   → 0 errors, 0 warnings, 0 informations
uv run pytest -q                 → 200 passed in 1.38s
```

pyright 确实分析了新增文件（不是空跑）：

```bash
$ uv run pyright --outputjson | python3 -c "import json,sys; s=json.load(sys.stdin)['summary']; print({k:s[k] for k in ('filesAnalyzed','errorCount','warningCount')})"
{'filesAnalyzed': 16, 'errorCount': 0, 'warningCount': 0}
```

离线演示（同时是一次 golden 对拍，不一致时退出码 1）：

```bash
$ uv run python examples/s03_stream.py --fixture fixtures/sse/tool_single.sse
── 事件序列（tool_single.sse，每块 37 字节） ────────────────────
  start           stop_reason=pending
  text_start      [0]
  text_delta      [0] +'我来读一下'
  toolcall_start  [1] arguments={}
  toolcall_delta  [1] +'{"path"'  partial={}
  toolcall_delta  [1] +': "a.tx'  partial={'path': 'a.tx'}
  toolcall_delta  [1] +'t", "limit": 10}'  partial={'path': 'a.txt', 'limit': 10}
  text_end        [0] '我来读一下'
  toolcall_end    [1] read id=call_1 arguments={'path': 'a.txt', 'limit': 10} error=None
  done            reason=toolUse usage=0+0=0 cost=$0.000000 0ms
  → stop_reason=toolUse blocks=['text(5 字)', "toolCall(read, {'path': 'a.txt', 'limit': 10})"] id=chatcmpl-9f2c

── golden 对拍 ok   fixtures/events/s03_tool_single.json
  10 个事件，10 条投影
```

失败路径的直观形态（没有 `finish_reason`）：

```bash
$ uv run python examples/s03_stream.py --fixture fixtures/sse/incomplete.sse
── 事件序列（incomplete.sse，每块 37 字节） ────────────────────
  start           stop_reason=pending
  text_start      [0]
  text_delta      [0] +'说到一半'
  text_end        [0] '说到一半'
  error           reason=error message='Stream ended without finish_reason'
  → stop_reason=error blocks=['text(4 字)'] id=chatcmpl-9f2c
```

### 4.2 覆盖了什么

| 契约 | 测试 |
|---|---|
| 纯文本事件序列 + usage + cost | `test_text_stream_event_sequence`、`test_cost_is_computed_from_model_catalog` |
| `done.message` 就是 `result()` | `test_done_event_carries_the_same_message_as_result` |
| 空 `content` delta 不建块 | `test_empty_content_delta_does_not_create_or_extend_a_block` |
| 缓存 token 从输入里扣除（两种字段方言） | `test_cache_tokens_are_subtracted_from_input`、`test_deepseek_cache_hit_field_is_understood` |
| thinking 块与签名 | `test_reasoning_content_becomes_a_thinking_block`、`test_reasoning_and_content_in_one_delta_put_thinking_first` |
| 工具参数快照逐步增长（golden） | `test_tool_arguments_grow_across_deltas_and_finalize` |
| 交错的多个工具调用 | `test_interleaved_tool_calls_stay_separate` |
| 非法参数 → `arguments_error`，不抛异常 | `test_invalid_arguments_are_reported_not_thrown` |
| 无参数工具合法 | `test_tool_call_without_arguments_is_valid` |
| `length` / `content_filter` / 未知原因 | `test_length_finish_reason`、`test_content_filter_is_an_error_stop_reason`、`test_unknown_finish_reason_is_not_silently_accepted` |
| HTTP 429 → error 事件 | `test_http_429_becomes_an_error_event` |
| 缺 `finish_reason` → error | `test_stream_without_finish_reason_fails` |
| 坏帧跳过、缺 `[DONE]` 仍完成 | `test_malformed_lines_are_skipped_and_missing_done_still_completes` |
| 200 + error 帧 → error | `test_error_chunk_in_a_200_response_fails_the_stream` |
| `[DONE]` 之后不再读取 | `test_done_sentinel_stops_reading_immediately` |
| 缺凭证（流内 error / `stream_simple` 同步抛） | `test_missing_api_key_is_an_error_event`、`test_stream_simple_raises_missing_api_key_synchronously` |
| 取消（开始前 / 首个 delta 后） | `test_abort_before_the_first_byte_emits_only_error`、`test_abort_after_the_first_delta_keeps_partial_content` |
| 请求体逐字段（含工具声明、工具结果） | `test_request_body_for_a_tool_round_trip` |
| 选项省略 / 覆盖、`include_usage`、`max_tokens` 字段名 | `test_request_omits_unset_options_and_uses_option_overrides` 等 3 例 |
| URL 推导（含已带路径、模型覆盖配置） | `test_endpoint_is_derived_from_base_url`、`test_model_base_url_wins_over_config` |
| `stream_simple` 的 reasoning 映射与忽略 | 4 例 |
| SSE 分帧（多帧/多行/注释/三种换行/跨块/UTF-8 截断） | `test_sse.py` 17 例 |
| 流式 JSON（前缀语义/容错/与 `json.loads` 对拍） | `test_streaming_json.py` 31 例 |

### 4.3 反向验证（确认测试不是假通过）

| 故意引入的缺陷 | 结果 |
|---|---|
| 删掉 `[DONE]` 的 `break` | `test_done_sentinel_stops_reading_immediately` 失败（多读了 "不该出现"） |
| `input_tokens = prompt_tokens`（不减缓存） | `test_cache_tokens_are_subtracted_from_input`、`test_deepseek_cache_hit_field_is_understood` 同时失败 |
| `ToolCallArgumentsStream.append()` 恒返回 `{}` | `test_tool_arguments_grow_across_deltas_and_finalize` 失败（golden 里 3 条 delta 的 `arguments` 全变 `{}`） |

### 4.4 尚未覆盖 / 已知限制

- **没有和真实端点跑过**：所有验证都基于录制的 SSE。第一次连真实 DeepSeek/Qwen 时，
  最可能的意外是 `max_tokens` 字段名与 `reasoning_effort` 的支持情况（配置项已留好）。
  真实调用应作为 `-m network` 测试单独加，不混进默认套件（PLAN §2.3-5）。
- **每个 delta 一次 `deepcopy(output)`**：一条 4k token 回答约 500 个 delta，拷贝量是
  O(n²)。真要优化，方向是"不可变内容块 + 结构共享"，而不是退回浅拷贝。
- **每次请求新建 `httpx.AsyncClient`**（未注入时）：没有连接复用，多轮对话每轮一次
  TLS 握手。注入客户端可以绕开；是否内置连接池留给 S12 决定（那时才有"会话级资源"
  的概念）。
- **取消的粒度是"每个 SSE 帧"**：`aiter_bytes()` 阻塞在网络读上时无法被打断，只能等
  下一块数据到达。要做"立即取消"，需要 S08 的任务取消 + 显式关闭连接的组合。
- **不发送 `tools: []`**：上游为 Anthropic-via-proxy 加了这条兼容；S03 目标端点不需要，
  但接代理时会缺。
- **compat 矩阵缺失**（P-14）：`enable_thinking`（Qwen）、`thinking: {type}`（zai）、
  `chat_template_kwargs`（vLLM）、`reasoning_details`（OpenRouter）都没做。
- **没有 token 预估**：`max_tokens` 直接取 `model.max_tokens`，不按上下文窗口钳制
  （上游 `clampMaxTokensToContext` 需要 `estimateContextTokens`，属 S15）。

---

## 5. 下一步

1. **S04 模型注册与凭证**：`Models` 把 `provider` 名映射到 Provider 实例，
   `AuthResolver` 补环境变量/配置文件；那时 `OpenAICompatConfig.api_key` 会退化成
   "显式覆盖"。同时把 `_apply_cost` 挪进 `models.py`（那里才是价目表的家）。
2. **compat 层按需生长**：先只做"接真实端点时必须的"（例如 Qwen 的
   `enable_thinking`），每加一项都配一条 PARITY 或一条"已对齐"的说明。
3. **S05 的 Agent Loop 会消费本切片的两个契约**：`done.message` 是唯一要落盘的助手
   消息；`toolUse` 停止原因意味着"下一回合要执行工具"。本切片已经保证这两点，
   S05 不需要再判断 `finish_reason`。
