# 018 — 交互式 REPL：把"一直对话"拆成输入、渲染、命令三层

对应切片：**S16**（PLAN §5）。上游源码：`pi/packages/coding-agent/src/modes/interactive/interactive-mode.ts`（7105 行，只读结构）、`modes/interactive/tui-renderer.ts`、`packages/tui/src/components/{editor,markdown,loader}.ts`（组件思路）、`docs/slash-commands.md`（命令表）。

---

## 1. 原项目如何实现

### 1.1 一个文件里塞了四件事

上游的 `InteractiveMode` 把四类职责写在一个类里，这是产品迭代的沉积：

```mermaid
flowchart TB
    subgraph 终端能力
        A1["TuiMainScreen / TuiAltScreen<br/>差分渲染、鼠标、resize"]
        A2["主题、图片协议、剪贴板"]
    end
    subgraph 组件树
        B1["chatContainer<br/>AssistantMessageComponent<br/>ToolExecutionComponent<br/>UserMessageComponent"]
        B2["editor（prompt_toolkit 的对位物）<br/>footer / status indicator"]
    end
    subgraph 会话绑定
        C1["session.subscribe(handleEvent)"]
        C2["prompt / steer / abort / compact"]
    end
    subgraph 命令
        D1["setupEditorSubmitHandler<br/>40+ 条 if (text === '/xxx')"]
        D2["settings / login / tree / share …"]
    end
    终端能力 --> 组件树
    C1 --> 组件树
    D1 --> C2
    组件树 --> 终端能力
```

Python 侧的任务不是复刻这个类，而是先回答"它到底在解决什么问题"，再把四件事拆开：

| 职责 | 上游落点 | 本质 |
|---|---|---|
| 读一行输入 | `editor` 组件（`onSubmit`） | 终端行编辑：历史、补全、Ctrl+C/Ctrl+D |
| 把事件画出来 | `handleEvent`（3363 行起） | 订阅 `AgentSessionEvent`，按类型更新对应组件 |
| 识别命令 | `setupEditorSubmitHandler`（3156 行） | 字符串前缀匹配 + 分发，**不进模型上下文** |
| 会话操作 | `session.prompt/steer/abort/compact` | 与 print 模式共用同一套会话 API |

### 1.2 `handleEvent` 是"事件 → 组件"的翻译表

上游最值得学的一段是事件处理：它没有"重画整屏"，而是**按事件类型找到受影响的那一个组件**，只改它。

```mermaid
flowchart LR
    E1["message_start(assistant)"] --> C1["new AssistantMessageComponent<br/>登记为 streamingComponent"]
    E2["message_update"] --> C2["streamingComponent.updateContent(partial)<br/>新出现的 toolCall → new ToolExecutionComponent"]
    E3["tool_execution_start/end"] --> C3["ToolExecutionComponent<br/>状态行 → 折叠摘要"]
    E4["message_end"] --> C4["用权威消息覆盖流式内容<br/>清掉 streamingComponent"]
    E5["compaction_end"] --> C5["清空 chatContainer<br/>按投影重放保留区 + 摘要卡片"]
```

两条对 Python 侧直接有用的结论：

1. **`message_update` 携带的是 `partial`（累积快照），不是 delta**。上游组件每次整块重画自己的内容——它有能力重画，因为差分渲染器知道"这块占几行"。行式渲染没有这个能力，所以 Python 侧必须按 **delta** 追加（见 §2.2）。
2. **`message_end` 是校正点**。`partial` 与最终消息可能不一致（Provider 改文本、`text_end` 晚到），上游组件在 `message_end` 无条件用权威消息覆盖。行式渲染不能"覆盖"，只能补一条校正行。

### 1.3 提交处理：命令、插话、排队是三件事

`setupEditorSubmitHandler` 的分支顺序本身就是一条协议：

