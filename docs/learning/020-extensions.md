# 020 — 扩展机制：让第三方代码在不修改内核的前提下加能力

对应切片：**S18**（PLAN §5）。上游源码：`pi/packages/coding-agent/src/core/extensions/types.ts`（2308 行）、`runner.ts`（1565 行）、`loader.ts`（879 行）、`index.ts`（225 行），文档 `docs/extensions.md`（400 行），示例 `examples/extensions/*`。

---

## 1. 原项目如何实现

### 1.1 一个扩展的完整生命周期

上游把"扩展"定义成一个**装载期工厂 + 注册表**：工厂拿到 `ExtensionAPI`，把工具、命令、事件处理器写进属于自己的记录里；分发器按加载顺序调用它们。

```mermaid
flowchart TD
    Start["进程启动"] --> Scan["扫描扩展目录 / --extension 参数"]
    Scan --> Load["loadExtension：<br/>jiti 导入模块，取 default factory"]
    Load --> Activate["factory(pi: ExtensionAPI)"]
    Activate --> Reg{"注册了什么？"}
    Reg -->|"pi.on(event, h)"| H["ext.handlers: Map&lt;event, Handler[]&gt;"]
    Reg -->|"pi.registerTool(t)"| T["ext.tools: Map&lt;name, RegisteredTool&gt;"]
    Reg -->|"pi.registerCommand(n, o)"| C["ext.commands: Map&lt;name, RegisteredCommand&gt;"]
    Reg -->|"抛异常"| Err["记入 LoadExtensionsResult.errors<br/>该扩展不进运行时"]
    H --> Runner["ExtensionRunner"]
    T --> Runner
    C --> Runner
    Runner --> Run["AgentSession 挂钩后开始跑"]
```

三个值得停下来的细节：

- **装载期与运行期是两个世界**。`ExtensionRuntime` 的动作方法（`sendMessage`、`appendEntry`、`setActiveTools`…）在 `bindCore()` 之前是"一调就抛"的桩——因为装载扩展的时候会话可能还不存在。`loader.ts:162` 的错误文本直接写着 `Action methods cannot be called during extension loading`。
- **注册表长在扩展身上**。`Extension` 记录（`types.ts:2272`）持有 `handlers` / `tools` / `commands` 等几张 Map，`ExtensionAPI` 的注册方法只是往这些 Map 里写。卸载扩展 = 把这条记录摘掉，它注册的一切一起消失。
- **分发前先拍快照**。`snapshotEventHandlers`（`runner.ts:276`）把"这一轮要调的处理器"先复制出来，处理器在分发过程中再注册、再取消，都不影响当前这一轮。

### 1.2 分发：同一批处理器，七种不同的"结果怎么用"

`ExtensionRunner.emit*` 是一组形状相似但语义不同的函数。它们共享"按顺序调用、异常收成 `ExtensionError`"的骨架（`emit()`，`runner.ts:1096`），差别只在**返回值如何参与决策**：

| 方法 | 语义 | 结果如何合并 |
|---|---|---|
| `emit` | 观察 | 忽略返回值 |
| `emitContext` | 链式变换 | 每个处理器看到前一个的输出；系统消息由 Pi 保管、事后放回 |
| `emitBeforeAgentStart` | 逐节合并 | `systemPromptOptions` 可变对象；返回 `systemPrompt` 则整段替换 |
| `emitToolCall` | 闸门 | 任一 `block: true` 立即返回；**不捕获异常**（见 1.3） |
| `emitToolResult` | 字段级覆盖 | 逐字段覆盖，覆盖 `content` 未给 `structuredContent` 时后者作废 |
| `emit`（`session_before_*`） | 闸门 + 结果 | `cancel: true` 立即返回 |
| `emitBoundary` | 可行动边界 | 累积 `entries` 草稿与 `continue` 决定 |

工具钩子与会话的接线在 `agent-session.ts:652`（`_installAgentToolHooks`）：会话把 `agent.beforeToolCall` / `agent.afterToolCall` 整个换成自己的两个箭头函数，箭头函数再转发给 runner。注释里写明这样做的理由——回调在执行期读 `this._extensionRunner`，扩展重载时换 runner 无需重装钩子。

### 1.3 错误隔离不是一刀切

`docs/extensions.md` 的 "Errors and cleanup" 一节只有两句话，却是整个扩展机制最重要的设计决定：

