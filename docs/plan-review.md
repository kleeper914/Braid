# PLAN.md 初步评估（v1 草案）

> 评估对象：`PLAN.md`（v1，23 个切片 + 3 条可选轨道）
> 评估时间：2026-10-26　评估基线：Pi 1.4.0（见 [learning/source-baseline.md](./learning/source-baseline.md)）
> 方法：拿上游源码逐条对账，不停留在"读起来合理"

---

## 0. 修订状态（2026-10-26 补记）

评估中提出的 8 条修订**已全部落到 PLAN.md v1.1**（见 PLAN.md 文首"修订记录"）：

| 评估项 | 状态 | 落点 |
|---|---|---|
| P0-1 测试目录不一致 | ✅ 已修 | §3.1 新增"测试放哪里"表；所有验证命令改为 `packages/*/tests/...` 或根 `tests/cli/...` |
| P0-2 `--script` 不在 CLI 契约 | ✅ 已修 | S13 选项块 + 契约新增一条（标注 testing-only） |
| P1-3 `braid_ai.cli` 不存在 | ✅ 已修 | S04 验证命令改为 `examples/s04_models.py` |
| P1-4 trace fixture 两种形态 | ✅ 已修 | §6.3 声明"一个场景一个目录"，`--script` 指向 `<trace>/input.json` |
| P1-5 `ModelRegistry` 多余 | ✅ 已修 | S04 改为单一 `Models`（注册 + 分发），并写明不要拆 |
| P2-6 停止原因漏值 | ✅ 已修 | §2.4 补 7 个值；§2.6 补 `deferred`/`replay`/`thoughtSignature`/`namespace` |
| §4.3 `==` 精确版本 | ✅ 已修 | §3.6-8 改为"下界范围 + 锁文件" |
| §4.4 content 归一化契约 | ✅ 已修 | S01 契约改为"读入保留原形态，按需归一化" |

额外顺手补的两处（评估 §3 之外）：S06 显式声明"默认串行 vs 上游 parallel"的临时差异并同步 `PARITY.md`；
S16 补上 `--repl` flag 的来源（S13 非目标 → S16 交付）。

下文保留评估时的原始判断，作为"为什么这么改"的依据，不再逐条回改。

---

## 1. 结论先行

**可以作为执行基线，但进 S01 之前必须先修 6 处命令/契约不一致。**（→ 已修，见 §0）

| 维度 | 评价 | 依据 |
|---|---|---|
| 事实准确性 | **高**（A-） | 抽查 40+ 处文件路径、符号、行数、语义，只有 2 处遗漏 |
| 内部一致性 | **中**（B-） | 5 处"验证命令引用了不存在的产物"，会让照做的人第一步就卡住 |
| 架构合理性 | **高**（A-） | 依赖方向、切片顺序、parity 分层都站得住；1 处过度设计 |
| 可执行性 | **中高**（B+） | 每切片有 目标/契约/测试/非目标/坑，罕见地完整；缺时间维度 |
| 教学价值 | **高**（A） | "坑"与"非目标"两节是全文最值钱的部分，且与源码对得上 |

一句话：这不是"AI 生成的迁移大纲"，而是一份真的读过 `agent-loop.ts` 和 `event-stream.ts`
才写得出来的工程计划。缺陷集中在"文档层未自洽"，不在"技术判断错误"。

---

## 2. 准确性核对：对得上的部分（抽样，全部通过）

| PLAN.md 的主张 | 核对方式 | 结果 |
|---|---|---|
| 各包 LOC 表（§1.2） | `find <pkg>/src -name '*.ts' \| wc -l` | **11 个包逐项一致**（agent 2,541 / ai 28,511 / coding-agent 76,403 …） |
| "TS 侧约 18 万行"（§0） | 同上求和 | **181,704 行**，误差 <1% |
| `braid-ai` / `braid-agent-core` 1.4.x | 各包 `package.json` | 均 `1.4.0` ✓ |
| `agent-session.ts` 有 4458 行（§2.1） | `wc -l` | 4458 ✓（连行数都精确，说明真读过） |
| 30+ 处上游源码/文档路径 | 逐个 `test -f` | **全部存在**（含 `auth/resolve.ts`、`tools/truncate.ts`、`rpc-types` 之外的 `rpc-commands.md`） |
| `EventStream(isComplete, extractResult)` + `push/end/result`（S02） | `utils/event-stream.ts` 全文 | 一致；`end()` 确实唤醒**所有** waiter，`result()` 是单次 resolve 的 Promise |
| "只有亲眼看到 start 的响应才计时 `durationMs`"（S02 契约） | 同上 `#time()` | 一致（含 `timestamp < startedAt` 的守卫） |
| `agentLoop(prompts, context, config, signal, streamFn) → EventStream`（S05） | `agent-loop.ts:47` | 签名逐字一致 |
| `AgentTool` / `AgentToolResult` 字段（S06、附录 D） | `agent/src/types.ts:424-492` | 一致（`content/details/structuredContent/isError/terminate/usage` 全对） |
| 系统提示词 8 个 section 及顺序（S11） | `system-prompt.ts:145-190` | 一致：`preamble` 无标签、其余 `<name>…</name>`，且 `preamble` 为保留名 |
| 会话 `version: 3`、entry 时间戳 ISO、消息时间戳毫秒（S09） | `docs/session-format.md` | 三条全对 |
| "工具装载写在系统消息里，靠 `toolsAdded/toolsRemoved` 打补丁"（§1.6-6） | `agent/README.md:304` + `ai/src/types.ts` `SystemMessage` | 一致 |
| 默认 `parallel`、任一工具 `sequential` 则整批退化为串行（§1.4-5） | `agent/README.md:109-116` | 一致 |