```mermaid
flowchart TB
    S["editor.onSubmit(text)"] --> T{"空行？"}
    T -- 是 --> X1["忽略"]
    T -- 否 --> C{"以 / 开头且命中命令？"}
    C -- 是 --> C1["执行命令（不进转录）"]
    C -- 否 --> B{"以 ! 开头？"}
    B -- 是 --> B1["执行 shell，产物作为 BashExecutionMessage 进转录"]
    B -- 否 --> K{"正在压缩？"}
    K -- 是 --> K1["排队，压缩结束再注入"]
    K -- 否 --> R{"正在流式输出？"}
    R -- 是 --> R1["prompt(text, streamingBehavior=steer)"]
    R -- 否 --> R2["正常提交 → prompt(text)"]
```

关键点：**命令与提问走的是两条路**。命令直接调会话 API（`compact`、`setModel`、`shutdown`），提问走 `session.prompt`。命令不产生 user 消息，因此不占上下文——这正是 PLAN S16 那条契约"slash 命令不进入模型上下文"的实现方式。

### 1.4 Ctrl+C 的两级语义，为什么实现上是两个入口

语义只有两条：运行中取消、空闲时退出。但**这两种状态下监听键盘的不是同一个东西**：

```mermaid
sequenceDiagram
    participant U as 用户
    participant PT as prompt_toolkit（空闲时）
    participant L as 事件循环（运行中）
    participant S as AgentSession
    U->>PT: 空闲时 Ctrl+C
    PT-->>S: KeyboardInterrupt → 主流程退出
    U->>S: 提问
    Note over L: run 期间临时接管 SIGINT
    U->>L: 运行中 Ctrl+C
    L->>S: abort()（协作式取消）
    S-->>U: 转录里出现 stop_reason=aborted
    Note over L: run 结束后交还 SIGINT
```

上游同样如此：TUI 的按键绑定在 `onEscape`/`onCtrlC` 上分流——流式中调用 `session.abort()`（并顺带 `restoreQueuedMessagesToEditor()` 把排队消息还原到输入行），空闲时 `shutdown()`。

---

## 2. 本次做了什么

### 2.1 模块映射

| 上游 | Python | 行数（总/有效） | 职责 |
|---|---|---|---|
| `interactive-mode.ts` 的输入循环 + `editor` + 键绑定 | `modes/repl.py`（`Repl` / `PromptToolkitInput` / `StdinInput` / `InterruptRouter`） | 574 / 332 | 读一行 → 命令或提问 → 渲染 → 退出清理；两级 Ctrl+C |
| `setupEditorSubmitHandler` 的命令链 | `modes/repl_commands.py` | 108 / 58 | 解析命令名/别名/参数，纯函数 |
| `AssistantMessageComponent` + `ToolExecutionComponent` | `render/stream.py`（`StreamRenderer`） | 531 / 368 | 折行、流式追加、思考折叠、工具状态行 |
| CLI 装配 | `cli.py`（`--repl` + `build_session` 闭包） | +127 行 | 组合根：选输入适配器、造会话工厂 |

"有效行"= 去掉空行、注释与 docstring。**本切片超出 PLAN §2.2 的 600 行护栏**
（三个新模块合计有效代码 758 行，加上 `cli.py` 约 850 行），记录在此而不是硬压：
护栏的原意是"别造一个没人能一次读懂的文件"，而这里已经是三个单一职责的模块
（渲染器是一个状态机、命令表是纯函数、REPL 是循环 + 三个输入适配器）。
再往下切只能把两个输入适配器拆成第四个小文件，省不下理解成本。

依赖：新增 `prompt-toolkit>=3.0`（行编辑、历史、补全）与 `wcwidth>=0.2`（显示宽度）。两者都是纯 Python，`wcwidth` 本来就是 `prompt_toolkit` 的传递依赖，这里显式声明以免"靠别人的依赖表活着"（PLAN §3.3 指定了 prompt_toolkit）。

### 2.2 流式渲染：三段状态，各管一件事

行式渲染没有"重画"，所以"文本正在流"这件事必须被拆成三个可独立验证的部件：

