# 017 — 压缩：把"装不下"的历史变成一条可重放的摘要

对应切片：**S15**（PLAN §5）。上游源码：`pi/packages/coding-agent/src/core/compaction/compaction.ts`（1104 行）、`compaction/utils.ts`（163 行）、`docs/compaction.md`；编排侧 `core/agent-session.ts` 的 Compaction 一节（2779-3320 行）。

---

## 1. 原项目如何实现

### 1.1 三种触发，一条管线

压缩系统对外是三种触发方式，对内是同一条"准备 → 摘要 → 落盘 → 重建"管线：

```mermaid
flowchart TB
    subgraph 触发
        T1["阈值：tokens > window - reserve<br/>（请求前检查 + 回合间检查 + run 后检查）"]
        T2["溢出：显式报错 / 静默超窗 / 截断式 length<br/>（S14 恢复路径，重试一次）"]
        T3["手动：/compact [instructions]"]
    end
    subgraph 准备 prepareCompaction
        P1["buildSessionProjection<br/>（最新压缩 + context_edit 已生效）"]
        P2["findCutPoint<br/>从尾部向前累计估算体积<br/>到 keepRecentTokens 为止"]
        P3["CompactionPreparation<br/>摘要区间 / 回合前缀 / 保留边界"]
    end
    subgraph 摘要 compact
        S1["serializeConversation<br/>[User]/[Assistant]/[Tool result]"]
        S2["一次或两次 LLM 请求<br/>首次格式 / 增量更新格式 / 回合前缀格式"]
        S3["失败判定<br/>error / length / 工具调用 → 抛错"]
    end
    subgraph 落盘
        D1["appendCompaction<br/>summary + firstKeptEntryId<br/>+ 检查点系统消息 + usage + details"]
        D2["重建投影 → 下一次请求生效"]
        D3["compaction_start / compaction_end 事件"]
    end
    T1 --> P1
    T2 --> P1
    T3 --> P1
    P1 --> P2 --> P3 --> S1 --> S2 --> S3 --> D1 --> D2 --> D3
```

关键性质：**压缩不删除任何东西**。`CompactionEntry` 追加在树上，被摘要的原始条目原样保留；模型看到什么由投影决定——"最新压缩条目替换它之前的被摘要区间"。切分支、重放、导出账单随时可以回到原始历史。

### 1.2 切点：所有判断都在投影上做

切点查找是压缩系统里最讲究的部分。三条规则，每条背后都是一种"切错就出事故"的场景：

```mermaid
flowchart TB
    A["从最新条目向回走<br/>累计 estimateTokens（chars/4）"] --> B{"累计 ≥ keepRecentTokens？"}
    B -- 未超过 --> C["切在第一个合法切点<br/>（整个区间都保留 → 没什么可摘要 → None）"]
    B -- 超过 --> D["切在该条目或其后最近的合法切点"]
    D --> E{"切点是 assistant？"}
    E -- 是 --> F["split turn：<br/>回合前缀（turnStart 到切点）单独摘要"]
    E -- 否 --> G["直接以该 user 消息为保留边界"]
    D --> H{"切点之后是否只有<br/>被省略的失败尝试 + omission 编辑？"}
    H -- 是 --> I["整体前移一格：恢复痕迹跟着摘要区间走"]
    H -- 否 --> J["保持切点（可见输入绝不能被划走）"]
    F --> K["切点前的零贡献元数据<br/>（label/usage 等）归入保留区"]
    G --> K
    I --> K
```

**合法切点**是 user / assistant / custom / 两类摘要消息；**toolResult 永远不是**（结果必须跟着它的工具调用），**system 也不是**（提示词状态不是对话轮次）。所有体积与位置的判断都在**投影**上做：被 `context_edit` 省略的条目贡献零条消息，自然不参与决策——"模型看不到的东西不参与压缩"。

### 1.3 摘要请求是对模型的协议