> Pi reports handler errors and continues where possible. A `tool_call` handler failure blocks the tool as a fail-safe.

即：**观察与变换失败可以继续，闸门失败必须挡下**。`emitToolCall` 连 try/except 都没有——异常直接抛到会话层，`_beforeToolCall`（`agent-session.ts:658`）再把它变成一条失败的工具结果。对比 `emitContext` 里每个处理器独立 try/except、失败后继续下一个：

```mermaid
flowchart TD
    E["分发事件"] --> Kind{"这个钩子是闸门吗？"}
    Kind -->|"tool_call / user_bash"| Gate["异常 → 向上抛<br/>会话转成失败结果<br/>（fail closed）"]
    Kind -->|"context / agent_end / …"| Observe["异常 → ExtensionError<br/>继续下一个处理器"]
    Gate --> Done["主流程继续"]
    Observe --> EmitErr["onError 监听方 + 日志"]
    EmitErr --> Done
```

其余路径的失败同样有明确归属：`session_before_compact` 的处理器抛异常 → 记一条错误、照常压缩（`agent-session.ts:2856` 只在 `result?.cancel` 时中止）；`user_bash` 的处理器抛异常 → 整条命令不执行（它本来就是闸门）。

### 1.4 `before_agent_start`：提示词是结构化数据

`BeforeAgentStartEvent`（`types.ts:932`）带两个东西：只读的 `systemPrompt`（由当前 `systemPromptOptions` 现场渲染）与**可变的** `systemPromptOptions`。处理器改 sections / selectedTools，后面排队的处理器看到的是改过之后的；只有返回 `systemPrompt` 字符串才走"整段替换"（`forceSystemPrompt`），而且转录里记录的仍是结构化 sections，只有发给 Provider 的文本被替换。

这就是上游"扩展改提示词"的全部：提示词不是一段字符串，而是一组有名字的分节——这与 S11 在 Python 侧已经建立的模型完全一致。

### 1.5 `context` 的两相与系统消息保管

`emitContext`（`runner.ts:1305`）先 `structuredClone(messages)`，然后分红两相：

- `context`：处理器只见非系统消息；返回后 `restoreSystemMessages` 判断"返回的列表和进来的一样吗"，不一样才把 `getCurrentSystemMessage` 重放出来的那一条放回最前面；
- `context_with_system`：拿到完整转录（含系统消息），返回什么发什么——但有守卫：把首条系统消息弄丢会记一条错误。

两相分开的理由写在 `types.ts:880` 的注释里：让"只改对话"的处理器不必小心翼翼地保住提示词，也让"必须重写整条请求"的扩展有合法通道。S18 只取第一相（理由见 §2.4）。

---

## 2. 本次做了什么

### 2.1 文件映射

| 上游 | Python | 说明 |
|---|---|---|
| `extensions/types.ts`（公开面） | `braid_coding_agent/extensions/api.py` | 事件/结果类型、`ExtensionAPI`、`ExtensionRuntime` |
| `extensions/loader.ts`（装载 + API 工厂） | `extensions/runner.py`（`load` / `load_module`） | 按文件路径导入，模块级 `activate(api)` |
| `extensions/runner.ts`（分发） | `extensions/runner.py`（`emit*` 六个方法） | 快照分发、错误隔离 |
| `agent-session.ts:652`（工具钩子接线） | `session/agent_session.py`（`_install_tool_hooks`） | 会话持有这两个钩子 |
| `agent-session.ts:1935`（before_agent_start） | `agent_session.py`（`_prepare_prompts`） | 分节补丁并入既有差分 |
| `agent-session.ts:2856`（压缩闸门） | `agent_session.py`（`_request_extension_compaction`） | 手动与自动压缩共用 |
| `json-event.ts`（`extension_error`） | `modes/json_mode.py` | 新增一个 wire 事件 |
| `modes/interactive`（扩展命令） | `modes/repl.py` + `repl_commands.py` | 解析表接受额外命令 |

### 2.2 七个事件、三条规则

只建模 PLAN 指定的 7 个事件：`before_agent_start` / `context` / `before_tool_call` / `after_tool_call` / `session_before_compact` / `agent_end` / `session_shutdown`。分发层的三条规则：