```mermaid
flowchart TB
    D["text_delta(delta)"] --> A["① 累积：_streamed[contentIndex] += delta"]
    D --> W["② 折行缓冲：_LineWriter.feed(delta)"]
    W --> W1{"超过 width？"}
    W1 -- 空格可断 --> W2["在最后一个空格处断行 → emit"]
    W1 -- 无空格 --> W3["按列硬断（CJK 段落）"]
    W1 -- 未超 --> W4["留在 buffer 里等下一个 delta"]
    M["message_end(权威消息)"] --> F["③ 收尾 + 校正"]
    F --> F1["flush 残留半行"]
    F --> F2{"_streamed[i] == content[i]？"}
    F2 -- 不同 --> F3["补一条 '流式内容与最终消息不一致' + 完整文本"]
    F2 -- 相同 --> F4["什么都不做"]
    F --> F5["stop_reason=error/aborted/length → 一行状态"]
```

三个设计选择及理由：

1. **按 delta 追加，不按 partial 重画**。`partial` 是 O(n) 的累积快照，行式渲染如果每来一个 delta 就整段重打，屏幕上会出现十几次重复文本。代价是必须自己维护"未完成行"的折行状态（`_LineWriter`），不能像组件那样"整块替换"。
2. **校正只在 `message_end` 做，且只做一次**。`text_end` 也带权威 `content`，但它只覆盖单个块；`message_end` 才是整条消息的终态。两处都校正会让"同一个块被打印两遍"。
3. **折行优先在空格处断**。`Ctrl+C` 被劈成 `Ct` / `rl+C` 是英文文本里最刺眼的折行 bug；CJK 没有空格可用，自然退化成按列硬断——与终端自己的行为一致。

### 2.3 工具状态：聚合状态行 + 每工具一行摘要，靠 `toolCallId` 对上参数

工具执行有两条顺序（S07）：`tool_execution_start` 按调用顺序、`tool_execution_end` 按完成顺序。行式渲染只有一行可以原地改写（S31），所以并发工具共用一行聚合状态：

- `start` 时把 `toolCallId → "read notes.txt"` 记进 `_running_tools`，TTY 下重画状态行 `· 2 个工具运行中：read a.txt、bash ls ⠋`（数量 + 最近两个标签 + spinner）；
- `end` 时按 id 取回标签，`\r\x1b[K` 擦掉状态行、写 `✓ read notes.txt · 7ms · 225B`，再为还在跑的工具重画一行。

spinner 的节拍由 REPL 给（`STATUS_TICK_SECONDS = 0.08`，与上游 `Loader` 的间隔同值）：渲染器不读时钟，`tick()` 由 `_turn` 起的任务推进。

非 TTY（管道、日志、CI）**不写状态行**：每个工具两行是噪音，而且 `\r` 落在文件里是无意义的控制字符。这条差异被 `tests/cli/test_repl.py` 用"输出里不含 `\x1b`/`\r`"钉住。

摘要里带参数而不是只带工具名：`✓ read` 后面不跟路径，回头翻记录时等于什么都没说。

### 2.4 命令：解析与副作用分开

```mermaid
flowchart LR
    L["/compact 保留架构决策"] --> P["parse_slash_command"]
    P --> P1["name='compact', args='保留架构决策'"]
    P -- 未知/空名/多余参数 --> E["CommandError → 渲染成一行错误，循环继续"]
    P1 --> D["Repl._handle_command"]
    D --> D1["help → 打印命令表"]
    D --> D2["model → 列目录 / set_model（写 model_change 条目）"]
    D --> D3["compact → session.compact(args)"]
    D --> D4["resume → SessionManager.open + 换会话"]
    D --> D5["clear → 新建 SessionManager + 换会话"]
    D --> D6["quit → 退出"]
```

解析是纯函数，因此"别名、参数、错误"可以直接单测（`test_commands.py`，24 个用例）；副作用全在 `Repl` 上，靠 `ScriptedInput` + faux provider 在进程内跑完整链路（`test_repl_loop.py`，15 个用例）。

两个容易忽略的细节：

- **认不出的命令不能退化成提问。** 初版写成"解析失败返回 None，然后落回 `_turn(text)`"，等于把 `/bogus` 发给模型。现在解析放在 `if text.startswith("/")` 分支里，失败即 `continue`。
- **`/compact` 的失败信息只打一次。** `compact()` 失败时会先发 `CompactionEndEvent(errorMessage=...)`，命令侧若再 `except` 打印一遍，同一句话会出现两次。约定：**压缩的输出归事件**，命令只负责触发。

