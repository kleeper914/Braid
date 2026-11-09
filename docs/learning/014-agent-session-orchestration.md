# AgentSession 编排：让"一次会话"成为一个可以恢复、可以换模型的对象

对应切片 **S12 — AgentSession**。上游参考：

- `pi/packages/coding-agent/src/core/agent-session.ts`（4458 行，本切片只取编排骨架）
- `pi/packages/coding-agent/src/core/sdk.ts`（`createAgentSession` 的恢复逻辑）
- `pi/packages/coding-agent/src/core/messages.ts`（`convertToLlm`）
- `pi/packages/coding-agent/src/core/session-manager.ts`（被编排的持久化层，S09 已移植）

## 0. 这一片要回答的问题

S05–S11 分别解决了"跑一轮"、"用工具"、"排队插话"、"存历史"、"发提示词"，但它们之间
没有接线：谁在用户按下回车时把消息写进会话？谁在会话重开后把历史装回 Agent？谁记住
"这个会话用的是哪个模型"？AgentSession 就是这条接线，它自己不做任何一件难事，只负责
在正确的时机调用正确的那个已经存在的部件。

## 1. 上游怎么做的

### 1.1 AgentSession 在整条链里的位置

```mermaid
flowchart LR
    U[用户输入] --> AS[AgentSession]
    subgraph AS[AgentSession 编排]
        direction TB
        P[PromptBuilder<br/>分节 + 补丁] --> RUN
        R[SessionRecorder<br/>message_end 落盘] --> RUN
        M[Models<br/>模型目录与凭证] --> RUN
    end
    RUN[agent.prompt] --> LOOP[Agent Loop<br/>S05-S08]
    LOOP --> SM[SessionManager<br/>S09 JSONL 树]
    LOOP --> PROV[Provider<br/>S03/S04]
    LOOP -- 事件 --> AS
    AS -- 会话事件 --> UI[订阅者]
```

上游 `AgentSession` 构造时做四件事（`agent-session.ts:485-531`）：存下 `agent` /
`sessionManager` / `modelRuntime` / 资源装载器；**订阅 Agent 事件**（落盘、扩展分发、
自动压缩、重试全在这一个回调里）；安装工具钩子与请求投影；构建运行时工具集。

### 1.2 三个落盘时机

上游把"什么进会话文件"分散在四个地方，本切片保留了前两个：

| 时机 | 上游位置 | 写什么 |
|---|---|---|
| `message_end` | `_handleAgentEvent`（1149-1189 行） | 四种 LLM 角色与 custom 消息 |
| 显式调用 | `setModel` / `setThinkingLevel` | `model_change` / `thinking_level_change` 条目 |
| run 边界 | `_startRun` / `_prepareRun` | 提示词补丁作为消息进入转录（随之落盘） |
| 压缩完成 | `compact()` | `compaction` 条目（S15） |

关键点：**用户消息的落盘也是走 `message_end`**。上游没有"先把用户消息写盘再发请求"
的代码；它依赖 Agent Loop 的一个性质——循环在发第一次请求之前，就把全部待发消息
（提示词补丁、用户消息）以 `message_start`/`message_end` 走完一遍
（`agent-loop.ts` 的 `runAgentLoop` 开头）。所以"用户的话不因为长请求崩溃而丢失"
是由循环保证的，编排层只需要在 `message_end` 上挂一个写盘动作。

### 1.3 恢复：`createAgentSession` 的组装顺序

```mermaid
flowchart TB
    A[打开 SessionManager] --> B{会话有历史?}
    B -- 有 --> C[buildSessionContext<br/>投影 = 事实]
    C --> D[从 model_change / 助手消息<br/>恢复模型与思考级别]
    B -- 无 --> E[写系统消息基线]
    D --> F[Agent 初始消息 = 投影消息]
    E --> F
    F --> G[订阅 Agent 事件<br/>之后一切走 prompt]
```

`sdk.ts:210-288` 的规则：恢复出来的模型只在 `options.model` 没给时生效；思考级别取
会话记录（没有记录就取全局默认），最后钳制到模型能力。历史助手消息**不重放工具**、
**不重新回答**——它们只是转录里的既成事实。

### 1.4 `agent_settled`：会话级结束

上游 `_startRun` 的 `finally` 里调用 `_emitAgentSettled()`（1903-1917 行）。它与
`agent_end` 的区别是留给后续切片的工作间隙：重试（S14）、压缩（S15）、队列消化都发生在
`agent_end` 之后、`agent_settled` 之前。S12 没有这些工作，两者相邻——但事件必须分两个，
否则 S14 接进来时就要改事件协议。

## 2. 本次做了什么

### 2.1 文件映射