1. **顺序 = 加载顺序**（扩展间）+ 注册顺序（扩展内），跨扩展同名工具/命令先到先得；
2. **异常收成 `ExtensionError`**，继续下一个处理器；`before_tool_call` 例外——失败即阻断，返回一条带原因的 `BeforeToolCallResult(block=True)`；
3. **返回值是建议**：处理器拿到的是副本（消息列表、工具结果字段），改动必须通过返回值回到内核。

与上游的一个行为差异要明确记录：上游 `emitToolCall` 让异常**穿透**到会话层再变成失败结果；本实现在 runner 里就地收口成 `block=True` 并同时发 `extension_error`。语义相同（工具不执行、模型看到原因），但异常不再跨越包边界，`extension_error` 也因此多了一条可观察的记录。

### 2.3 装载期失败就地报错

上游把装载失败记进 `LoadExtensionsResult.errors` 并继续装其余扩展。本实现让 `load()` 直接抛 `ExtensionLoadError`，CLI 转成退出码 1。理由："配置里写了一个跑不起来的扩展"没有合理的降级形态——带着半个扩展运行，用户会以为能力已经生效。运行期失败才是被隔离的对象。这条与 SOUL 的 fast-fail 约定一致，与上游的差异记在 PARITY P-70。

### 2.4 与上游的取舍（全部记录在 PARITY P-68 至 P-72）

| 决定 | 上游 | 本实现 | 代价 |
|---|---|---|---|
| `context` 两相 | `context` + `context_with_system` | 只有 `context` 一相 | 需要"请求级重写整条转录"的扩展做不了；当前没有这样的扩展 |
| 提示词改动 | sections 或整段 `forceSystemPrompt` | 只有逐节补丁 | 无法在单次请求里整体换提示词；转录与请求保持同构（S11 的约束）反而更严 |
| 命令重名 | 生成 `name:2` 调用名 | 先到先得 + 一条 `extension_error` | 重名时用户看不到第二个扩展的命令 |
| 事件集合 | 40+ | 7 | provider/UI/资源类扩展无法编写；每类都依赖本仓库没有的层 |
| `add_context` | 无此 API（PLAN 草图有） | 未建模 | `before_agent_start` 返回 `message` 与 `context` 处理器已覆盖注入场景 |

### 2.5 会话接线的关键点

```mermaid
flowchart LR
    subgraph session["AgentSession（S18 新增的四处接线）"]
        R1["_refresh_tools<br/>prompt() 开头：扩展工具并入可执行集合"]
        R2["_prepare_prompts<br/>before_agent_start → 分节补丁"]
        R3["_install_tool_hooks<br/>before/after 钩子直连 runner"]
        R4["_install_extension_context<br/>包装 transform_context"]
    end
    R1 -->|"工具声明差异"| LC["declare_tool_changes（S11）<br/>循环自己算，不在这里重复"]
    R2 -->|"sections"| PB["PromptBuilder.patch_for(sections=…)"]
    R3 --> RUN["ExtensionRunner"]
    R4 --> PROJ["会话投影（S15）在前，扩展在后"]
```

三个容易被问"为什么"的顺序：

- **扩展工具在 `prompt()` 开头刷新**，不在注册那一刻。工具集变化必须发生在两次请求之间；执行途中改，本回合已发出的调用可能指向刚被卸载的工具。声明差异由 `declare_tool_changes` 在请求前算，会话层不重复算（否则同一回合出现两条互相覆盖的工具补丁）。
- **`context` 包装 `transform_context`**，压缩（S15）的投影在里层、扩展在外层——扩展看到的是模型即将看到的那份对话。
- **`agent_end` 先给扩展、再给会话订阅者**，与上游 `_emitExtensionEvent` 的顺序一致：扩展的 `agent_end` 处理器属于这次 run，`is_streaming` 要等它们跑完才复位。

---

## 3. 提炼出的 Agent 知识