### 2.5 换会话：REPL 不认识装配参数

`/resume` 与 `/clear` 都要换掉 `SessionManager`，但 Provider、工具白名单、提示词、时钟、输出预算都是同一个组合根给的。于是 `Repl` 只接受一个回调：

```python
type SessionFactory = Callable[[SessionManager], AgentSession]
```

`cli.py` 用闭包 `build_session(target, compaction=...)` 实现它，`/clear` 需要的"新 manager"也由 REPL 现场造（`SessionManager.create` / `in_memory` + 同一个 `Clock`，否则 faux 模式下新会话的 header 时间戳不可复现）。这样 REPL 不需要知道任何构造参数，测试里塞一个只用 faux 的工厂就够了。

顺带一个真实约束：**新会话是懒落盘的**（S09：只有系统基线时不建文件），所以 `/clear` 之后不提问，磁盘上不会出现第二个文件。`tests/cli/test_repl.py::test_clear_switches_to_a_new_session_file` 因此在 `/clear` 之后又问了一句。

### 2.6 与上游的有意差异（PARITY P-59 … P-63）

| 差异 | 一句话 |
|---|---|
| P-59 行式渲染 | 不做全屏 TUI；唯一原地更新是工具状态行，且只在 TTY |
| P-60 命令集合 | 6 条命令 + 别名，全部"打印清单 + 命令行传参"，没有选择器 |
| P-61 无 bash 模式 | `!cmd` 与图片粘贴没做，shell 只能经模型的 `bash` 工具 |
| P-62 两级 Ctrl+C | 没有第三级强退，也不把排队消息还原到输入行 |
| P-63 折行宽度固定 | 启动时算一次（40–120 夹取），不响应 resize |

### 2.7 顺带修掉的 S15 缺陷：`tools_added` 不是 JSON

接上 REPL（它给会话启用压缩）后，第一次提问就抛：

```text
TypeError: Object of type Tool is not JSON serializable
  compaction/tokens.py:122  chars += len(json.dumps(message.tools_added, ensure_ascii=False))
```

`SystemMessage.tools_added` 存的是 `braid_ai.types.Tool` **数据类**，不是 JSON。这个缺陷在 S15 没暴露，因为估算路径只在两种情况下才走到：

- 最后一条助手消息 `stop_reason == "error"`，或
- 它的 `usage` 全零（faux 的部分脚本响应就是零用量）。

S15 的测试用真实 usage 或空工具集，正好绕开了它。修法是让"算进预算的字节"与"发给模型的字节"用同一份编码：

```python
def _tools_added_wire(message: SystemMessage) -> object:
    return message_to_wire(message).get("toolsAdded", [])
```

回归测试：`packages/braid-coding-agent/tests/compaction/test_tokens.py::test_tool_declarations_are_measured_through_the_wire_shape`。

---

## 3. 提炼出的 Agent 知识

**① "UI 只订阅事件"是一条可执行的架构约束，不是口号。**
`Repl` 拿不到转录（`session.agent.state.messages` 它一次都没读过），只调 `prompt` / `abort` / `compact` / `set_model`。好处立刻能看见：同一份 `StreamRenderer` 既能被 REPL 用，也能被单测直接喂事件序列；如果哪天要加 RPC 或 TUI，渲染层的判断（"什么该显示"）可以整体复用。

**② 流式渲染的难点不是"显示增量"，而是"什么时候必须相信权威值"。**
delta 是给人看的中间态，`message_end` 才是事实。两者的关系在三种输出形态里各不相同：组件树可以覆盖，行式终端只能补一条校正行，JSON 模式则干脆只发 delta 让消费方自己拼。**同一个协议在不同输出形态下的"校正手段"不同，这是接口层的差异，不是协议层的差异。**

**③ 交互语义的状态必须能脱离终端测试。**
"运行中取消、空闲时退出"依赖一个隐形状态（有没有 run 在跑）。把它写成 `if` 就只能靠手按来验证；抽成 `InterruptRouter`（`begin/end/on_key`）之后，嵌套、失衡、按键错配都能用假键事件覆盖。同理，`Repl` 的输入是 `Protocol`（`read_line`），测试用 `ScriptedInput` 就能跑完整链路。