结论：**技术判断没有硬伤**。作者对"转录即状态""失败即数据""事件顺序即契约"这三条不变量
的理解，能在源码里一一找到对应。

---

## 3. 必须修的不一致（按"卡住第一步"的严重程度排序）

### P0-1　测试目录：§3.1 是包内 `tests/`，验证命令走根 `tests/`

- §3.1（L353/L362/L398）把测试放在 `packages/*/tests/`，目录树里**没有**根 `tests/`；
- 但 S01 验证命令是 `uv run pytest tests/test_wire.py`（L763），S05/S06/S08/S09/S13 同样写法。

照做的人会得到 `file or directory not found`。
**修法**：明确分工——包内 `packages/*/tests/` 放单元/契约测试；根 `tests/` 只放跨包契约
（冒烟、导入边界、CLI 子进程端到端），并把各切片命令改成实际路径。

### P0-2　`--script` 是虚构出来的关键 flag

S13 的 CLI 契约（L1767-1777）列了 `-p / --mode / --model / --provider / --thinking / --session /
--no-session / --tools / --cwd`，**没有 `--script`**；但 S13 验证命令（L1803）、M3 演示（L2633）、
PR 模板（L2703）全都靠 `--script fixtures/scripts/hello.json` 注入 faux 响应。

这是整个测试体系的入口：没有它，`-p "hello" --model faux/faux-1` 无从知道回什么。
**修法**：把 `--script PATH` 写进 CLI 契约，标注"仅 faux/测试用，不属于与上游对齐的稳定面"。

### P1-3　`braid_ai.cli` 不存在

S04 验证命令 `uv run python -m braid_ai.cli list-models`（L1051），但 §3.1 的 `braid_ai/` 下没有 `cli.py`，
CLI 只在 `braid_coding_agent/cli.py`。而且"列出模型"属于产品面，不属于模型边界层。
**修法**：改成 `python -m braid_coding_agent.cli list-models`，或在 S04 交付物里显式新增 `braid_ai/cli.py` 并说明理由。

### P1-4　trace fixture 两种形态混用

- §6.3 定义的是**目录**：`fixtures/traces/s06_tool_loop/{input.json, events.jsonl, final.json, meta.json}`；
- S05/S06/S12/S15 的验证命令用的是**单文件**：`--script fixtures/traces/s05_text.json`。

**修法**：统一为目录形态（未来要放归一化后的 events + meta），并说明单文件只用于 S02 之前的临时脚本。

### P1-5　S04 的 `ModelRegistry` 是上游没有的抽象

上游把"注册 + 分发"都放在 `Models` 里（`models.ts:258` 接口、`1028` `createModels()`、
`1077` `createProvider()`），并不存在独立的 `ModelRegistry`。PLAN 同时要求 `Models(registry, auth)`
和 `ModelRegistry.register_provider()`，等于让两个对象各存一份 provider 表。
这与 PLAN 自己的 §2.3-2"一个抽象至少有两个真实调用点"直接冲突。

**修法**：直接实现 `Models` + `Provider` 协议；`ModelRegistry` 若保留，只能作为 `Models` 的内部字典，
不作为公开类型。

### P2-6　停止原因契约表漏了两个值

§2.4（L277）写 `stop/length/toolUse/error/aborted`，1.4.0 实际是 7 个：
`pending`（助手消息初始态，PLAN 自己在 S01 的 `stop_reason: StopReason = "pending"` 里用了）
和 `deferred`（延迟结果 `DeferredHandle`）。
`pending` 只是表格漏写；`deferred` 属于新机制，需要**显式**写进"不移植清单"，否则实现者会在
`match stop_reason` 时遇到无法穷举的分支。

同类遗漏（建议一并补进 §2.6）：
- `AgentTool.replay: "never" | "safe"`（durable 轨道用）
- `ToolCall.thoughtSignature` / `namespace`（Google / Responses 用，属 Tier C）

---

## 4. 合理性评价

### 4.1 站得住的设计

1. **切片顺序有真实依赖，不是"章节顺序"。** §1.6 列出的 6 条耦合，解释了"为什么必须先有转录
   再谈回合、先有回合再谈工具结果"；§4.2 的依赖图禁止跳步，这是防止"在无法解释的循环上叠产品逻辑"的正确护栏。