1. **扩展点分三类，合并成一个"hook"概念必然失控。** 观察（可以丢）、变换（必须串行、必须说清改了哪个字段）、注册（发生在装载期）的生命周期与并发约束完全不同。上游用 40 个事件 + 一张"handler composition"表来约束，本实现用 7 个事件 + 结果类型的 `isinstance` 校验。
2. **失败隔离要按"这个钩子替谁做决定"分级。** 观察失败继续、变换失败跳过、闸门失败挡下（fail closed）。把所有失败都吞掉的结果是：权限扩展坏掉时，本该被拦的命令全部放行。
3. **"通过 API 而不是继承"的本质是把能力变成数据。** 继承让内核和扩展共享一个类型层次，注册让两者只共享一张表。谁注册了什么、谁卸载了什么，都是可查询的数据——这正是 Agent Harness 需要"能力可审计"的原因。
4. **装载期与运行期是两个世界。** 注册发生在会话存在之前，动作必须在会话绑定之后才可用。上游用"未绑定就抛错的桩"，本实现用 `None` 动作 + 运行期报错——两种写法守同一条规则：扩展不能在错误的时机拿到会话。
5. **错误隔离不等于静默。** 每条被隔离的失败都要同时进事件流（用户可见）与日志（排查可用）。只有日志，非交互模式下没人看；只有事件，进程退出后痕迹消失。
6. **扩展注册的工具必须走同一条执行管线。** 本实现里这是"免费"成立的：扩展工具只是往 `agent.state.tools` 里多放一个 `AgentTool`，参数校验、`before/after` 钩子、声明差异全部复用。任何"扩展工具绕过校验"的设计都会在权限模型上撕开口子。

---

## 4. 如何验证

### 4.1 离线契约测试（26 项）

```bash
uv run pytest packages/braid-coding-agent/tests/extensions -q
```

```text
..........................                                               [100%]
26 passed in 0.54s
```

三组测试文件：`test_api.py`（注册面：订阅撤销、工具/命令校验、跨扩展同名先到先得并报错、卸载、装载失败、错误类型校验）、`test_hooks.py`（分发语义：加载顺序、同节冲突、`context` 丢不掉提示词、错误隔离、拦截、结果改写、观察事件、消息追加）、`test_session.py`（会话接缝：扩展工具真的可调用、卸载后声明消失、提示词分节进请求、`extension_error` 事件、压缩取消、扩展接管摘要、`append_entry` 持久化）。

### 4.2 反向实验：删掉防护，确认测试真的会红

四组"删掉机制看哪个测试变红"的实验（结果即机制必要性证据）：

| 实验 | 改动 | 结果 |
|---|---|---|
| 去掉 `context` 的系统消息还原（`_restore_system_messages` 直接返回 `list(returned)`） | 提示词丢失 | `test_context_handler_cannot_drop_the_prompt` 失败：`system_text=''` |
| `before_tool_call` 失败不阻断（返回 `None`） | fail-closed 失效 | `test_before_tool_call_handler_failure_blocks_the_call` 失败：工具被执行了 |
| `_effective_tools` 不合并扩展工具 | 工具不进可执行集合 | 5 个测试失败（声明、调用、拦截、改写、卸载全部依赖它） |
| 忽略扩展的压缩取消（`result.cancel` 时不抛） | 闸门失效 | `test_compaction_can_be_cancelled_by_an_extension` 失败：压缩照常完成 |

全部改动已还原，恢复后 26 项全绿。

### 4.3 离线示例

```bash
uv run python examples/s18_extension.py
```

四个扩展（工具 + 提示词规则 + 拦截 + 故意坏掉的），8 条检查全部通过，末尾输出：

```text
  ✓ 工具声明里出现扩展注册的 shell
  ✓ 提示词里出现扩展加的 <team_rules>
  ✓ 拦截记录里出现被挡下的命令
  ✓ 模型收到的工具结果是失败且带原因
  ✓ 坏扩展产生了 extension_error
  ✓ 回答仍然产生
  ✓ shell 不再出现在声明里
  ✓ 转录里多了一条工具移除补丁

请求次数: 6，拦截次数: 1，隔离错误: 12
全部检查通过。
```

### 4.4 真实端点实测（DeepSeek，3 次请求，限额 5 次以内）

凭证来自工作区 `.env`（`DEEPSEEK_API_KEY`，经 `uv run --env-file .env` 注入进程环境）。三次实测覆盖三条链路：扩展工具被真实模型调用、扩展提示词被遵守、扩展拦截真实工具调用。

**实测 1 —— 扩展注册的工具被真实模型调用：**

```bash
uv run --env-file .env python -m braid_coding_agent.cli \
  -p "现在几点？请调用 now 工具查询后告诉我。" \
  --model deepseek/deepseek-chat \
  --extension examples/extensions/clock_tool.py --no-session
```

```text
现在是 **2026年10月29日 14:30（+08:00）**，也就是下午两点半。（注意：这是工具返回的固定演示值）
```