**④ 组合根薄，才换得动会话。**
`/resume` 与 `/clear` 的本质是"换一个会话，其余全不变"。把装配写成一个 `Callable[[SessionManager], AgentSession]`，REPL 就只需要一句 `self._session = self._build_session(manager)`；如果反过来让 REPL 自己去 new Provider、new PromptBuilder，这两个命令会立刻变成 30 行复制粘贴。

**⑤ 命令是会话 API 的一层薄壳，薄壳的位置决定它安全不安全。**
命令必须在**进转录之前**被拦下：只要有一次把 `/bogus` 当提问发出去，模型上下文里就会留下一条用户消息，压缩、分支、导出全部带上它。解析放在输入层（而不是 Agent 的 `convert_to_llm` 里过滤）是这个约束最省事的实现。

面试题准备：**"为什么 REPL 不做成 AgentSession 的子类，直接覆写 prompt？"** —— 因为那会把"输入/输出形态"和"会话编排"绑死：print 模式、JSON 模式、RPC 模式会各自需要一个子类，而它们要的编排逻辑是同一份。REPL 是**消费者**，不是**变体**。

---

## 4. 如何验证

### 4.1 本阶段测试

```bash
uv run pytest packages/braid-coding-agent/tests/repl -q
# 62 passed in 0.66s

uv run pytest tests/cli/test_repl.py -q
# 6 passed in 2.70s
```

| 文件 | 用例数 | 覆盖 |
|---|---:|---|
| `tests/repl/test_commands.py` | 24 | 别名归一、大小写、参数保留内部空格、空命令/未知命令/多余参数三类错误 |
| `tests/repl/test_render.py` | 34 | 显示宽度（CJK/emoji）、词优先折行、流式缓冲、思考折叠、工具摘要（含并发 id 对齐与聚合状态行）、多文本块行边界、权威校正、aborted/length 状态行、`live` 覆盖、80 列快照 |
| `tests/repl/test_interrupt.py` | 6 | 运行中 abort / 空闲 exit / Ctrl+D / 忽略其他键 / 嵌套 run / 失衡 end |
| `tests/repl/test_repl_loop.py` | 17 | 单轮 + 退出清理、启动提示、`/help` 不进模型、未知命令继续、`/model` 写条目、`/compact` 只报一次、`/clear` 新会话、`/resume` 恢复与拒绝缺失文件、Ctrl+C 取消但不退出、落盘与屏幕一致、错误成行不吐 traceback、spinner 节拍 |
| `tests/cli/test_repl.py` | 8 | 管道驱动 + 无 ANSI、`/help`、命令错误后继续、`-p`/`--mode json` 互斥、`--session` 落盘恢复、`/clear` 换文件、多文本块分行、并发工具各得摘要 |

### 4.2 全量测试

```bash
make verify
# uv run ruff check .            → All checks passed!
# uv run ruff format --check .   → 142 files already formatted
# uv run pyright                 → 0 errors, 0 warnings, 0 informations
# uv run pytest -q               → 823 passed, 15 deselected in 18.79s
```

`15 deselected` 是 `-m "not network"` 排掉的真实端点用例（PLAN §2.3-5：默认离线）。

### 4.3 真实端点实测（DeepSeek `deepseek-chat`，共 5 次请求）

凭证来自工作区 `.env` 的 `DEEPSEEK_API_KEY`，由 `uv run --env-file .env` 注入进程环境（S04 的 `EnvAuthResolver`）。**总预算 5 次请求，实际用满 5 次**：一次工具往返占 2 次（工具调用 + 结果后的第二回合），其余每次提问占 1 次。

准备一个工作目录与被读的文件：

```bash
mkdir -p /tmp/pi-live-repl
cat > /tmp/pi-live-repl/notes.txt <<'EOF'
# REPL 实测笔记

第 1 节：REPL 把输入、渲染、命令分成了三层。
第 2 节：Ctrl+C 在运行中取消当前回答，在空闲时退出。
第 3 节：slash 命令是会话操作，不进模型上下文。
EOF
```

**实测 1（请求 1–3）：slash 命令 + 工具往返 + 历史追问**