2. **Parity Contract 分"必须一致 / 允许不同"两层。** 这是把"重构"与"逐行翻译"分开的关键：
   消息 JSON、事件顺序、会话格式、工具语义必须对；类结构、并发原语、命名可以不同。
3. **faux-first。** 所有核心测试不依赖网络和 API Key，等于把"可验证性"做成了架构约束，
   而不是"有空再补测试"。
4. **每个切片都有"非目标"和"坑"。** 我核对了 8 条坑（`end()` 唤醒所有 waiter、RPC 不能用 `input()`、
   `read` 按 UTF-8 字节截断、`edit` 必须在原文匹配、进程组 kill、partial 必须深拷贝、SIGINT 幂等、
   中文宽度用 `wcwidth`），**全部与源码一致**。这一节的存在说明作者踩过或至少读过失败路径。

### 4.2 真实风险

| 风险 | 说明 | 建议 |
|---|---|---|
| 体量被低估 | 20 个切片，M0 就要 6 个专注会话；§9 的里程碑没有时间维度 | 只承诺"下一个切片"，不承诺日期；每完成 5 个切片回看一次路线图 |
| 文档负担反噬 | 每切片要写笔记 + 更新 PARITY + 进度表 + tag；笔记模板已有 6 个问题，够用 | 笔记严格限 1 页，写不出第 5 问（90 秒面试表述）说明这个切片没真懂 |
| 契约被"事后补测" | §2.3-3 要求测试先行，但没有任何机制检查 | 在 DoD 里加一条："先提交过失败的测试"（可用 git 历史或 PR 描述证明） |
| `AgentSession` 复刻偶然复杂度 | 上游 4458 行是产品迭代沉积；S12 若照搬会超 1500 行 | PLAN §8 已列此风险并给了"拆策略对象"的对策，执行时必须真的拆 |
| S06 行为与上游默认不同 | 上游默认 `parallel`，S06 先做顺序 | 在 `PARITY.md` 写一条："S06 阶段默认串行，S07 起对齐"，否则 S06 的 golden 会与上游事件顺序不同却不自知 |

### 4.3 一处需要降级的要求

§3.6-8「依赖用 `==` 精确版本」在 uv workspace 里是反模式：可复现性由 `uv.lock` 承担，
`pyproject.toml` 里的 `==` 会在多包共享依赖时制造无解约束，并阻断安全升级。
已在本次骨架中改为"下界范围 + 锁文件"，见 [learning/001-workspace-skeleton.md](./learning/001-workspace-skeleton.md) §2.2-④。

### 4.4 一处需要澄清的契约

S01 契约（L746）说"`content` 为字符串的 user/system 消息，读入后归一化为内容块数组"，
同时要求"`from_wire → to_wire` 结构相等"。这两条会打架：上游写出的可能就是字符串，
归一化后再写回数组，往返就不再结构相等。

**建议**：把"读入即归一化"改成"读入保留原形态（`str` 或数组），只在构造 provider 请求
（`convertToLlm` / `system_message_text`）时归一化"，并为此写一条显式的形态测试。
否则 S01 的第一批往返测试会因为"不知道算不算 bug"而反复改写。

---

## 5. 未核对的部分（留给对应切片）

以下章节我只做了结构检查，没有逐算法核对，因此**不作准确性评价**，等做到时再回填本文档：

- S09 的 `buildContext` 在 compaction 之后的投影细节（`session-manager.ts` 2018 行）
- S15 的切点规则与"重复压缩从上次保留边界开始"
- S18 的扩展事件矩阵、S19 的 MCP 分页与内容映射
- 附录 C 的 12 种 entry 类型是否与 1.4.0 完全一致

---

## 6. 建议的修订动作（30 分钟量级，可直接改 PLAN.md）

> 状态：8 条均已在 v1.1 落地（对照表见 §0）。以下保留原始建议文本，便于回溯判断依据。

1. 全文把 `python/` 前缀去掉（本仓库根即 workspace），`docs/notes/` 改为 `docs/learning/`。
2. §3.1 的目录树加入根 `tests/` 的定位说明，并把各切片的验证命令改成真实路径。
3. S13 的 CLI 契约补 `--script PATH`（标注 testing-only）。
4. S04 验证命令改为 `python -m braid_coding_agent.cli list-models`。
5. §6.3 统一 trace fixture 为目录形态，同步修改 S05/S06/S12/S15 的命令。
6. §2.4 停止原因补齐 7 个值；§2.6 补 `deferred`、`replay`、`thoughtSignature`/`namespace`。
7. §3.6-8 改为"范围 + 锁文件"；S01 的 content 归一化契约按 §4.4 澄清。
8. S04 去掉 `ModelRegistry` 公开类型，或明确它是 `Models` 的内部结构。

改完这 8 条，PLAN.md 就能从"读起来对"变成"照着做不会卡"。