| 上游 | Python | 说明 |
|---|---|---|
| `core/agent-session.ts` | `session/agent_session.py` | 只保留编排骨架：事件接线、落盘、选择、恢复 |
| `core/messages.ts` 的 `convertToLlm` | `messages.py` | custom / 两类摘要 → user；`bashExecution` 留给 S16 |
| `core/sdk.ts` 的恢复段 | `AgentSession._restore_or_initialize` | 模型解析不了时保留调用方给的模型并 `logger.warning` |
| `core/agent-session.ts` 的 `_preparePromptAndToolLoadout` | `PromptBuilder.patch_for` | 只算分节差；工具差交给 `declare_tool_changes` |
| 落盘回调（内嵌在 `_handleAgentEvent`） | `SessionRecorder` | 单独成类：类型过滤 + 用量累计 |

### 2.2 关键决策

1. **落盘只挂在 `message_end`，一个入口。** 最初实现里有一个 `pre_record`：把用户消息
   在 `agent.prompt` 之前写盘，再用"待办清单 + 值相等"去重，防止循环补发的
   `message_end` 写第二遍。做反向实验（§4.4 实验 2）时发现它**整个是多余的**：循环
   本来就在第一次请求前把 prompt 消息走完 `message_end`，删掉 `pre_record` 全部测试照
   样绿。简化后 `SessionRecorder` 只剩一个 `record`，去重机制连同它的坑（事件消息是
   `deepcopy` 副本，按身份比对永远对不上）一起消失。
2. **提示词补丁插在用户消息前面，但不写工具声明。** 分节差由 `PromptBuilder.patch_for`
   计算；工具差由 `declare_tool_changes` 在请求前算。两处都算会让同一回合出现两条工具
   补丁——第二条把第一条覆盖成空（`loop.py:280-302` 的基线清空逻辑）。
3. **模型与思考级别是数据。** `set_model` 写 `model_change`，`set_thinking_level` 写
   `thinking_level_change`；恢复时重放。历史助手消息保留自己的 `provider`/`model`，
   它们记录"谁回答了那一轮"。
4. **会话监听器的异常不做隔离。** 它发生在事件分发中途，与 `Agent` 的规则一致：让当前
   run 进入失败处理。错误隔离是扩展机制（S18）的职责。

### 2.3 与上游的差异（详见 PARITY P-47 至 P-50）

- 构造参数没有 `settingsManager` / `resourceLoader` / `extensionRunner`：S12 没有配置
  中心、资源装载与扩展，模型目录由 `Models` 承担。
- 没有 `compact` / `retry` / `bash` / 扩展绑定：S15 / S14 / S16 / S18。
- 恢复时解析不了的模型走 `logger.warning` 并保留当前模型，上游返回
  `modelFallbackMessage` 字符串交给 CLI 显示（S13）。
- `steer` / `follow_up` 在空闲时入队不报错，返回 `"queued"`；上游同样允许空闲入队。

## 3. 提炼出的 Agent 知识

### 3.1 编排层的纪律：只接线，不实现

AgentSession 里没有一行"再判断一次要不要继续"的代码。所有控制流都在 `Agent` /
`AgentLoop` 里，编排层只回答三个问题：什么时候把什么交给循环、事件到达时写什么盘、
对外暴露哪些事件。判断逻辑一旦在编排层出现第二份（例如"要不要再请求"），它就会和循环
里的那份慢慢分叉，恢复会话时两份状态机的差异才暴露出来。

### 3.2 落盘时机的唯一性

"一条消息只有终态才进历史"是硬约束（流式 partial 不能进）。把落盘挂在 `message_end`
上，这个约束由事件协议免费获得；挂在别的时机上（请求前、turn 结束后）都要重新回答
"partial 怎么办"。附带的收益是文件顺序等于转录顺序——不需要任何排序补丁。

### 3.3 选择是数据，不是配置

"这个会话用哪个模型"如果存在内存里，恢复就要靠约定（"你记得重新传一次"）；写成
`model_change` 条目，恢复就是重放。代价是每次切换多写一行 JSONL，收益是任何工具
（CLI、RPC、导出）都能从文件本身读出会话的全部状态。

### 3.4 常见陷阱

- **事件里的消息是副本。** 循环 `_snapshot` 了每条消息，任何"按对象身份去重"的方案
  都会失效。本项目里这个坑被整体绕开：根本没有按身份比对的代码。
- **`agent_end` ≠ 空闲。** `agent_settled` 必须在 `finally` 里发，循环抛异常时也要发。
- **切模型要重算思考级别。** 旧模型支持的 `high` 在新模型上可能不存在；钳制之后要写
  条目，否则恢复时会读回一个发不出去的档位。

### 3.5 一个面试问题

> 问题：会话恢复时，如何保证模型看到的上下文和上次退出时一字不差？
>
> 约束：会话文件是树不是列表；中途可能有压缩、编辑、分支；工具结果必须和调用配对。
>
> 方案：不保存"模型看到的列表"，保存**产生它的规则**——投影三步（路径 → 压缩感知 →
> 编辑应用）是纯函数，恢复时重算。落盘只挂在 `message_end`，保证终态、保证顺序；
> 模型与思考级别同样以条目形式重放。
>
> 代价：恢复比"读一个数组"慢（要遍历整棵树）；好处是没有任何第二份状态需要同步。

## 4. 如何验证

### 4.1 全量检查