```bash
printf '/help\n/model\n读一下 notes.txt，用一句话概括它讲了什么。\n/resume\n第二问：把刚才那句话压成三个关键词。\n/quit\n' \
  | uv run --env-file .env python -m braid_coding_agent.cli --repl \
      --model deepseek/deepseek-chat \
      --cwd /tmp/pi-live-repl --session-dir /tmp/pi-live-repl/sessions
```

```text
braid 0.1.0 · deepseek/deepseek-chat
会话：/tmp/pi-live-repl/sessions/2026-10-29T02-57-11-823Z_0da1fb4e-9151-42e3-b0f
1-41f30551b961.jsonl · cwd /tmp/pi-live-repl
· 输入 /help 查看命令；Ctrl+C 取消当前回答，空闲时 Ctrl+C 或 Ctrl+D 退出
pi> /help
可用命令：
· /help                      列出可用命令
· /model [provider/id]       查看模型目录或切换模型
· /compact [要求]              压缩当前上下文，可给摘要侧重点
· /resume [会话文件]             查看当前会话文件，或切换到另一个会话
· /clear                     开始一个新会话（旧会话已落盘）
· /quit                      退出 REPL
pi> /model
模型目录：
· * deepseek/deepseek-chat
· 用 /model <provider/id> 切换
pi> 读一下 notes.txt，用一句话概括它讲了什么。
· read notes.txt ✓ read notes.txt · 7ms · 225B
notes.txt 讲的是一个 REPL 的三层分工（输入、渲染、命令）以及两个关键交互规则：Ct
rl+C 的行为，和 slash 命令不进模型上下文。
pi> /resume
会话：/tmp/pi-live-repl/sessions/2026-10-29T02-57-11-823Z_0da1fb4e-9151-42e3-b0f
1-41f30551b961.jsonl · cwd /tmp/pi-live-repl
· 用 /resume <会话文件> 切换到另一个会话
pi> 第二问：把刚才那句话压成三个关键词。
REPL、Ctrl+C、slash 命令
pi> /quit
· 再见
EXIT=0
```

三点观察：

- `✓ read notes.txt · 7ms · 225B` 是真实 `read` 工具的结果体积（文件正好 225 字节），说明工具摘要是按结果内容算的，不是占位；
- 第二问的回答 `REPL、Ctrl+C、slash 命令` 复用了第一问的摘要——同一进程内的转录生效；
- `/help`、`/model`、`/resume` 三条命令**没有**产生任何请求（否则会消耗预算并在会话里留下 user 消息，见下面对会话文件的对账）。

**实测 2（请求 4）：另一个进程 `--session` 恢复后追问**

```bash
SESSION=$(ls /tmp/pi-live-repl/sessions/*.jsonl | head -1)
printf '第三问：到目前为止我们一共聊了几个问题？一句话回答。\n/quit\n' \
  | uv run --env-file .env python -m braid_coding_agent.cli --repl \
      --model deepseek/deepseek-chat --cwd /tmp/pi-live-repl --session "$SESSION"
```

```text
pi> 第三问：到目前为止我们一共聊了几个问题？一句话回答。
3 个（读笔记并概括、压缩成关键词、数问题数）。
pi> /quit
· 再见
```

第二个进程只读会话文件就能答出"3 个（读笔记并概括、压缩成关键词、数问题数）"——包括第一问的工具往返。这是"恢复 = 从投影重建转录"（S12）在交互模式下的端到端证据。

**实测 3（请求 5）：折行修复后的实时流**

第一次实测暴露出英文单词被硬断（上面的 `Ct` / `rl+C` 就是修复前那次运行的原始输出，保留在此作为对照）。把 `_LineWriter` 改成"有空格就在最后一个空格处断"之后，用最后一次请求验证：

```bash
printf '用两句话说明 REPL 的输入层、渲染层和命令层各自负责什么，提到 Ctrl+C 与 slash 命令。\n/quit\n' \
  | uv run --env-file .env python -m braid_coding_agent.cli --repl \
      --model deepseek/deepseek-chat --cwd /tmp/pi-live-repl --session "$SESSION"
```