模型在第 1 次请求里看到扩展声明的 `now` 工具并发起调用，工具执行返回固定时间，第 2 次请求把结果带回回答——扩展工具与内置工具走的是同一条执行管线。

**实测 2 —— 扩展改的提示词被遵守：**

```bash
uv run --env-file .env python -m braid_coding_agent.cli \
  -p "用一句话介绍什么是会话树。" \
  --model deepseek/deepseek-chat \
  --extension examples/extensions/style_rules.py --no-session
```

```text
会话树是 Claude Code 中按时间顺序管理对话历史的一种结构，把每次对话及分支记录成树状节点，便于回溯和切换不同的对话上下文。

回答完毕。
```

`before_agent_start` 注入的 `<team_rules>` 要求回答以"回答完毕"结尾，模型照做——扩展的提示词分节真的进了这次请求。

**实测 3 —— 扩展拦截真实工具调用：**

```bash
uv run --env-file .env python -m braid_coding_agent.cli \
  -p "现在几点？请调用 now 工具查询。" \
  --model deepseek/deepseek-chat \
  --extension examples/extensions/clock_tool.py \
  --extension examples/extensions/block_now.py --no-session
```

```text
查询时间的请求被拦截了，工具返回：

> 现在禁止查询时间（演示拦截）

因此我无法获取当前时间。
```

`before_tool_call` 把调用挡下，工具未执行，模型收到失败结果并向用户解释原因——闸门在真实模型下同样生效。

**附：装载失败快速退出**（无真实请求）：

```bash
uv run python -m braid_coding_agent.cli -p "x" --model faux/faux-1 \
  --script fixtures/scripts/hello.json --extension /nope/missing.py --no-session
```

```text
braid: 扩展文件不存在: /nope/missing.py
exit=1
```

### 4.5 全量验证

```bash
make verify   # ruff check + ruff format --check + pyright + pytest
uv run pytest -q
```

```text
883 passed, 16 deselected in 21.47s
0 errors, 0 warnings, 0 informations   （pyright）
All checks passed!                     （ruff check / format --check）
```

### 4.6 尚未覆盖

- 扩展与 REPL 的命令补全只接了候选列表，未测 `PromptToolkitInput` 的补全行为（需要 TTY）。
- 扩展加载后的"重载"（upstream `ctx.reload()`）未建模：`unload` + 重新 `load` 可以达到同等效果，但不会保留旧扩展的处理器快照语义。
- `session_before_compact` 的处理器抛异常时"记一条错误、照常压缩"没有专门测试（分发层的通用行为由 `test_api.py` 的类型校验与 `test_hooks.py` 的隔离测试覆盖）。

---

## 5. 改动文件清单

```text
新增
  packages/braid-coding-agent/src/braid_coding_agent/extensions/__init__.py
  packages/braid-coding-agent/src/braid_coding_agent/extensions/api.py
  packages/braid-coding-agent/src/braid_coding_agent/extensions/runner.py
  packages/braid-coding-agent/tests/extensions/{conftest.py, harness.py, test_api.py, test_hooks.py, test_session.py}
  examples/s18_extension.py
  examples/extensions/{clock_tool.py, style_rules.py, block_now.py}
  docs/learning/020-extensions.md

修改
  packages/braid-agent/src/braid_agent/agent.py                （before/after 工具钩子的读写属性）
  packages/braid-coding-agent/src/braid_coding_agent/session/agent_session.py
      （extensions 参数、工具刷新、钩子接线、before_agent_start、压缩闸门、错误事件、shutdown）
  packages/braid-coding-agent/src/braid_coding_agent/session/manager.py
      （append_compaction 增加 from_hook：扩展提供的摘要在会话文件里留痕）
  packages/braid-coding-agent/src/braid_coding_agent/session/__init__.py（惰性导出两个新事件）
  packages/braid-coding-agent/src/braid_coding_agent/modes/json_mode.py（extension_error wire 事件）
  packages/braid-coding-agent/src/braid_coding_agent/modes/repl.py（扩展命令分发与 /help）
  packages/braid-coding-agent/src/braid_coding_agent/modes/repl_commands.py（解析表接受额外命令）
  packages/braid-coding-agent/src/braid_coding_agent/render/stream.py（扩展失败提示行）
  packages/braid-coding-agent/src/braid_coding_agent/cli.py（--extension 装载）
  docs/learning/README.md、PARITY.md
```