摘要请求是独立的一次 LLM 调用，上下文与主对话完全无关：

- **系统提示词**：一句话人设，禁止续写对话；
- **用户消息**：`<conversation>`（序列化后的历史）+ 可选 `<previous-summary>` + 格式要求。

三份提示词对应三种情形：首次（Goal/Constraints/Progress/Key Decisions/Next Steps/Critical Context）、重复压缩（增量更新：保留旧信息、并入新进展）、split turn 的回合前缀（只回答"用户要什么、做到哪了"）。序列化时 thinking 块被丢弃（它常常不在模型的真实上下文里，放进去会让摘要请求比被摘要的内容还大），工具结果截到 2000 字符。

**失败判定比主对话严**：`error` 与 `length` 的响应不能当检查点——前者没有内容，后者是半截文本，而摘要会被反复重放。试图调用工具同样作废。任何失败都不写条目，会话保持原样。

### 1.4 编排：三个检查点 + 请求上下文由投影提供

`agent-session.ts` 里压缩的编排落在四处：

1. **`_prepareRun`**：每次新 prompt 前，对上一条助手消息跑 `_checkCompaction(lastAssistant, false)`——`skipAbortedCheck=false`，连被取消的响应也要检查；
2. **`_installAgentRequestProjection`**：覆盖 `agent.prepareRequest`，让**每一次请求**的上下文都来自 `buildSessionProjection()`——这是"回合中途压缩对后续请求生效"的前提；
3. **`_installAgentNextTurnRefresh`**：包一层 `prepareNextTurnWithContext`，每个回合结束、下一次请求之前做一次阈值检查（`_compactBeforeNextAssistantResponse`）；
4. **`_handlePostAgentRun`**：run 结束后的 `_checkCompaction(assistantMessage)`——溢出识别（显式/静默/截断）+ 阈值兜底，都在这一个函数里。

摘要调用走 `agent.streamFunction`（与主对话同一个模型边界），包在 S14 的 `retryAssistantCall` 里——流式中断不该让整次压缩功亏一篑。

---

## 2. 本次做了什么

### 2.1 模块映射

| 上游 | Python | 内容 |
|---|---|---|
| `compaction.ts` "Token calculation" | `compaction/tokens.py` | `calculate_context_tokens`（usage 优先）、`estimate_tokens`（chars/4，七种角色）、`estimate_context_tokens`（usage + 估算补尾）、`should_compact` |
| `compaction/utils.ts` | `compaction/utils.py` | 文件操作跟踪（read/written/edited 三集合、跨压缩累积）、`serialize_conversation`、摘要系统提示词 |
| `compaction.ts` "Cut point" + `prepareCompaction` | `compaction/prepare.py` | `CompactionSettings`、投影上的 `find_cut_point`（含恢复省略尾缀前移、元数据回退）、`estimate_projected_context_tokens`、`CompactionPreparation` |
| `compaction.ts` "Summarization" + `compact()` | `compaction/summarize.py` | 三份提示词（逐字对齐）、`complete_summarization`（S14 重试包一层）、`generate_summary_with_usage`、`generate_turn_prefix_summary`、`compact`、失败判定 |
| `agent-session.ts` Compaction 一节 | `session/agent_session.py` 新增段 | `_check_compaction`（上游 `_checkCompaction` 的移植）、`_run_auto_compaction`、`compact()`（手动）、`_install_request_projection` |

### 2.2 关键设计：一个钩子融合上游的两个注入点

上游让"请求上下文 = 会话投影"生效靠两个钩子：`prepareRequest` 覆盖（每次请求）+ `prepareNextTurnWithContext`（回合间检查）。Python 循环没有这两个钩子（`AgentLoopConfig` 从 S05 起注明它们服务于 S15），但有一个语义重合的 `transform_context`——每次请求前调用、返回值就是请求消息。