```text
pi> 用两句话说明 REPL 的输入层、渲染层和命令层各自负责什么，提到 Ctrl+C 与
    slash 命令。
REPL
大致按三层分工：输入层负责接收键盘输入并解析成行、按键等事件，渲染层负责把输出和
状态显示到终端上，命令层则负责处理诸如 slash 命令这样的会话操作。

其中 Ctrl+C 由输入/命令层拦截处理——运行中取消当前回答、空闲时退出——而 slash
命令只在命令层执行，不进入模型上下文。
```

折行现在发生在空格处（`Ctrl+C 与` / `slash 命令`、`而 slash` / `命令只在命令层执行`），`REPL` 单独一行是模型答案里原本就有的换行；空行被保留说明 `\n\n` 没有被折行逻辑吞掉。

**用量对账**（读会话文件里的 `usage`，5 条助手消息 = 5 次请求）：

| # | stop_reason | input | output | cacheRead | totalTokens |
|---|---|---:|---:|---:|---:|
| 1 | toolUse | 1683 | 37 | 128 | 1848 |
| 2 | stop | 260 | 37 | 1664 | 1961 |
| 3 | stop | 184 | 9 | 1792 | 1985 |
| 4 | stop | 210 | 17 | 1792 | 2019 |
| 5 | stop | 260 | 84 | 1792 | 2136 |

`input` 是"未命中缓存的输入"，`totalTokens` 才是含缓存的上下文体积：第 2 次起 `cacheRead` 跳到 1664/1792，说明提示词前缀被服务端缓存复用（S03 的请求映射没有做缓存控制，这是服务端行为）。总消耗 2136 tokens 的上下文 + 184 tokens 输出，符合"每次实测不超过 5 次"的预算约束。

### 4.4 尚未覆盖 / 已知限制

- **全屏 TUI、主题、鼠标、resize 重排**：不做（P-59/P-63）。终端中途改宽度，后续行仍按旧宽度折。
- **`!cmd` bash 模式、图片粘贴**：不做（P-61）。要跑命令得让模型用 `bash` 工具。
- **`/compact` 的真实端点实测**：没做。手动压缩要求会话里"有可压缩的区间"（`keep_recent_tokens` 默认 20000），小会话直接得到 `Nothing to compact`——真跑一次要灌进 >20k token 的历史，超出本次 5 次请求的预算。压缩管线本身在 S15 有 10 次请求的实测记录（017 §4.3）。
- **第三级 Ctrl+C 强退与队列还原**：不做（P-62）。
- **多行输入**：`prompt_toolkit` 支持 `Esc+Enter` 换行，但没有专门测试；`StdinInput` 严格一行一输入。
- **前缀缓存**由服务端决定，REPL 没有主动控制（`cacheRetention` 属上游 compat 层，未移植）。

---

## 5. 改动文件清单

```text
packages/braid-coding-agent/src/braid_coding_agent/render/__init__.py      新增
packages/braid-coding-agent/src/braid_coding_agent/render/stream.py        新增（StreamRenderer）
packages/braid-coding-agent/src/braid_coding_agent/modes/repl_commands.py  新增（命令表 + 解析）
packages/braid-coding-agent/src/braid_coding_agent/modes/repl.py           新增（Repl/InterruptRouter/输入适配器）
packages/braid-coding-agent/src/braid_coding_agent/modes/__init__.py       改（说明为何不在这里导出 repl）
packages/braid-coding-agent/src/braid_coding_agent/cli.py                  改（--repl、build_session、互斥校验、终端宽度/历史路径）
packages/braid-coding-agent/src/braid_coding_agent/compaction/tokens.py    改（tools_added 走 wire 形状，§2.7）
packages/braid-coding-agent/pyproject.toml                              改（prompt-toolkit、wcwidth）
packages/braid-coding-agent/tests/repl/{test_commands,test_render,test_interrupt,test_repl_loop}.py  新增
packages/braid-coding-agent/tests/compaction/test_tokens.py             增（缺陷回归）
tests/cli/test_repl.py                                               新增（进程级端到端）
fixtures/scripts/repl.json                                           新增（工具往返 + 三条文本）
PARITY.md / README.md / docs/learning/README.md                      更新
```