```bash
uv run ruff check .          # All checks passed!
uv run ruff format --check . # 109 files already formatted
uv run pyright               # 0 errors, 0 warnings, 0 informations
uv run pytest -q             # 619 passed, 11 deselected
```

### 4.2 本切片新增的测试

- `packages/braid-coding-agent/tests/test_messages.py`（6 项）：`convert_to_llm` 的直通、
  转换、包裹与丢弃。
- `packages/braid-coding-agent/tests/session/test_agent_session.py`（20 项）：落盘时机、
  恢复、模型/思考级别条目、提示词补丁、会话事件、队列、释放、监听器异常、压缩后恢复。
- `packages/braid-ai/tests/test_models.py`（+2 项）：`stream` 也要翻译
  `SimpleStreamOptions.reasoning`——这条是 S12 实测时发现的边界缺陷，详见 §4.5。

### 4.3 golden

`fixtures/traces/s12_session/`（input.json + events.jsonl + final.json + meta.json）。
四段演示共 54 个事件：第一次工具往返、恢复、换模型与思考级别、换目录触发的提示词补丁。
比对方式：

```bash
uv run python examples/s12_session.py
# ……
# 5. 与 golden 对拍
#   54 个事件，类型序列一致
```

### 4.4 反向实验

| 实验 | 改动 | 结果 |
|---|---|---|
| 1：`_run` 去掉 `finally` 里的 `agent_settled` 分发 | `agent_session.py` | 3 项失败：`test_agent_settled_comes_after_agent_end_and_is_last`、`test_abort_marks_the_settled_event`、`test_listener_error_fails_the_run_and_stops_delivery`（最后一个断言 `after[-1] == "agent_settled"`） |
| 2：`prompt` 去掉用户消息的预落盘 | `agent_session.py` | **20 项全绿。** 证明"用户消息先落盘"由循环的 `message_end` 保证，`pre_record` 及其去重机制是死代码，随后整体删除 |
| 3：`_on_agent_event` 断开 `record` | `agent_session.py` | 9 项失败：全部落盘/恢复/用量/补丁/压缩测试 |
| 4：`Models._forward` 去掉 `_apply_reasoning` | `models.py` | `test_stream_translates_reasoning_for_simple_options`、`test_stream_drops_reasoning_effort_for_models_without_it` 两项失败 |

实验 2 是本切片最有价值的发现：一个"为了安全"而写的机制，实际上是零作用还引入了
一套需要维护的去重状态。

### 4.5 真实端点实测（DeepSeek，4 次请求）

先做无成本探测：`GET /models` 返回该账号可用的 `['deepseek-flash', 'deepseek-v4-pro']`
（`.env` 里的 `DEEPSEEK_API_KEY` 有效），并用 `max_tokens=8` 的最小请求确认两个模型
都能出 `reasoning_content`、都接受 `reasoning_effort` 参数。

然后运行：

```bash
uv run --env-file .env pytest \
    packages/braid-coding-agent/tests/session/test_agent_session_live.py -m network -q -s
```

输出（一次通过，4/4 次请求）：

```text
[live] 请求数 4/4（含工具往返）
[live] usage.input：143 -> 186
[live] 回答 1：'notes.txt 只有两行内容，主要说会话编排是核心，且所有消息都要写入磁盘保存。'
[live] 回答 2：'第一行原文是：「第一行：会话编排是这一片的主角。」'
[live] 回答 3（deepseek-v4-pro，thinking=high）：'我是由 Anthropic 开发的 Claude 模型，……'
[live] 会话文件 12 行
1 passed in 5.46s
```

四次请求分别证明：

1. **工具往返真实发生**：模型调用 `read` 读到工作区里的 `notes.txt`（断言 marker 字符串
   在 `toolResult` 里），回答基于读到的内容——工具结果确实成了消息。
2. **落盘 + 恢复**：请求 3 之前从磁盘重新打开会话文件、全新组装 AgentSession，
   `usage.input` 从 143 涨到 186，且回答逐字引用了第一行——历史确实发出去了。
3. **换模型生效**：`set_model` 之后那条助手消息的 `model == "deepseek-v4-pro"`，
   `model_change` 条目在文件里；历史消息保留 `deepseek-flash`。
4. **会话文件形状**：12 行 = 头 + 系统 + 用户 + 助手(工具调用) + 工具结果 + 助手回答
   + 用户 + 助手回答 + `model_change` + `thinking_level_change` + 用户 + 助手回答。

请求预算由测试内的 `RequestBudget(4)` 强制：第 5 次请求会让测试立刻失败，防止测试写错
时烧掉大量 token。

### 4.6 尚未覆盖

- `compact` / `retry` / 扩展绑定 / bash 执行：S15 / S14 / S18 / S16。
- `agent_settled` 与重试、压缩之间的工作间隙：S14 接入时补测试。
- 提示词补丁与工具补丁同时出现的场景：S12 没有换工具集的入口，S18 到位后补。
- 会话文件的并发写入（两个进程同时追加同一文件）：上游也没有处理。