于是 S15 的做法：提供 `compaction_settings` 时，`AgentSession` 把**包装后的** `transform_context` 装回 Agent——先取会话投影（顺带做阈值检查），再交给调用方已有的变换。一个钩子覆盖了上游两个注入点的全部时机（首轮请求、回合间、续跑），调用方传入的变换不被覆盖而是被串联（与上游包装 `prepareRequest` 的手法一致）。未启用压缩的会话不装它，行为与 S14 完全一致。

### 2.3 与上游的有意差异（PARITY P-56/P-57/P-58）

- **P-56**：请求上下文的投影注入只在提供了 `compaction_settings` 时安装；上游无条件安装。把行为变更限定在启用压缩的会话里，S14 及更早的测试与调用方零影响。
- **P-57**：摘要请求的 `cacheRetention: "none"` 与 `sessionId` 路由不建模——Python 的 `StreamOptions` 没有缓存保留字段（faux 也不模拟缓存，见 P-10）。"一次性请求不写缓存"的意图由独立请求上下文承接。
- **P-58**：`completeSummarization` 的 `env` 参数不收——凭证解析在 `Models` 的认证链里；`_reserveTokens`（上游保留但未用）直接删除。

### 2.4 实测发现的真实约束

DeepSeek 对"summary(user) 之后紧跟两条 assistant"的请求序列会拒绝（见 §4.3）。这发生在切点落在第一轮 assistant 时：保留区间以 `[assistant, assistant]` 开场。上游同样会产生这种形状（其文档明确允许切在 assistant 上）；Python 侧保持同构，把约束记录在实测文档里——真实端点的压缩预算要落在"切点之后以 user 开场"的区间。

---

## 3. 提炼出的 Agent 知识

**压缩是投影，不是删除。** 会话树是唯一事实来源，`CompactionEntry` 只是树上多了一个"从此处改看摘要"的路标。这与 S09 的"上下文是投影"是同一条原则在时间维度上的应用：删除历史等于销毁证据（账单、审计、分支回退全都不可能了），替换视图则什么都没丢。

**体积估算要有两个来源。** 触发判断宁可用 Provider 自报的 usage（服务端计数包含提示词模板等客户端算不到的开销），切点选择只能用 chars/4 估算——它对中文严重偏高，但偏高只会让压缩提前触发、多留余量，偏低却会让请求撞上窗口上限。估算的"错"要错在安全的方向。

**摘要是对模型的协议，不是给人看的总结。** 固定的分节格式（Goal/Progress/Next Steps…）让下一次请求里的模型能可靠地定位"接下来做什么"；`<conversation>` 包裹和序列化前缀让它把历史当材料而不是当对话——不加边界，模型会去执行摘要里提到的旧任务。

**恢复与压缩共享一条预算。** S14 的省略（失败尝试离开投影）与 S15 的切点在投影上相遇：被省略的尝试如果不跟着摘要区间走，就会作为"不可见残留"留在保留区里反复参与体积计算。上游用"恢复省略尾缀整体前移一格"解决，这条规则是两个机制耦合的直接证据。

**失败要有"不落盘"的退路。** 摘要失败（error/length/工具调用）时一个条目都不写——压缩的中间态不存在"写了一半"。这与 S09 的坏尾行容忍、S14 的省略先行是同一族设计：**每一步要么完整生效，要么完全没发生**。

---

## 4. 如何验证

### 4.1 离线测试

```bash
uv run pytest packages/braid-coding-agent/tests/compaction -q
```

结果：**40 passed**。覆盖：token 估算（中英文/空消息/图片占位）、切点（toolResult 前移、split turn、重复压缩从上次保留边界恢复、恢复省略尾缀前移、元数据回退、Nothing-to-compact 三情形）、摘要协议（序列化格式、截断、失败判定、split turn 合并、文件清单）、会话级编排（阈值自动压缩、请求前检查、手动压缩 + 自定义指令、重复压缩报错、内建溢出恢复、取消无落盘、压缩期间拒发 prompt、JSON wire 形状）。

全量回归：`make verify` → ruff 通过、pyright strict 0 errors、**754 passed**（14 个 network 用例默认跳过）。

### 4.2 离线示例

```bash
uv run python examples/s15_compaction.py --script fixtures/traces/s15_compaction/input.json
```

三个场景（threshold / manual / overflow）全部离线可复现，输出压缩事件、`tokens_before`/`estimated_tokens_after` 与压缩前后的上下文角色对照。

### 4.3 真实端点实测（DeepSeek，`deepseek-chat`）

命令：

```bash
uv run --no-sync --env-file .env pytest \
    packages/braid-coding-agent/tests/compaction/test_live_compaction.py -m network -q -s
```

**最终一次运行：5 次请求，全部成功**（预算由 `RequestBudget(5)` 强制，符合"每次实测 ≤ 5 次"）：

| # | 请求 | 输入体积 | 内容 |
|---|---|---|---|
| 1 | 主对话：`FIRST_TASK`（埋入"数字 47"） | ~177 字符 | 回答"三个关键约束" |
| 2 | 主对话：进程并发追加问题 | ~532 字符 | 回答"文件锁/单写者" |
| 3 | 摘要（历史，split turn） | ~1726 字符 | `<conversation>` 序列化 + `Additional focus: 重点保留用户给出的数字，逐字保留` |
| 4 | 摘要（回合前缀，split turn） | ~1152 字符 | 回合前缀格式 |
| 5 | 验证提问："我之前告诉你的数字是多少？" | ~1542 字符 | **回答：`47`** |

关键输出：

- 摘要原文（节选）：`## Goal\n用户在开发一个命令行工具，用于将用户的操作记录追加写入 JSONL 文件。……后续任务会用到用户指定的数字 47。\n\n## Constraints & Preferences\n-`——自定义指令生效，数字被逐字保留；
- `tokens_before=502`，`estimated_tokens_after=433`；压缩后模型上下文角色：`[system, compactionSummary, assistant, user, assistant]`；
- 断言通过：压缩条目 `details == {"readFiles": [], "modifiedFiles": []}`；原始条目 ≥ 5 条（压缩不删除历史）；第一轮原文（"JSONL……追加"）已离开模型投影但仍在会话文件里；模型从摘要恢复出 `47`。

**调试过程如实记录**：前三次校准运行各消耗 2-4 次请求后失败（本切片实测总计 17 次真实请求，每次运行均 ≤ 5）。失败原因全部是同一个校准问题：chars/4 估算下两轮对话的累计体积只有约 75 token，而基线系统提示词上千 token——预算一旦落在第一轮 user 之前，摘要输入为空，`prepare_compaction` 返回 `None`（"Nothing to compact"）。这个数字本身就是 §3 第二条结论的实证：估算对中文偏高 4 倍，但真实的小会话里它反而把"看起来很大"的历史估小了。最终 `KEEP_RECENT_TOKENS=8`（离线推演确认后写入）。

**实测的附带发现**：切在 assistant 上时（B=20 那次），split turn 会发两次摘要请求（历史 + 前缀），且保留区间以连续两条 assistant 开场——该次验证提问被预算计数器拦下，DeepSeek 对这种序列的接受性未定论；B=8 的形状（保留区间以 user 开场）在 DeepSeek 上验证通过。

### 4.4 遗留与限制

- 回合间的阈值检查通过 `transform_context` 在每次请求前执行（含首轮），上游 `prepareNextTurnWithContext` 的"只在回合间"语义被覆盖面更大的检查吸收——多出的那次首轮检查幂等（压缩后的投影不再越线）。
- `session_before_compact` / `session_compact_failed` 扩展事件属 S18；当前失败可见性由 `CompactionEndEvent.error_message` 承担。
- 分支摘要（`/tree` 离开分支时的概括）是 PLAN 标注的 S15b，未实现。
- graphify 索引待同步：交付后运行 `graphify update /Users/roy/Workspace/ppi --force`。
