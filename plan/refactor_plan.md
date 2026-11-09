# Pi → Python：渐进式重构与 Agent Harness 学习计划

> 状态：v1.1（2026-10-26 修订，见文首“修订记录”）  
> 参考实现：`pi/packages/` 下的 TypeScript 代码（下称“TS 侧”），基线 Pi 1.4.0（见 `docs/learning/source-baseline.md`）  
> 目标产物：仓库根即 Python 工作区（uv workspace，`packages/` 下三个包）  
> 文档位置：`PLAN.md`（仓库根）；学习文档在 `docs/learning/`，评估与差异记录在 `docs/plan-review.md`、`PARITY.md`  
> 适用读者：准备大厂 Agent / LLM 应用 / 基础设施岗位面试，同时要把 Pi 的能力真正用 Python 重建的人  
> 说明：文档描述契约与路线，不替代源码；行为有疑问时以源码和测试为准，并回写本文档

---

## 目录

- 0. 一页摘要
- 1. 先读懂 Pi：架构地图
  - 1.1 分层 / 1.2 包职责与移植分级 / 1.3 一次请求的生命周期 / 1.4 十二个关键机制 / 1.5 Harness 与 Framework / 1.6 机制耦合 / 1.7 设计取舍
- 2. 重构总策略
  - 2.1 为什么不是逐行翻译 / 2.2 切片的定义 / 2.3 五条硬约束 / 2.4 一致性契约 / 2.5 移植优先级 / 2.6 不移植清单
- 3. 目标 Python 工程
  - 3.1 目录结构 / 3.2 包边界 / 3.3 技术选型 / 3.4 语义映射 / 3.5 代码风格 / 3.6 可复现性
- 4. 切片总览
  - 4.1 路线图 / 4.2 依赖图 / 4.3 统一模板
- 5. 切片详述
  - P0：S00 骨架、S01 协议、S02 事件流
  - P1：S03 Provider、S04 模型/凭证
  - P2：S05 Loop、S06 工具闭环、S07 并行/钩子、S08 有状态 Agent
  - P3：S09 会话树、S10 工具集、S11 提示词、S12 AgentSession
  - P4：S13 CLI、S14 重试/溢出、S15 压缩、S16 REPL、S17 RPC
  - P5：S18 扩展、S19 MCP
  - P6：S20 TUI（可选）
- 6. 测试与一致性策略
- 7. 学习法
- 8. 风险与对策
- 9. 里程碑与验收
- 10. 执行纪律
- 附录 A–F：文件映射、事件、会话 entry、工具契约、阅读顺序、首周清单

如果时间有限，优先读：0、2、4、S05、S06、6、7。这几部分决定你能否独立走完后面的切片。

## 如何使用这份文档

- 第一次读：0 → 1 → 2 → 4 → S05 → S06。先建立“转录、回合、工具结果”三个概念。
- 开始动手：从 S00 开始，严格按第 5 节的模板执行；不要跳到 S09 之后。
- 每次专注会话只做一个切片；完成后更新 10.3 的进度表，并打 tag。
- 卡住时：回到 2.2 的切片定义，先缩小范围；不要用“先跳过测试”换进度。
- 这份文档是活的：每次发现 Pi 的真实行为与文档不符，先改文档，再改代码。

### 修订记录

**v1.1（2026-10-26）** —— 与仓库实际布局、上游 1.4.0 源码对账后修正，避免“照着做第一步就卡住”：

| # | 改动 | 原因 |
|---|---|---|
| 1 | 全文去掉 `python/` 前缀（仓库根即工作区）；`docs/notes/` → `docs/learning/` | `pi/` 已是只读兄弟目录，且仓库 `AGENTS.md` 规定学习文档路径 |
| 2 | §3.1 增补根 `tests/` 与 `packages/*/tests/` 的分工；各切片验证命令改为真实路径 | 原文只有包内 `tests/`，命令却引用根 `tests/` |
| 3 | S13 的 CLI 契约补 `--script PATH`（testing-only） | 所有 faux 演示都依赖它，契约里却没有 |
| 4 | S04 验证命令改为 `examples/s04_models.py`（原文用的 `braid_ai.cli` 不存在） | 目录树里没有该模块，且“列模型”属产品面 |
| 5 | §6.3 统一 trace fixture 为目录形态，`--script` 指向 `<trace>/input.json` | 原文单文件与目录两种形态混用 |
| 6 | §2.4 停止原因补齐 7 个值；§2.6 补 `deferred` / `replay` / `thoughtSignature` / `namespace` | 与 1.4.0 源码不一致，`match` 无法穷举 |
| 7 | §3.6-8 改为“下界范围 + 锁文件”；S01 澄清 `content` 归一化契约 | `==` 在 uv workspace 内会制造无解约束；归一化与往返相等互相矛盾 |
| 8 | S04 去掉 `ModelRegistry` 公开类型，由 `Models` 同时负责注册与分发 | 上游没有这一层，两个对象各存一份 provider 表是隐患 |

---

## 0. 一页摘要

这个项目做两件事，且两件事必须同时成立：

1. 用 Python 渐进式重建 Pi 的 **Agent Harness 主干**。
2. 在每一次改动中，真正理解 Harness 的架构约束和失败模式，而不是把 TypeScript 逐行翻译成 Python。

核心方法：

- **垂直切片**：每个切片必须是最小、完整、可验证的功能闭环，而不是“先写完全部类型，再写全部 Provider”。
- **契约优先**：外部行为（JSON 形状、事件顺序、会话文件格式、工具语义）保持一致；内部类结构、并发原语、命名风格允许不同。
- **Faux-first 测试**：所有核心测试先基于脚本化 Provider，不依赖网络和真实 API Key。
- **预测优先学习**：先写下你预期的事件序列和失败行为，再读源码、再实现、最后对照差异。
- **可复现**：固定 Python 版本、锁文件、注入时钟/ID/随机数、离线 fixture、无网络 CI。

规模预期：

- TS 侧约 18.2 万行（仅 `src/`，11 个包，实测 181,704 行），大部分是 Provider 广度、TUI、插件运行时和产品化代码。
- Python 侧不需要等量代码。Harness 主干（S00–S19）预计 1.5–2.5 万行，其中测试占三分之一以上。
- 完整对齐所有 Provider、TUI、Durable、Chord 属于可选轨道，不属于主线里程碑。

最终里程碑：

| 里程碑 | 内容 | 可演示的能力 |
|---|---|---|
| M0 | S00–S05 | 库形态下完成一次流式文本对话 |
| M1 | S06–S08 | Agent 能调用工具、被 steer、可中断 |
| M2 | S09–S12 | 会话可持久化/恢复，具备编码工具和 AgentSession |
| M3 | S13 | `braid -p` 与 `--mode json` 可用 |
| M4 | S14–S15 | 长会话可重试、可压缩、可恢复 |
| M5 | S16–S19 | 交互式 REPL、RPC、扩展、MCP |

---

## 1. 先读懂 Pi：架构地图

### 1.1 分层

```text
┌────────────────────────────────────────────────────────────────────┐
│ 接口层  interactive TUI | print | json | rpc | TypeScript SDK      │
├────────────────────────────────────────────────────────────────────┤
│ 会话编排 AgentSession                                              │
│   生命周期、持久化、模型切换、重试、压缩、工具装载、扩展运行时      │
├────────────────────────────────────────────────────────────────────┤
│ Agent 有状态封装                                                   │
│   transcript、steering/follow-up 队列、订阅者、abort、空闲判定      │
├────────────────────────────────────────────────────────────────────┤
│ Agent Loop 回合状态机                                              │
│   请求准备 → 流式响应 → 工具执行 → 结果消息 → 下一回合/结束         │
├────────────────────────────────────────────────────────────────────┤
│ 模型边界 StreamFn / Models                                         │
│   Provider 注册、凭证解析、请求归一化、流式事件协议                 │
├────────────────────────────────────────────────────────────────────┤
│ 持久化与能力                                                       │
│   SessionManager（JSONL 树） | Tools（read/write/edit/bash/...）    │
│   Compaction | Extensions | MCP                                    │
└────────────────────────────────────────────────────────────────────┘
```

关键依赖方向（必须保持）：

```text
braid_ai  ←  braid_agent  ←  braid_coding_agent  ←  CLI / RPC / REPL
```

- `braid_ai` 不知道 Agent 的存在。
- `braid_agent` 不知道会话文件、编码工具、系统提示词的存在。
- `braid_coding_agent` 负责把两者组装成产品。
- 工具依赖 `Operations` 协议，而不是直接依赖本机文件系统，这样测试、SSH、容器可以替换实现。

### 1.2 各包职责与移植分级

| TS 包 | 约 LOC | 职责 | Python 处置 |
|---|---:|---|---|
| `packages/agent` | 2.5k | 低层循环 + 有状态 Agent | Tier A，全部移植 |
| `packages/ai` | 28.5k | 消息协议、流、Provider、模型目录、认证 | Tier A 核心 + Tier C 广度 |
| `packages/coding-agent` | 76.4k | 会话、工具、提示词、压缩、CLI、TUI、扩展 | Tier A/B 核心 + Tier C 产品化 |
| `packages/mcp` | 3.3k | MCP 客户端 | Tier B，主线移植 |
| `packages/durable` | 27.7k | 先提交后展示的持久化 Harness | Tier C，可选轨道 |
| `packages/tui` | 19.7k | 差分渲染终端 UI | Tier C，可选轨道 |
| `packages/env` | 2.3k | SSH 远程执行环境 | Tier C，跟 Durable 一起 |
| `packages/codemode` | 3.0k | JS 沙箱内调用工具 | Tier D，不建议移植 |
| `packages/chord` | 15.2k | 热重载插件运行时 | Tier D，与 Harness 学习无关 |
| `packages/telemetry` | 1.6k | 遥测契约 | Tier C，最后做 |
| `packages/evals` | 1.4k | 评测运行器 | Tier B，简化为 pytest 场景 |

分级含义：

- **Tier A**：不理解就无法解释 Harness 如何工作，必须先做。
- **Tier B**：产品可用性必需，但不影响核心机制理解。
- **Tier C**：有价值的进阶主题，按兴趣选做。
- **Tier D**：与 Python 重写目标冲突或收益过低，明确不做。

### 1.3 一次请求的完整生命周期

以一次带工具调用的 prompt 为例：

```text
用户输入
→ AgentSession.prompt
→ 追加 user message，持久化
→ Agent.run
→ prepareRequest（可替换为“规范化后的会话上下文”）
→ transformContext（裁剪/注入）→ convertToLlm（过滤自定义消息）
→ StreamFn 发起 Provider 请求
→ Provider 流式返回 text / thinking / toolCall
→ assistant message 完成，写入 transcript
→ 工具预检：查找工具 → 参数兼容处理 → JSON Schema 校验 → beforeToolCall
→ 执行工具（顺序或并发），期间可发 tool_execution_update
→ afterToolCall → tool_execution_end
→ 生成 toolResult message，按 assistant 源顺序追加
→ finishTurn
→ turn_end
→ 若还有工具结果、steering、follow-up，则进入下一回合
→ 否则 agent_end
→ AgentSession 持久化、发 agent_settled
```

必须记住的三个不变量：

1. **转录是事实来源**：模型看到什么，由 active branch 上的消息和系统消息重放决定；不要维护一份“额外的历史摘要状态”。
2. **失败是数据**：Provider 失败、工具失败、参数错误都要变成消息或事件，而不是让异常穿透循环。
3. **事件顺序是契约**：UI、JSON 模式、RPC、测试都依赖同一套顺序；内部实现可以换，顺序不能变。

### 1.4 十二个关键机制

| # | 机制 | 要回答的问题 | 主要源码 | 切片 |
|---|---|---|---|---|
| 1 | 消息模型与转录 | 什么进入模型上下文，什么只给 UI 看 | `ai/src/types.ts`、`coding-agent/src/core/messages.ts` | S01、S11 |
| 2 | 流式事件协议 | 如何把不同 Provider 的流归一化 | `ai/src/utils/event-stream.ts`、`ai/src/api/*` | S02、S03 |
| 3 | 回合状态机 | 一轮何时结束，下一轮何时开始 | `agent/src/agent-loop.ts` | S05、S06 |
| 4 | 工具协议 | 声明、校验、执行、结果、错误如何闭环 | `agent/src/types.ts`、`coding-agent/src/core/tools/*` | S06、S10 |
| 5 | 并发与顺序 | 并行执行，为什么结果还要按源顺序持久化 | `agent/src/agent-loop.ts` | S07 |
| 6 | 上下文工程 | transform/convert、提示词分节、工具装载差异 | `agent/src/agent.ts`、`coding-agent/src/core/system-prompt.ts` | S05、S11 |
| 7 | 会话树 | 追加式树、分支、恢复、上下文投影 | `coding-agent/src/core/session-manager.ts` | S09 |
| 8 | 压缩 | 预算、切点、摘要、重建、重复压缩 | `coding-agent/src/core/compaction/*` | S15 |
| 9 | 队列与取消 | steering/follow-up 的时机，abort 如何传播 | `agent/src/agent.ts` | S08 |
| 10 | 失败恢复 | 哪些错误重试，哪些快速失败，溢出如何恢复 | `ai/src/utils/retry.ts`、`ai/src/utils/overflow.ts` | S14 |
| 11 | 扩展边界 | Hook、工具注册、MCP 如何接入而不侵入内核 | `coding-agent/src/core/extensions/*`、`packages/mcp` | S18、S19 |
| 12 | 可观测性与评测 | 事件、用量、成本、trace、场景评测 | `modes/json-event.ts`、`packages/evals` | S13、S17 |

### 1.5 Harness 与 Framework 的区别（面试常问）

- **Framework** 提供抽象（Chain、AgentExecutor、Tool 抽象），让你按它的模型组织应用。抽象越厚，越容易“看起来能做很多，出问题不知道在哪”。
- **Harness** 提供一个有明确边界的运行时：循环、上下文、工具、会话、权限、UI 接口。它不试图替你决定业务结构，而是把“模型如何作用于环境”这件事做稳。

Pi 的设计选择：

- 内核很小：Agent Loop + 消息协议 + 会话。
- 复杂度放在边缘：Provider 适配、TUI、扩展、MCP。
- 不内置 sub-agent、plan mode；把这些留给扩展或上层应用。
- 代价：开箱能力少；收益：行为可预测、可测试、可替换。

面试表达：

> Harness 的核心不是“让模型调用工具”，而是“在模型不确定、工具会失败、进程会崩溃的前提下，仍然给出一致、可恢复、可观测的执行语义”。Pi 把这件事收敛成三样东西：转录、回合状态机、工具结果消息。

### 1.6 机制之间的耦合（为什么不能单独改一个）

这十二个机制不是并列的功能点，而是互相约束的：

1. **转录 → 上下文**：模型输入是 `AgentMessage → transformContext → convertToLlm → Message` 的结果。如果另存一份“对话历史”，压缩、分支、恢复会三处不一致。
2. **事件 → 所有接口**：interactive、JSON、RPC、测试都消费同一套事件。改事件顺序等于改公共 API，不能只在 UI 层适配。
3. **工具结果 → 可重放**：工具结果必须是消息，不能只写日志。否则恢复后模型看到的上下文缺一段，且无法解释“这个文件为什么被改过”。
4. **会话树 → 压缩/分支**：compaction 是树上的一个 entry，不是删除历史。线性存储无法做到“原始历史保留、模型只看摘要、随时可切回旧分支”。
5. **队列 → 生命周期**：steering/follow-up 依赖回合边界。把消息直接塞进上下文，会破坏“工具批次完成后再注入”的语义，模型可能看到一半的工具结果。
6. **工具装载 → 系统消息**：模型能调用的工具由转录中的系统消息声明，而不是请求参数。这样恢复、分支、压缩后仍然知道“当时有哪些工具”。

因此，切片的顺序不是随意的：先有转录和事件，才谈得上回合；先有回合，才谈得上工具结果；先有工具结果，才谈得上会话恢复；先有会话，才谈得上压缩。

### 1.7 五个设计取舍

| 取舍 | Pi 的选择 | 代价 | 收益 |
|---|---|---|---|
| 内核大小 | 小内核，能力放扩展 | 开箱功能少 | 行为可预测、易测试 |
| 事件 vs 回调 | 统一事件流 | 多一层事件协议 | UI/RPC/JSON 复用同一语义 |
| 消息即状态 | 转录是事实来源 | 消息体积大、需要压缩 | 可重放、可分支、可恢复 |
| 并发执行 | 工具可并发，结果按源顺序 | 实现复杂 | 快，且不破坏重放 |
| 扩展方式 | 注册 + Hook，不继承 | 需要设计 API | 内核不被业务污染 |

面试时，能把“代价”说清楚，比只背优点更有说服力。

---

## 2. 重构总策略

### 2.1 为什么不是逐行翻译

逐行翻译会带来三个问题：

1. **复制偶然复杂度**。TS 的 `AgentSession` 有 4458 行，是产品迭代的沉积，不是值得照搬的设计。Python 侧应拆成策略对象 + 薄编排。
2. **语言语义错配**。Node 的 `AbortSignal`、`Promise`、`structuredClone`、对象展开、`JSON.stringify` 行为，在 Python 中没有一一对应物。强行模拟会写出既不像 Python 也不像 TS 的代码。
3. **学不到东西**。翻译只需要对照语法；重构要求你判断“这个机制解决什么问题、删掉会怎样、换一种实现是否仍然满足契约”。

因此，Python 侧的目标是：

> 在外部行为可验证的前提下，用 Python 的惯用方式重新表达同一组约束。

### 2.2 切片的定义

一个切片必须同时满足：

- **最小**：只引入一个新能力；不顺手重构隔壁模块；不提前为未来切片搭抽象。
- **完整**：从公开 API 到测试到可运行示例，端到端闭合；不是“只写了一个类，还没接上”。
- **可验证**：有自动化测试；有 golden fixture；有一条离线命令可以演示；失败路径至少覆盖两条。

切片大小护栏：

- 新增/修改生产代码超过约 600 行，或新增公开类型超过 3 个，考虑拆分。
- 一个切片不允许同时改两层（例如“改 Provider 协议 + 改会话存储”）。
- 一个切片只允许一个“主要不变量”。如果发现第二个，记录下来，留到下一个切片。

### 2.3 五条硬约束

1. **不修改 TS 参考实现**。Python 工作区就是本仓库根，`pi/` 只读（已在 `.gitignore` 中排除）。需要 fixture 时，用脚本生成并提交，不在 TS 源码里加临时代码。
2. **不引入未使用的抽象**。一个抽象至少有两个真实调用点才允许出现；否则用函数或简单类。
3. **测试先行到“契约级”**。先写事件序列/JSON 形状/失败行为的测试，再写实现。允许实现过程中调整测试，但每次调整都要说明是契约变化还是理解修正。
4. **所有外部输入都要可注入**。时钟、ID、随机数、HTTP 客户端、文件系统根目录、模型选择，都通过参数或构造器传入。
5. **默认离线**。`pytest` 默认不访问网络；真实 Provider 测试用 `-m network` 显式开启。

### 2.4 一致性契约（Parity Contract）

| 层面 | 必须一致 | 允许不同 |
|---|---|---|
| 消息 JSON | 字段名、类型、`null`/省略语义、时间戳单位 | 内部字段命名、序列化实现 |
| 事件协议 | 事件类型、顺序、关联 ID、最终消息 | 事件总线实现、监听器调度细节 |
| 停止原因 | 7 个值 `pending`/`stop`/`length`/`toolUse`/`error`/`aborted`/`deferred` 的判定（`pending` 是助手消息初始态；`deferred` 属延迟结果机制，见 §2.6 明确不移植） | 错误文案（除 golden 测试外） |
| 工具语义 | 参数校验、错误即结果、结果内容、截断规则 | 内部执行器、并发实现 |
| 会话文件 | JSONL 字段、树结构、v3 迁移、压缩字段 | 文件写入缓冲策略、ID 生成器 |
| 模型可见文本 | 系统提示词结构、工具声明、压缩摘要格式 | Provider 特有的请求包装 |
| CLI | 核心 flag、stdout/stderr 纪律、退出码 | help 文案、颜色 |
| TUI | 不要求 | 全部 |

任何有意差异都要记录在 `PARITY.md`，并写一条测试说明“这是差异，不是 bug”。

### 2.5 移植优先级

```text
Tier A（主线，必须）
  ai: types / event-stream / streaming-json / faux / openai-compatible / models / auth / retry / overflow
  agent: loop / agent / queues
  coding-agent: messages / session-manager / system-prompt / tools / compaction / agent-session

Tier B（产品面，主线后段）
  cli print/json / rpc / extensions / mcp / skills / prompt templates

Tier C（可选进阶）
  anthropic / google / oauth / tui / durable / env / telemetry / evals

Tier D（明确不做）
  chord / codemode(JS) / 40+ provider 全量 / 图像生成 / 自动更新 / 包管理器
```

### 2.6 不移植清单（v1）

- 所有 Provider 的完整矩阵。先做 OpenAI-compatible，再做 Anthropic；其余按需。
- AWS Bedrock SigV4、Google Vertex、Azure 特例、Cloudflare Workers。
- OAuth 设备码、浏览器回调、订阅账号登录。
- 图像生成、分类器模型、图像压缩管线。
- QuickJS codemode 沙箱。Python 侧若需要，单独设计受限子进程，不复刻 JS 语义。
- Chord 热重载插件运行时。
- Durable 的存储引擎和任务图（作为可选轨道重写，不逐行移植）。
- TUI 的原生模块、Kitty/iTerm 图像协议、鼠标、3D 彩蛋。
- HTML 导出、bug report 上传、自动更新、包管理器。
- 评测 Docker 编排。用 pytest 场景 + 轻量评分器替代。
- **`deferred` 停止原因与 `DeferredHandle`**（延迟结果/批处理回取）。1.4.0 新增机制，属 durable 轨道；
  Python 侧 `StopReason` 保留该字面值以便读写会话文件，但不实现回取逻辑。
- **`AgentTool.replay: "never" | "safe"`**（副作用重放策略）。只有 durable 轨道需要，S06 的 `AgentTool` 不做该字段。
- **`ToolCall.thoughtSignature` / `ToolCall.namespace`**。前者是 Google 的思考上下文签名，后者是 Responses 的动态工具命名空间；
  Python 侧读入时放入 `extra` 原样保留，不建模、不发送。

---

## 3. 目标 Python 工程

### 3.1 目录结构

```text
ppi/                               # ← 仓库根即工作区（不是 python/ 子目录）
├── pyproject.toml                 # uv workspace 根（package = false）+ 工具链配置
├── uv.lock                        # 提交；精确版本唯一来源
├── .python-version                # 3.12
├── Makefile                       # sync / verify / test / lint / fmt
├── PARITY.md                      # 已知行为差异（S01 起维护）
├── README.md                      # 如何运行、如何做切片
├── AGENTS.md                      # 工程纪律（本仓库已有）
├── docs/
│   ├── learning/                  # 每切片学习文档 NNN-<topic>.md + source-baseline.md
│   ├── plan-review.md             # 对本文档的对账与修订依据
│   └── adr/                       # 架构决策记录（按需，不占位）
├── packages/
│   ├── braid-ai/
│   │   ├── pyproject.toml
│   │   ├── src/braid_ai/
│   │   │   ├── __init__.py
│   │   │   ├── types.py
│   │   │   ├── wire.py
│   │   │   ├── event_stream.py
│   │   │   ├── streaming_json.py
│   │   │   ├── models.py
│   │   │   ├── auth.py
│   │   │   ├── retry.py
│   │   │   ├── overflow.py
│   │   │   ├── providers/
│   │   │   │   ├── faux.py
│   │   │   │   ├── openai_compat.py
│   │   │   │   └── anthropic.py
│   │   │   └── utils/
│   │   │       ├── clock.py
│   │   │       ├── ids.py
│   │   │       ├── text.py
│   │   │       └── json.py
│   │   └── tests/
│   ├── braid-agent/
│   │   ├── pyproject.toml
│   │   ├── src/braid_agent/
│   │   │   ├── __init__.py
│   │   │   ├── types.py
│   │   │   ├── loop.py
│   │   │   ├── agent.py
│   │   │   ├── queues.py
│   │   │   └── tools.py
│   │   └── tests/
│   ├── braid-coding-agent/
│   │   ├── pyproject.toml
│   │   ├── src/braid_coding_agent/
│   │   │   ├── __init__.py
│   │   │   ├── messages.py
│   │   │   ├── cli.py
│   │   │   ├── session/
│   │   │   │   ├── entries.py
│   │   │   │   ├── manager.py
│   │   │   │   ├── projection.py
│   │   │   │   └── agent_session.py
│   │   │   ├── prompt/
│   │   │   │   ├── system_prompt.py
│   │   │   │   └── context_files.py
│   │   │   ├── tools/
│   │   │   │   ├── read.py
│   │   │   │   ├── write.py
│   │   │   │   ├── edit.py
│   │   │   │   ├── bash.py
│   │   │   │   ├── grep.py
│   │   │   │   ├── find.py
│   │   │   │   ├── ls.py
│   │   │   │   ├── truncate.py
│   │   │   │   └── mutation_queue.py
│   │   │   ├── compaction/
│   │   │   │   ├── tokens.py
│   │   │   │   ├── prepare.py
│   │   │   │   └── summarize.py
│   │   │   ├── modes/
│   │   │   │   ├── print.py
│   │   │   │   ├── json_mode.py
│   │   │   │   ├── rpc.py
│   │   │   │   └── repl.py
│   │   │   └── extensions/
│   │   │       ├── api.py
│   │   │       └── runner.py
│   │   └── tests/
│   ├── braid-tui/                    # S20 加入（可选轨道）
│   │   ├── pyproject.toml
│   │   ├── src/braid_tui/
│   │   │   ├── __init__.py
│   │   │   ├── renderer.py
│   │   │   ├── layout.py
│   │   │   └── components/
│   │   └── tests/
│   └── braid-mcp/                    # S19 加入
│       ├── pyproject.toml
│       ├── src/braid_mcp/
│       │   ├── __init__.py
│       │   ├── client.py
│       │   ├── protocol.py
│       │   └── transports/
│       │       ├── base.py
│       │       └── stdio.py
│       └── tests/
├── tests/                         # 跨包契约：冒烟、导入边界、CLI/RPC 子进程端到端
│   ├── test_smoke.py
│   ├── test_import_boundary.py
│   └── cli/                       # S13 起：subprocess 跑真实进程
├── fixtures/
│   ├── traces/                    # 事件序列 golden，一个场景一个目录（见 §6.3）
│   ├── sessions/                  # JSONL 会话样本
│   ├── messages/                  # S01 消息 wire 样本
│   ├── scripts/                   # S13/S16 的 faux 脚本（hello / summarize / repl）
│   ├── mcp/                       # S19 假 MCP Server
│   └── sse/                       # 录制的 Provider SSE
├── examples/
│   ├── s01_wire.py
│   ├── s03_stream.py
│   ├── s04_models.py
│   ├── s05_text.py
│   ├── s06_tool_loop.py
│   ├── s08_steering.py
│   ├── s09_session.py
│   ├── s10_tools.py
│   ├── s11_prompt.py
│   ├── s12_session.py
│   ├── s14_retry.py
│   ├── s15_compaction.py
│   ├── s18_extension.py
│   ├── s19_mcp.py
│   └── s20_tui.py
└── tools/
    └── parity/                    # 可选的 TS→Python trace 生成器
```

**测试放哪里（唯一规则）**

| 测试类型 | 位置 | 例子 |
|---|---|---|
| 单包内的单元/契约测试 | `packages/<pkg>/tests/` | `packages/braid-ai/tests/test_wire.py` |
| 跨包契约（导入边界、冒烟） | 根 `tests/` | `tests/test_import_boundary.py` |
| 真实进程端到端（CLI/RPC） | 根 `tests/cli/` | `tests/cli/test_print_mode.py` |

三条规则的理由：包内测试可以单独跑 `uv run pytest packages/braid-ai` 而不拖上别的包；
跨包与进程级测试天然要装齐所有成员，放根目录才不会形成反向依赖。
**本文档所有“验证命令”都按这张表写死路径，不再出现 `tests/test_xxx.py` 这种省略包名的写法。**

### 3.2 包边界规则

用 `tests/test_import_boundary.py` 强制执行（子进程里 `import` 后断言 `sys.modules`，不引入 `import-linter`，少一个依赖）：

```text
braid_ai         不得导入 braid_agent / braid_coding_agent
braid_agent      不得导入 braid_coding_agent
braid_coding_agent 可以导入前两者
tools/*       只能依赖 braid_ai/braid_agent 的类型、Operations 协议和标准库，不得依赖 CLI/会话
```

这条规则不是洁癖。它保证：

- Provider 可以单独测试。
- Agent Loop 可以在没有文件系统的情况下测试。
- 编码工具可以在临时目录、内存 FS、SSH 环境之间替换。

### 3.3 技术选型

| 领域 | 选择 | 理由 | 不选什么 |
|---|---|---|---|
| Python | 3.12 | 成熟的 `asyncio.TaskGroup`、类型语法、性能 | 3.13 新特性不是必需 |
| 包管理 | `uv` workspace | 快、锁文件严格、workspace 支持好 | pip + requirements 手写锁 |
| Lint/Format | `ruff` | 快，规则覆盖够 | flake8 + black + isort 组合 |
| 类型 | `pyright` strict（src） | 对 dataclass/Union 推断好 | mypy 也可以，但不要两套 |
| 测试 | `pytest` + `pytest-asyncio` | 生态成熟，异步测试简单 | unittest |
| HTTP | `httpx` | 支持 async、MockTransport、流式读取 | `aiohttp`（可以，但没明显优势） |
| SSE | 手写解析 | 协议简单，便于学习和调试 | 依赖 Provider SDK 黑盒 |
| JSON Schema | `jsonschema` | 与 Provider/MCP 的原始 schema 兼容 | 只用 pydantic，无法接 MCP |
| 数据模型 | dataclass + 显式 wire 映射 | 控制流式 partial、未知字段、序列化 | pydantic 全量建模（隐式转换多） |
| CLI | `argparse` | 零依赖，行为透明 | typer/click（后期可换） |
| REPL | `prompt_toolkit` | 行编辑、历史、补全 | 自己写 raw mode |
| 富文本 | `rich` | 表格、Markdown、语法高亮 | 自己写 ANSI |
| 终端 UI | 先 `rich`，后可选 Textual | 先解决可用性，再研究差分渲染 | 一开始就复刻 TUI |

### 3.4 TS → Python 语义映射

| TS | Python | 注意事项 |
|---|---|---|
| `AbortSignal` | `CancelToken`（`asyncio.Event` + reason） | 取消是协作式的；区分“用户取消”和“真实错误” |
| `Promise<T>` | `Awaitable[T]` / `asyncio.Task` | 不要在库内部随意 `create_task`，谁创建谁回收 |
| `AsyncIterable<T>` | `AsyncIterator[T]` | 用 `async for`，不要混用回调 |
| `structuredClone` | `copy.deepcopy` / 显式复制 | 流式 partial 必须复制后再 emit，避免订阅者改坏转录 |
| `JSON.stringify` | `json.dumps(..., ensure_ascii=False)` | 不保证 key 顺序；golden 比较解析后的结构 |
| discriminated union | `Literal` + dataclass + `match` | 反序列化时显式分派 |
| `interface` 结构化类型 | `typing.Protocol` | 运行时 `isinstance` 需要 `@runtime_checkable`，慎用 |
| `typebox` schema | `dict[str, Any]` JSON Schema | 工具作者可用 pydantic 生成 schema |
| `EventEmitter` | 显式 listener 列表 + `await` | 保持订阅顺序和 barrier 语义 |
| `performance.now()` | `time.monotonic()` | 只用于时长，不用于墙上时间 |
| `Date.now()` | `time.time_ns() // 1_000_000` | 消息时间戳是毫秒整数 |
| Node 事件循环 | `asyncio` | 单线程，但子进程/文件 IO 仍要并发控制 |

### 3.5 Python 代码风格（等价于本仓库的 AGENTS.md）

- 全量类型标注；公共 API 必须有 docstring；内部函数允许短注释。
- `from __future__ import annotations` 统一开启。
- 不用 `Any`，除非在 JSON/Schema/第三方边界；边界处用 `JsonValue` 别名。
- 单行 helper 如果只有一个调用点，直接内联。
- 不用可变默认参数；dataclass 用 `field(default_factory=...)`。
- 不用隐式 `**kwargs` 传递核心参数；显式列出。
- 模块级导入；禁止函数内动态导入（除非解决循环依赖，且要注释原因）。
- 异常只用于真正的错误；工具失败优先转成 `is_error=True` 的结果。
- 不在库里 `print`；日志用 `logging`，CLI 负责输出。
- 文件读写一律 `pathlib.Path`；跨平台路径在进入提示词前统一成 `/`。
- 测试不依赖执行顺序；每个测试自己创建临时目录和事件循环。
- 不为了“以后可能用”加参数；YAGNI。

### 3.6 可复现性设计

必须在 S00 就定下，后面每个切片都受益：

1. **时钟注入**：`Clock` 协议提供 `now_ms()` 和 `monotonic_ms()`。测试用 `FakeClock`。
2. **ID 注入**：`IdGenerator` 提供 `message_id()`、`entry_id()`、`tool_call_id()`。测试用递增序列。
3. **随机注入**：Faux Provider 的 chunk 切分用 `random.Random(seed)`。
4. **HTTP 注入**：Provider 接受 `httpx.AsyncClient` 或 `Transport`，测试用 `MockTransport`。
5. **路径注入**：工具接受 `cwd` 和 `Operations`；测试用 `tmp_path`。
6. **Golden 归一化**：比较前把时间戳、时长、ID、临时路径替换成占位符。
7. **离线默认**：在 `[tool.pytest.ini_options]` 注册 `network` marker，默认 `-m "not network"`。
8. **锁文件**：`uv.lock` 提交，是精确版本的唯一来源；`pyproject.toml` 只写下界范围（`>=x.y`），**不写 `==`**——
   workspace 内多个包共享依赖时，`==` 会制造无法同时满足的约束，并阻断安全升级。
   CI 用 `uv sync --frozen` + `uv lock --check` 防漂移。

---

## 4. 切片总览

### 4.1 路线图

| 阶段 | 切片 | 名称 | 主要产出 | 依赖 |
|---|---|---|---|---|
| P0 基础 | S00 | 工程骨架与验证基线 | workspace、Makefile、冒烟测试、学习文档 | 无 |
| P0 | S01 | 协议类型与 JSON 往返 | `braid_ai.types`、wire 映射 | S00 |
| P0 | S02 | 事件流与 Faux Provider | `event_stream`、`faux` | S01 |
| P1 模型边界 | S03 | OpenAI-compatible Provider | SSE 解析、流归一化 | S02 |
| P1 | S04 | 模型注册、凭证与 facade | `Models`、auth、`stream_simple` | S03 |
| P2 内核 | S05 | 最小 Agent Loop | 无工具的单回合循环 | S04 |
| P2 | S06 | 工具调用闭环 | 顺序工具执行、结果消息 | S05 |
| P2 | S07 | 并行工具与钩子 | 并发、before/after、terminate | S06 |
| P2 | S08 | 有状态 Agent 与队列 | state、steer、follow-up、abort | S07 |
| P3 编码核心 | S09 | 会话树与持久化 | JSONL、branch、resume | S08 |
| P3 | S10 | 编码工具集 | read/write/edit/bash/grep/find/ls | S09 |
| P3 | S11 | 系统提示词与工具装载 | sections、context files、loadout diff | S10 |
| P3 | S12 | AgentSession 编排 | 组合根、持久化、模型切换 | S11 |
| P4 产品面 | S13 | CLI print/json | `-p`、`--mode json`、退出码 | S12 |
| P4 | S14 | 重试与溢出恢复 | retry、overflow、恢复钩子 | S13 |
| P4 | S15 | 压缩 | 预算、切点、摘要、重建 | S14 |
| P4 | S16 | 交互式 REPL | 流式渲染、slash 命令 | S15 |
| P4 | S17 | RPC 模式 | JSONL 命令/响应/事件 | S16 |
| P5 生态 | S18 | 扩展机制 | hook、注册、隔离 | S17 |
| P5 | S19 | MCP 客户端 | stdio、tools/list、tools/call | S18 |
| P6 进阶 | S20 | TUI（可选） | 差分渲染、组件 | S19 |
| 可选 | T1 | Anthropic Provider | 第二实现验证抽象 | S04 |
| 可选 | T2 | Durable 轨道 | journal、wake、replay | S15 |
| 可选 | T3 | 评测轨道 | 场景、评分、报告 | S12 |

### 4.2 依赖图

```text
S00 → S01 → S02 → S03 → S04 → S05 → S06 → S07 → S08
                                      │
                                      └────────────→ T1

S08 → S09 → S10 → S11 → S12 → S13 → S14 → S15 → S16 → S17 → S18 → S19 → S20
                                                              │
                                                              └→ T3
S15 → T2
```

规则：

- 不允许跳过 S05 直接做 S12；否则你会在一个无法解释的循环上叠产品逻辑。
- T1 可以随时插入，它是“抽象是否成立”的检验，不阻塞主线。
- T2/T3 只在 M4 之后开始。

### 4.3 每个切片的统一模板

每个切片都必须回答：

```text
目标：一句话，可验证。
学到什么：2–4 个 Harness 机制 + 1 个面试问题。
上游源码：读哪些文件，读到什么程度。
交付物：新增/修改的模块与公开 API。
契约：必须成立的不变量。
测试：happy path + 至少两条失败路径 + golden。
验证命令：一条能复制执行的命令。
非目标：本切片明确不做什么。
坑：Python/异步/协议层面的常见错误。
```

完成定义（DoD）：

- [ ] 公开 API 有类型标注和 docstring。
- [ ] 测试覆盖 happy path + 两条失败路径。
- [ ] 至少一个 golden fixture 或快照测试。
- [ ] 有一条离线示例命令。
- [ ] `make verify` 全绿。
- [ ] `PARITY.md` 更新（如有意差异）。
- [ ] 学习笔记写完（模板见 7.2）。
- [ ] 提交信息符合约定，打 tag `py-slice-XX`。

---

## 5. 切片详述

### S00 — 工程骨架与验证基线

**目标**：从空目录开始，`make verify` 能在无网络环境下稳定通过。

**学到什么**

- 为什么先建“可行走的骨架”，而不是先写核心类。
- 可复现构建的四个要素：解释器版本、锁文件、固定工具链、离线测试。
- 一致性契约为什么要在第一行代码前写下来。

**上游源码**

- `packages/agent/package.json`、`packages/ai/package.json`（依赖清单即包边界与同版本发布策略）。
- `packages/ai/src/types.ts` 顶部（先看导出面，确认“模型边界层”有多大）。
- 本仓库 `AGENTS.md`（工程纪律，等价于上游根 `AGENTS.md` 的角色）。
- 注意：本地 `pi/` 快照只有 `packages/`，**没有根 `package.json`、没有根 `AGENTS.md`、没有 `.git`**，
  所以无法引用根级脚本组织，本地也跑不了 `git log`。参考 commit 与 `packages` 子树哈希
  记录在 `docs/learning/source-baseline.md` §1，取法与复核命令在同文件 §3。

**交付物**

```text
pyproject.toml                     # workspace 根（package = false）+ 工具链
uv.lock
.python-version
Makefile
packages/braid-ai/pyproject.toml
packages/braid-ai/src/braid_ai/__init__.py
packages/braid-agent/pyproject.toml
packages/braid-agent/src/braid_agent/__init__.py
packages/braid-coding-agent/pyproject.toml
packages/braid-coding-agent/src/braid_coding_agent/__init__.py
tests/test_smoke.py
docs/learning/001-workspace-skeleton.md   # 学习文档（template 见 7.2）
```

ADR（`docs/adr/0001-parity-contract.md`）推迟到 S01：契约表的正式版本要等第一条 wire 映射落地后再写，
现在写只会是空话，且和本文档 §2.4 重复。

`Makefile` 目标：

```make
sync:
	uv sync

verify:
	uv run ruff check .
	uv run ruff format --check .
	uv run pyright
	uv run pytest -q

test:
	uv run pytest -q

fmt:
	uv run ruff format .
	uv run ruff check --fix .
```

**契约**

- `braid_ai.__version__` 可读。
- 三个包都能被导入；依赖方向先靠 `pyproject.toml` 声明，S01 加自动边界测试。
- 裸 `uv sync` 就能装好三个成员包（不要求用户记住 `--all-packages`）。
- `pytest` 默认不访问网络。

**测试**

- `test_smoke.py`：导入三个包，断言版本字符串非空。
- `test_no_network.py`： monkeypatch `socket.socket`，确认测试进程没有网络调用（可选，S03 再做）。

**验证命令**

```bash
make verify
```

**非目标**

- 不写任何消息类型、Provider、Agent 代码。
- 不配置 CI 矩阵（可以留一个最小 workflow）。

**坑**

- 不要在 workspace 根放 `src/`；每个包独立 `src/`，否则导入边界会糊掉。
- 成员包互相引用**必须**写 `[tool.uv.sources] braid-ai = { workspace = true }`；否则 uv 会去索引里找同名发行包，
  报 “is included as a workspace member, but is missing an entry in `tool.uv.sources`”。
- 裸 `uv sync` 只装**根本身**的依赖。根是虚拟项目（`package = false`）时，若不把成员写进根的 `dependencies`，
  成员不会被安装（实测只装工具链）；要么根聚合成员，要么统一用 `uv sync --all-packages`。
- `pyright` 对 workspace 包的解析需要 `pyproject.toml` 里的 `[tool.pyright]` + `venvPath`/`venv`；先跑通再写代码。
  用 `uv run pyright --outputjson | python3 -c "...['summary']"` 确认 `filesAnalyzed > 0`，
  否则“0 error”可能只是没分析到文件。
- `ruff format` 默认会重排 Markdown 里的代码块，把本文档这类“手写草图”改得面目全非；
  用 `extend-exclude = ["**/*.md"]` 排除。
- 中文注释会被 `RUF001/002/003` 判为“歧义 Unicode”（全角标点）；按项目语言约定关掉这三条，而不是改注释。
- `pytest-asyncio` 的模式要固定（`asyncio_mode = "auto"` 或显式 marker），不要两种混用。

---

### S01 — 协议类型与 JSON 往返

**目标**：能把一份真实的 Pi 消息 JSON 读入 Python 对象，再原样写回，结构相等。

**学到什么**

- 转录是数据，不是“聊天记录列表”；每条消息的角色和内容块有严格语义。
- 为什么 `AgentMessage` 要允许应用自定义角色，而 `Message` 只允许四种 LLM 角色。
- 前向兼容：未知字段应该保留还是丢弃？为什么会话恢复场景更倾向保留。

**上游源码**

- `packages/ai/src/types.ts`（全文，重点：`SystemMessage`、`AssistantMessage`、`ToolResultMessage`、`Usage`、`StopReason`、`Model`、`Tool`）。
- `packages/ai/src/utils/text.ts`（系统消息文本重放）。
- `packages/coding-agent/docs/message-types.md`。
- `packages/coding-agent/docs/session-format.md` 的 `SessionMessageEntry` 部分。

**交付物**

`braid_ai/types.py`：

```python
@dataclass(slots=True)
class TextContent:
    type: Literal["text"] = "text"
    text: str = ""

@dataclass(slots=True)
class ThinkingContent:
    type: Literal["thinking"] = "thinking"
    thinking: str = ""
    thinking_signature: str | None = None
    redacted: bool = False

@dataclass(slots=True)
class ImageContent:
    type: Literal["image"] = "image"
    data: str = ""          # base64
    mime_type: str = ""

@dataclass(slots=True)
class ToolCall:
    type: Literal["toolCall"] = "toolCall"
    id: str = ""
    name: str = ""
    arguments: dict[str, JsonValue] = field(default_factory=dict)
    arguments_error: str | None = None

@dataclass(slots=True)
class Usage:
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    total_tokens: int = 0
    cost: Cost = field(default_factory=Cost)

@dataclass(slots=True)
class AssistantMessage:
    role: Literal["assistant"] = "assistant"
    content: list[TextContent | ThinkingContent | ToolCall] = field(default_factory=list)
    api: str = ""
    provider: str = ""
    model: str = ""
    usage: Usage = field(default_factory=Usage)
    stop_reason: StopReason = "pending"
    error_message: str | None = None
    timestamp: int = 0
    # ... 其余字段
    extra: dict[str, JsonValue] = field(default_factory=dict)
```

`braid_ai/wire.py`：

- `message_to_wire(message) -> dict`
- `message_from_wire(data) -> Message`
- `system_message_text(message) -> str`（按 sections 顺序重放）
- 显式处理 `content: str | list[...]` 的两种形态：读入保留原形态，只在需要文本时归一化。

**契约**

- 内部用 `snake_case`；wire 用 `camelCase`。
- 时间戳是毫秒整数，不是浮点，不是 ISO 字符串（会话 entry 的时间戳才是 ISO）。
- `content` 有两种合法形态：`str` 或内容块数组。**读入时保留原形态**，只在构造 Provider 请求或重放系统消息文本时归一化。
  `from_wire → to_wire` 要求“语义相等，且未触碰的字段形态不变”——若读入即改写形态，往返测试就分不清
  “差异来自归一化”还是“差异来自 bug”。
- 未知字段进入 `extra`，写回时合并；显式字段优先。
- `None` 字段在 wire 中省略，不写 `null`（除非 TS 侧明确写 `null`）。

**测试**

- `fixtures/messages/*.json` 至少 8 份：system（含 sections/toolsAdded）、user 文本、user 图片、assistant 文本、assistant thinking、assistant toolCall、toolResult 成功、toolResult 错误。
- 每份 fixture：`from_wire → to_wire` 结构相等。
- 形态保持：`content` 为字符串的 user/system 消息往返后仍是字符串；另一条测试断言“归一化后的语义与数组形态一致”。
- 未知字段保留测试：加 `"futureField": 1`，往返后仍在。
- 时间戳类型测试：读入后是 `int`，不是 `float`。
- 系统消息重放测试：`content + sections` 的顺序和 TS 一致。
- 导入边界测试（`tests/test_import_boundary.py`，放在根目录）：子进程里 `import braid_ai` 后，断言 `braid_agent`/`braid_coding_agent` 不在 `sys.modules`。

**验证命令**

```bash
uv run pytest packages/braid-ai/tests/test_wire.py -q
uv run python examples/s01_wire.py
```

**非目标**

- 不做流式事件、不做 Provider、不做会话存储。
- 不引入 pydantic 作为核心模型。

**坑**

- dataclass 的 `slots=True` 与 `extra` 动态字段冲突；`extra` 是显式字段，不要 `setattr`。
- `bool` 是 `int` 的子类；校验时间戳时不要只用 `isinstance(x, int)`。
- JSON 中的 `1.0` 会被解析成 `float`；如果 TS 写出的是整数，Python 要显式 `int()` 并测试。
- 不要在 `__eq__` 里忽略 `extra`，否则未知字段测试会假通过。

---

### S02 — 事件流与 Faux Provider

**目标**：用脚本化响应驱动一次完整的流式助手消息，事件序列与 golden 完全一致。

**学到什么**

- 为什么 Provider 失败必须编码进流，而不是抛异常穿透 Agent Loop。
- `done` 事件和流 `end()` 的区别：前者携带最终消息，后者只是关闭迭代器。
- 为什么流要记录 `duration_ms`，以及为什么“转发别处开始的响应”不应该被计时。

**上游源码**

- `packages/ai/src/utils/event-stream.ts`（全文）。
- `packages/ai/src/providers/faux.ts`（全文）。
- `packages/ai/src/types.ts` 的 `AssistantMessageEvent`。
- `packages/agent/README.md` 的 “Event Flow”。

**交付物**

`braid_ai/event_stream.py`：

```python
class EventStream(Generic[T, R]):
    def __init__(self, is_complete: Callable[[T], bool], extract_result: Callable[[T], R]) -> None: ...
    def push(self, event: T) -> None: ...
    def end(self, result: R | None = None) -> None: ...
    def __aiter__(self) -> AsyncIterator[T]: ...
    async def result(self) -> R: ...
```

`braid_ai/providers/faux.py`：

```python
class FauxProvider:
    def __init__(self, *, seed: int = 0, chunk_size: tuple[int, int] = (3, 5)) -> None: ...
    def set_responses(self, responses: Sequence[FauxResponse]) -> None: ...
    def stream(self, model, context, options) -> AssistantMessageEventStream: ...
    def stream_simple(self, model, context, options) -> AssistantMessageEventStream: ...
```

`FauxResponse` 支持：

- `text="..."`、`thinking="..."`、`tool_call=ToolCall(...)`。
- `stop_reason`、`error_message`。
- 函数形式：`(context, options, state, model) -> AssistantMessage`，用于动态断言。

**契约**

- 事件顺序：`start` → 每个内容块的 `*_start` / `*_delta` / `*_end` → `done` 或 `error`。
- `partial` 是“到目前为止的完整消息副本”，不是可变引用；每次 emit 前复制。
- `error` 事件的 `error` 是最终 `AssistantMessage`，`stop_reason` 为 `error` 或 `aborted`。
- `result()` 在流关闭后返回最终消息；未关闭时等待。
- `duration_ms` 只在 `done`/`error` 的最终消息上设置，且只在消息时间戳不早于流创建时间时设置。
- 没有更多脚本响应时，返回一个 `error` 消息，而不是抛异常。

**测试**

- 纯文本：事件序列 golden；`result()` 等于 `done.message`。
- thinking + text：块顺序、`contentIndex` 正确。
- toolCall：`toolcall_start` 的 `arguments` 可以是 `{}` 或部分值；`toolcall_end` 的 `toolCall` 是完整参数。
- abort：在第一个 delta 后取消，得到 `error` + `aborted`，没有 `done`。
- 无响应：得到 `error`，`error_message` 包含 “No more faux responses queued”。
- 消费者慢：用 `asyncio.sleep(0)` 和缓冲队列验证不丢事件。

**验证命令**

```bash
uv run pytest packages/braid-ai/tests/test_event_stream.py packages/braid-ai/tests/test_faux.py -q
```

**非目标**

- 不解析真实 SSE。
- 不做 streaming JSON 的容错解析（S03 再做）。

**坑**

- 用 `asyncio.Queue` 时，`end()` 必须唤醒所有等待者；只 `put` 一个哨兵会漏掉多个消费者。
- `result()` 的 Future 只能设置一次；`end()` 和完成事件都可能触发，要幂等。
- 不要在 `push()` 里 `await` 消费者；那会把生产者拖死。TS 侧是同步 push，Python 侧也应非阻塞。
- 复制 partial 时用 `copy.deepcopy` 或显式重建；浅拷贝会让所有事件共享同一个 content 列表。

---

### S03 — OpenAI-compatible Provider

**目标**：对真实 OpenAI-compatible 端点（DeepSeek/Qwen/Moonshot/vLLM）完成流式文本、推理内容和工具调用解析；用录制的 SSE 离线验证。

**学到什么**

- Provider 适配器的职责是“归一化”，不是“实现业务”。
- SSE 帧、`data:` 行、`[DONE]`、多行 data、注释行、CRLF 的处理。
- 工具调用参数是增量 JSON，必须容错解析；完整参数只在结束时可信。
- `finish_reason` 到 `stop_reason` 的映射，以及 `length` 的特殊性。

**上游源码**

- `packages/ai/src/api/openai-completions.ts`（重点：请求构造、流循环、tool call 累积、usage、错误）。
- `packages/ai/src/utils/streaming-json.ts`（全文；Python 侧先实现简化版，S03 末补齐容错）。
- `packages/ai/src/utils/json-parse.ts`（完整参数解析与 `argumentsError`）。
- `packages/ai/src/utils/abort.ts`。

**交付物**

`braid_ai/providers/openai_compat.py`：

```python
@dataclass(slots=True)
class OpenAICompatConfig:
    base_url: str
    api_key: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    include_usage: bool = True

class OpenAICompatProvider:
    def __init__(self, config: OpenAICompatConfig, *, client: httpx.AsyncClient | None = None) -> None: ...
    def stream(self, model: Model, context: TranscriptContext, options: StreamOptions) -> AssistantMessageEventStream: ...
    def stream_simple(self, model, context, options: SimpleStreamOptions) -> AssistantMessageEventStream: ...
```

`braid_ai/streaming_json.py`：

```python
class StreamingJsonParser:
    def append(self, text: str) -> None: ...
    def snapshot(self) -> JsonValue | None: ...

class ToolCallArgumentsStream:
    def append(self, delta: str) -> dict[str, JsonValue]: ...
    def finish(self) -> tuple[dict[str, JsonValue], str | None]: ...
```

**请求映射**

- `system` 消息合并为 `messages[0]` 的 `system`（或按 Provider 要求就地发送）。
- `user` 文本/图片 → `content` 数组（图片用 `image_url` data URL）。
- `assistant` 文本/thinking/toolCall → `content` + `tool_calls`。
- `toolResult` → `role: "tool"`，`tool_call_id`。
- 工具声明 → `tools: [{"type":"function","function":{...}}]`。
- `reasoning` → `reasoning_effort`（如果模型支持）；否则忽略并记录。
- `max_tokens`、`temperature`、`tool_choice` 按配置传入。

**响应映射**

| Provider | Pi |
|---|---|
| `finish_reason: "stop"` | `stop` |
| `"length"` | `length` |
| `"tool_calls"` | `toolUse` |
| `"content_filter"` | `error` + message |
| 无 `finish_reason` 但流结束 | `error`（不完整流） |
| HTTP 非 2xx | `error` + 状态码/正文摘要 |
| 网络异常 | `error` + 异常文本 |

**契约**

- 返回流之后，任何请求/解析/运行时失败都不能抛异常；必须转成 `error` 事件。
- `toolcall_delta` 的 `partial.arguments` 是“目前能解析出的对象”，允许为空；`toolcall_end` 的 `toolCall.arguments` 是完整解析结果。
- 完整参数不是合法 JSON 对象时，`arguments = {}`，`arguments_error` 记录问题和原文；Agent Loop 随后会把它当作参数校验失败。
- 收到 `[DONE]` 后必须结束流；没有 `[DONE]` 但连接关闭，按不完整流处理。
- 取消时关闭 HTTP 连接，并发出 `aborted` 消息。

**测试**

`fixtures/sse/` 录制：

- `text_basic.sse`：纯文本 + usage。
- `reasoning.sse`：`reasoning_content` 增量。
- `tool_single.sse`：一个工具调用，参数分多块。
- `tool_multi.sse`：两个工具调用交错。
- `length.sse`：`finish_reason=length`。
- `http_429.json`：错误响应体。
- `malformed.sse`：坏 JSON 行、缺少 `[DONE]`。

测试用 `httpx.MockTransport` 返回这些字节流，断言：

- 事件序列与 golden 一致。
- 工具参数快照逐步增长，最终参数精确。
- 非法参数得到 `arguments_error`。
- 429 得到 `error`，不抛异常。
- 取消后没有后续事件。

**验证命令**

```bash
uv run pytest packages/braid-ai/tests/providers/test_openai_compat.py -q
uv run python examples/s03_stream.py --fixture fixtures/sse/tool_single.sse
```

**非目标**

- 不做 Anthropic、Google、Bedrock。
- 不做 OAuth。
- 不做图片输入（先留接口）。

**坑**

- SSE 的 `data:` 可能有多行；要按空行分帧，不能按行直接 `json.loads`。
- 有些服务在最后一个 chunk 才给 usage；不要在第一块就假定 usage 完整。
- 工具的 `id` 和 `name` 可能只在第一个 delta 出现；后续 delta 只有 `index` 和 `arguments`。
- `content` 可能是 `null`；`delta` 可能没有 `content` 字段；所有字段都要防御式读取。
- 不要在 `async for` 里做阻塞的文件写入；会拖慢整个流。

---

### S04 — 模型注册、凭证与 Stream Facade

**目标**：用统一入口按 `provider/model` 选择模型、解析凭证、调用正确的 Provider，并在缺少凭证时给出可操作的错误。

**学到什么**

- 模型目录（能力/价格/上下文窗口）、Provider（传输）、凭证（认证）是三件事，不能揉在一起。
- 为什么 API Key 要在每次请求前解析，而不是启动时解析一次（长任务中的短期 Token）。
- 模型能力如何影响请求参数（reasoning、图片输入、最大输出）。

**上游源码**

- `packages/ai/src/models.ts`（`Models` 类、`stream`/`streamSimple`、provider 注册）。
- `packages/ai/src/models-store.ts`（持久化目录，可先简化）。
- `packages/ai/src/auth/resolve.ts`、`auth/types.ts`。
- `packages/coding-agent/src/core/model-resolver.ts`（选择与模糊匹配，可后置）。

**交付物**

`braid_ai/models.py` —— 一个对象同时负责“注册 + 分发”，与上游 `Models` 接口一致：

```python
class Models:
    def __init__(self, *, auth: AuthResolver | None = None) -> None: ...
    def set_provider(self, provider: Provider) -> None: ...      # 上游 createModels().setProvider(...)
    def get_model(self, provider: str, model_id: str) -> Model | None: ...
    def list_models(self) -> list[Model]: ...
    def stream(self, model: Model, context: TranscriptContext, options: StreamOptions) -> AssistantMessageEventStream: ...
    def stream_simple(self, model: Model, context: TranscriptContext, options: SimpleStreamOptions) -> AssistantMessageEventStream: ...

class Provider(Protocol):
    id: str
    def stream(self, model, context, options) -> AssistantMessageEventStream: ...
    def stream_simple(self, model, context, options) -> AssistantMessageEventStream: ...

class AuthResolver:
    def resolve(self, provider: str) -> str | None: ...
```

**不要再拆出独立的 `ModelRegistry`**：上游没有这一层，provider 表就在 `Models` 内部
（`models.ts` 的 `Models` 接口、`createModels()`、`createProvider()`）。
拆成两个对象就要维护两份 provider 表，S03 的 fake provider 与 S12 的模型切换都得同步两处——
这正是 §2.3-2 禁止的“没有两个调用点却先造抽象”。

**契约**

- `provider/model` 唯一标识一个模型；同一 `provider.id` 再次 `set_provider` 视为**替换**（与上游一致），
  同一 provider 内的模型 id 冲突才报错。
- 凭证优先级：显式参数 > 环境变量 > 配置文件 > 无。
- 缺少凭证时，`stream_simple` 可以在返回流之前同步抛错（与 TS 的“直接调用可同步抛错”一致）；返回流之后的失败必须编码进流。
- 模型能力校验：不支持图片的模型收到图片时，返回错误结果，而不是静默丢弃。
- `reasoning` 级别不在模型支持范围内时，钳制到最近的支持级别，并记录实际级别。

**测试**

- 注册/查找/重复注册。
- 凭证优先级（用 monkeypatch 环境变量）。
- 缺凭证错误信息包含 Provider 和可操作建议。
- 模型能力钳制：`off`/`high` 在不支持 reasoning 的模型上。
- `stream_simple` 确实调用了正确的 Provider（用 fake provider 记录调用）。

**验证命令**

```bash
uv run pytest packages/braid-ai/tests/test_models.py -q
uv run python examples/s04_models.py
```

**非目标**

- 不做模型目录的网络刷新。
- 不做 OAuth。
- 不做模糊匹配（S13 再做）。

**坑**

- 环境变量名不要硬编码在 Provider 里；用 Provider 自己的 `env_keys`。
- 不要把 API Key 写进日志或异常消息。
- `Model` 是数据类，不要让它持有 HTTP 客户端；否则序列化和测试都会变重。

---

### S05 — 最小 Agent Loop（无工具）

**目标**：给定一段 prompt，完成一次完整的流式助手回合，事件顺序与 golden 一致；错误和取消都不会抛穿。

**学到什么**

- 回合状态机：`agent_start → turn_start → 用户消息 → 助手流 → turn_end → agent_end`。
- `transformContext` 和 `convertToLlm` 的职责边界。
- 为什么“最终消息”要在 `error`/`aborted` 时也写入转录。
- 为什么低层循环只负责“产生消息”，不负责“持久化”。

**上游源码**

- `packages/agent/src/agent-loop.ts`（重点：`runAgentLoop`、`runLoop`、`streamAssistantResponse`）。
- `packages/agent/src/types.ts`（`AgentMessage`、`AgentEvent`、`AgentLoopConfig`）。
- `packages/agent/README.md` 的 “Event Flow”。

**交付物**

`braid_agent/types.py`：

```python
@dataclass(slots=True)
class AgentContext:
    messages: list[AgentMessage]
    tools: list[AgentTool] = field(default_factory=list)

@dataclass(slots=True)
class AgentLoopConfig:
    model: Model
    convert_to_llm: Callable[[list[AgentMessage]], Awaitable[list[Message]]]
    transform_context: Callable[[list[AgentMessage], CancelToken | None], Awaitable[list[AgentMessage]]] | None = None
    get_api_key: Callable[[str], Awaitable[str | None]] | None = None
    # ... 其余钩子留到后续切片
```

`braid_agent/loop.py`：

```python
def agent_loop(
    prompts: list[AgentMessage],
    context: AgentContext,
    config: AgentLoopConfig,
    signal: CancelToken | None,
    stream_fn: StreamFn,
) -> EventStream[AgentEvent, list[AgentMessage]]: ...

async def run_agent_loop(...) -> list[AgentMessage]: ...

def agent_loop_continue(...) -> EventStream[AgentEvent, list[AgentMessage]]: ...
```

**契约**

- `prompts` 先追加到上下文，再发 `message_start` / `message_end`。
- 每个回合只发一次 `turn_start`；助手消息完成或失败后发一次 `turn_end`。
- `message_update` 只用于助手消息的流式增量；用户/工具结果只有 start/end。
- 流结束后，最终消息替换上下文中的 partial；不能留下两个助手消息。
- `stop_reason=error` 或 `aborted` 时：发 `turn_end`，然后 `agent_end`，不进入工具执行。
- `convert_to_llm` 抛异常视为编程错误：低层循环会中断；`Agent` 层捕获后生成 error 消息并结束（与 TS 的分层行为一致，测试固定）。
- `transform_context` 在 `convert_to_llm` 之前调用，且只调用一次。

**测试**

- 纯文本：事件序列 golden（与 TS README 的顺序一致）。
- 两轮 prompt：第二次 `prompt` 从已有上下文继续。
- Provider error：`agent_start` → 用户消息 → `turn_start` → error 助手消息 → `turn_end` → `agent_end`。
- 取消：在第一个 delta 后 abort，得到 `aborted`，没有 `done`。
- `convert_to_llm` 抛异常：得到 error 消息，循环不崩。
- `transform_context` 顺序：用记录调用的 fake，断言先 transform 后 convert。

**验证命令**

```bash
uv run pytest packages/braid-agent/tests/test_agent_loop_text.py -q
uv run python examples/s05_text.py --script fixtures/traces/s05_text/input.json
```

**非目标**

- 不做工具调用。
- 不做队列、持久化、重试。

**坑**

- 不要在 `streamAssistantResponse` 里直接 `await response.result()` 再发事件；必须先迭代事件，否则流式 UI 看不到增量。
- partial 消息在上下文中的位置要精确替换；用索引而不是“最后一条”更稳。
- 如果 Provider 没有发 `start` 就直接 `done`，循环仍要补一个 `message_start`。
- `turn_start` 的时机：第一次在 `agent_start` 之后；后续在 `prepareNextTurn` 之后、消息注入之前。

---

### S06 — 工具调用闭环（顺序执行）

**目标**：助手发出一个工具调用，Agent 校验参数、执行工具、把结果作为 `toolResult` 消息送回模型，并完成下一回合。

**学到什么**

- 工具结果的正确形态：独立消息、`toolCallId` 关联、`isError` 标记、`details` 与模型可见内容分离。
- 为什么工具失败要“抛异常或返回 is_error”，而不是把错误写进普通文本。
- 参数校验发生在执行之前；校验失败也是一种工具结果。
- `stop_reason=length` 时，所有工具调用都可能被截断，不能执行。

**上游源码**

- `packages/agent/src/agent-loop.ts` 的 `executeToolCalls`、`prepareToolCall`、`executePreparedToolCall`、`finalizeExecutedToolCall`、`createToolResultMessage`。
- `packages/agent/src/types.ts` 的 `AgentTool`、`AgentToolResult`、`AgentToolCallOutcome`。
- `packages/agent/README.md` 的 “Tools” 和 “Error Handling”。

**交付物**

`braid_agent/tools.py`：

```python
@dataclass(slots=True)
class AgentTool:
    name: str
    label: str
    description: str
    parameters: dict[str, JsonValue]      # JSON Schema
    execute: Callable[[str, dict, CancelToken | None, UpdateFn | None], Awaitable[AgentToolResult]]
    prepare_arguments: Callable[[object], dict] | None = None
    output_schema: dict | None = None
    execution_mode: Literal["sequential", "parallel"] | None = None

@dataclass(slots=True)
class AgentToolResult:
    content: list[TextContent | ImageContent]
    details: JsonValue | None = None
    structured_content: JsonValue | None = None
    is_error: bool = False
    terminate: bool = False
    usage: Usage | None = None
```

`braid_agent/loop.py` 增加：

```python
async def run_tool_call(tool_call: ToolCall, options: RunToolCallOptions) -> AgentToolCallOutcome: ...
```

**契约**

- 未知工具：生成 `is_error=True` 的结果，内容为 `Tool <name> not found`，循环继续。
- 参数准备：`prepare_arguments` 先于校验；它可以把旧格式参数修成当前 schema。
- 校验失败：生成 `is_error=True` 的结果，内容包含校验错误；不执行工具。
- 工具抛异常：捕获，生成 `is_error=True` 的结果；不中断循环。
- 工具返回 `is_error=True`：保留 `details` 和 `structured_content`，模型看到错误内容。
- `stop_reason=length` 且有工具调用：不执行任何工具，为每个调用生成错误结果，提示模型重新发起。
- 工具结果消息顺序：与助手消息中的工具调用顺序一致（顺序模式下天然一致）。
- **与上游默认值的已知差异**：上游 `toolExecution` 默认 `"parallel"`，本切片固定顺序执行。
  在 `PARITY.md` 记一条“S06 阶段默认串行、S07 起对齐”，并让 S06 的 golden 只断言消息序列，
  不断言事件并发顺序——否则这份 golden 到 S07 会被迫重写。
- 工具执行时长：用单调时钟测量，写入 `duration_ms`；未执行时省略。

**测试**

- happy path：`read` 假工具返回内容 → 第二次助手响应 “done”；断言消息序列 `user, assistant(toolCall), toolResult, assistant(text)`。
- 未知工具：错误结果 + 循环继续。
- 参数非法：错误结果；工具 `execute` 未被调用。
- 工具抛异常：错误结果；循环继续。
- `stop_reason=length`：工具未执行；每个调用都有错误结果。
- `before_tool_call` 阻断：错误结果，`terminate` 可选。
- 结果内容为空：规范化为 `[]`，不把 `None` 写进转录。

**验证命令**

```bash
uv run pytest packages/braid-agent/tests/test_agent_loop_tools.py -q
uv run python examples/s06_tool_loop.py --script fixtures/traces/s06_tool_loop/input.json
```

**非目标**

- 不做并行执行。
- 不做 after hook 的结果覆盖。
- 不做真实文件工具（S10）。

**坑**

- 工具调用参数在助手消息里是 `dict`，但流式 partial 可能是 `{}`；不要在 partial 上执行工具。
- 结果消息的 `content` 必须是数组；TS 侧对无 content 的工具结果做了规范化，Python 也要。
- 不要在工具执行失败时把异常继续抛给上层；那会跳过 `turn_end`，UI 会卡在“执行中”。
- `duration_ms` 不要用 `time.time()` 计算；系统时钟跳变会产生负数。

---

### S07 — 并行工具与钩子

**目标**：同一助手消息里的多个工具调用可以并发执行，但事件和结果消息的顺序仍然确定；before/after 钩子可以阻断、改写、终止。

**学到什么**

- 为什么“预检顺序、执行并发、结束事件按完成顺序、结果消息按源顺序”。
- `terminate` 为什么要求“整批所有结果都为 true”才生效。
- Hook 的合并语义：字段级替换，不做深合并。
- 并发下的取消传播：未开始的调用要立刻得到 aborted 结果。

**上游源码**

- `packages/agent/src/agent-loop.ts` 的 `executeToolCallsParallel`、`finalizeExecutedToolCall`、`shouldTerminateToolBatch`。
- `packages/agent/src/types.ts` 的 `BeforeToolCallResult`、`AfterToolCallResult`。
- `packages/agent/README.md` 的 “parallel” 说明。

**交付物**

- `execute_tool_calls_parallel`。
- `BeforeToolCall` / `AfterToolCall` 协议。
- 每个工具的 `execution_mode` 覆盖。
- `terminate` 语义。

**契约**

- 预检阶段串行：发 `tool_execution_start`、校验参数、跑 `before_tool_call`。
- 执行阶段并发：用 `asyncio.gather` 或 `TaskGroup`；每个任务完成时发 `tool_execution_end`。
- 结果消息按助手源顺序发；`turn_end.tool_results` 也按源顺序。
- 任何一个工具声明 `execution_mode="sequential"`，整批退化为串行。
- `before_tool_call` 返回 `block=True`：不执行，生成错误结果；`reason` 作为内容。
- `after_tool_call` 可覆盖 `content`、`details`、`is_error`、`usage`、`terminate`；未提供的字段保留原值。
- `after_tool_call` 覆盖 `content` 但未提供 `structured_content` 时，丢弃 `structured_content`（避免不一致）。
- `terminate=True` 只在整批所有最终结果都为 true 时阻止下一回合。
- 取消：已开始的任务收到取消；未开始的任务生成 “Operation aborted” 错误结果。
- 默认执行模式与上游对齐为 `"parallel"`；工具可用 `execution_mode="sequential"` 覆盖，任一覆盖则整批串行。
  同步删除 `PARITY.md` 里 S06 阶段那条“默认串行”的临时差异。

**测试**

- 两个工具用 `asyncio.Event` 控制：A 先开始但后完成；断言 `tool_execution_end` 顺序是 B、A，结果消息顺序是 A、B。
- 一个工具 `execution_mode="sequential"`：断言没有并发（用计数器/事件）。
- before 阻断：执行函数未被调用。
- after 覆盖：内容/错误标记/terminate 生效。
- 混合 terminate：一个 true 一个 false → 继续下一回合。
- 全部 terminate：不发起下一回合。
- 取消：第二个工具未开始，得到 aborted 结果。

**验证命令**

```bash
uv run pytest packages/braid-agent/tests/test_agent_loop_parallel.py -q
```

**非目标**

- 不做子 Agent。
- 不做工具级速率限制。

**坑**

- 用 `asyncio.gather(return_exceptions=True)` 会把取消也吞掉；要显式区分 `CancelledError`。
- 不要在并发任务里直接 `emit` 结果消息；先收集 outcome，再按源顺序发，否则顺序会乱。
- `after_tool_call` 抛异常：整条结果变成错误，不要保留半覆盖的字段。
- 事件 sink 是 `async` 的；并发任务里 `await emit` 可能交错，必要时加一个发送锁。

---

### S08 — 有状态 Agent 与消息队列

**目标**：把低层循环包装成可复用的 `Agent`：维护状态、订阅事件、支持 steering、follow-up、abort、等待空闲和重置。

**学到什么**

- steering 与 follow-up 的时机差异：前者在“当前助手回合和工具执行完之后、下一次请求之前”；后者在“Agent 本来要停止时”。
- 为什么 `agent_end` 不等于空闲：还要等 `agent_end` 的异步订阅者完成。
- 队列模式 `all` 与 `one-at-a-time` 的行为差异。
- 为什么 `prompt` 在运行中要拒绝，而 `steer`/`follow_up` 可以排队。

**上游源码**

- `packages/agent/src/agent.ts`（全文）。
- `packages/agent/src/types.ts` 的 `AgentState`、`AgentEvent`、`QueueMode`。
- `packages/agent/README.md` 的 “Steering and Follow-up”。

**交付物**

`braid_agent/agent.py`：

```python
class Agent:
    def __init__(self, options: AgentOptions) -> None: ...
    @property
    def state(self) -> AgentState: ...
    def subscribe(self, listener: Listener) -> Callable[[], None]: ...
    async def prompt(self, message: str | AgentMessage | list[AgentMessage]) -> None: ...
    async def continue_(self) -> None: ...
    def steer(self, message: AgentMessage) -> None: ...
    def follow_up(self, message: AgentMessage) -> None: ...
    def abort(self) -> None: ...
    async def wait_for_idle(self) -> None: ...
    def reset(self) -> None: ...
```

`braid_agent/queues.py`：`PendingMessageQueue`。

**契约**

- `state.messages` 是转录；赋值时复制顶层列表，避免外部持有引用。
- `state.is_streaming` 在 run 开始到 `agent_end` 订阅者全部完成之间为 true。
- `subscribe` 的监听器按注册顺序 `await`；监听器抛异常会终止当前 run 并进入失败处理（与 TS 一致）。扩展事件的错误隔离在 S18 单独实现。
- `prompt` 在已有 run 时抛错；`steer`/`follow_up` 只入队。
- steering 在每次工具批次结束后、下一回合开始前被 drain。
- follow-up 只在没有工具调用、没有 steering 时被 drain。
- `one-at-a-time` 每次只取最旧一条；`all` 取全部。
- `abort` 取消当前 run；已排队的消息按模式保留/清空（与 TS 行为对齐，写测试固定）。
- `wait_for_idle` 在当前 run 和 `agent_end` 监听器完成后 resolve。
- `reset` 清空消息（保留系统消息基线）、队列和运行时状态；运行中调用抛错。

**测试**

- 事件序列 + 订阅者 barrier：`agent_end` 监听器 `await sleep(0.01)`，断言 `wait_for_idle` 在其后完成。
- steer during tools：工具执行中 `steer`，断言下一次请求的上下文包含该消息。
- follow-up：第一次响应无工具，`follow_up` 后产生第二次请求。
- `one-at-a-time`：排两条 steer，第一次只注入一条。
- `continue_` 在 assistant 尾部：使用队列中的 steer 作为回退。
- 并发 `prompt`：第二次抛错。
- abort：得到 aborted 消息；`is_streaming` 最终为 false。
- reset：系统消息保留，其余清空。

**验证命令**

```bash
uv run pytest packages/braid-agent/tests/test_agent_state.py -q
uv run python examples/s08_steering.py
```

**非目标**

- 不做持久化。
- 不做重试/压缩。

**坑**

- 不要在 `abort()` 里直接 `task.cancel()` 而不发 aborted 消息；UI 会看不到终止原因。
- `is_streaming` 的复位要在 `finally` 里；异常路径很容易漏。
- 订阅者异常如果直接抛出，会中断事件分发；要隔离并记录。
- `asyncio.Queue` 的 `get()` 在取消时可能留下未消费项；队列 drain 要原子。

---

### S09 — 会话树与持久化

**目标**：把对话写成追加式 JSONL 树；能从任意叶子恢复上下文；支持分支、fork、clone 和 v1→v3 迁移。

**学到什么**

- 为什么用“树 + 当前叶子”而不是“线性消息列表”：分支不需要复制整个会话。
- 上下文是投影出来的，不是存出来的；压缩条目如何替换旧区间。
- 崩溃安全：追加写、坏尾行容忍、fsync 时机。
- 会话 entry 的时间戳是 ISO 字符串，消息内时间戳是毫秒整数。

**上游源码**

- `packages/coding-agent/src/core/session-manager.ts`（重点：entry 类型、`append*`、`buildContextEntries`、`buildSessionContext`、`fork`/`clone`、迁移）。
- `packages/coding-agent/docs/session-format.md`（全文）。
- `packages/coding-agent/docs/sessions.md`。

**交付物**

`braid_coding_agent/session/entries.py`：所有 entry dataclass + wire 映射。

`braid_coding_agent/session/manager.py`：

```python
class SessionManager:
    @classmethod
    def create(cls, cwd: str, session_dir: str | None = None) -> "SessionManager": ...
    @classmethod
    def open(cls, path: str) -> "SessionManager": ...
    @classmethod
    def in_memory(cls) -> "SessionManager": ...

    def append_message(self, message: AgentMessage) -> str: ...
    def append_model_change(self, provider: str, model_id: str) -> str: ...
    def append_thinking_level_change(self, level: str) -> str: ...
    def append_compaction(
        self,
        *,
        summary: str,
        first_kept_entry_id: str,
        tokens_before: int,
        system_message: SystemMessage | None = None,
        usage: Usage | None = None,
        details: JsonValue | None = None,
    ) -> str: ...
    def append_custom(self, custom_type: str, data: JsonValue) -> str: ...
    def append_label(self, target_id: str, label: str | None) -> str: ...

    @property
    def leaf_id(self) -> str | None: ...
    def move_to(self, entry_id: str | None) -> None: ...
    def build_context(self, leaf_id: str | None = None) -> SessionContext: ...
    def fork(self, entry_id: str) -> "SessionManager": ...
    def clone(self) -> "SessionManager": ...
```

**契约**

- 文件第一行是 `{"type":"session","version":3,...}`。
- 每个 entry 有 `id`、`parentId`、`timestamp`（ISO 8601，UTC，毫秒）。
- 追加只写一行，写完 flush + fsync（可配置）。
- 坏尾行：加载时忽略最后一行不完整 JSON；中间坏行报错。
- `build_context`：从叶子回溯到根；遇到最新 compaction，使用该 entry 的 checkpoint system message + summary，加上 `firstKeptEntryId` 到 compaction 之间的非系统条目，以及 compaction 之后的条目；更早的系统消息不再重放。
- `context_edit`：对目标 entry 做替换/省略，只影响模型上下文，不改原始 entry。
- `fork`：从指定 entry 创建新文件，复制其祖先链；`clone`：复制当前 active branch。
- v1 线性文件加载时自动升级为 v2/v3 结构（内存中），写回时用 v3。

**测试**

- 追加 5 条消息，reload，`build_context` 消息数/顺序一致。
- 从第 2 条分支，写入新消息；旧分支仍在文件中；新叶子上下文正确。
- 合成一个 compaction entry：断言旧消息不再出现，summary 和保留区间正确。
- `context_edit` 省略目标：模型上下文少一条，原始 entry 仍在。
- 坏尾行：截断最后一行，加载成功且丢失该条。
- `fork`/`clone`：新文件头 `parentSession` 正确，entry 链正确。
- 时间戳格式：ISO 8601 且带毫秒；消息内时间戳是 int。

**验证命令**

```bash
uv run pytest packages/braid-coding-agent/tests/session/test_manager.py -q
uv run python examples/s09_session.py --replay fixtures/sessions/basic.jsonl
```

**非目标**

- 不生成压缩摘要（S15）。
- 不做 UI 树选择器。
- 不做跨项目会话搜索。

**坑**

- JSONL 追加不要用文本模式 + 自动换行转换；用 `encoding="utf-8"`、`newline="\n"`。
- `parentId` 为 `null` 是合法根；不要用空字符串代替。
- 并发追加需要单写者；如果多进程，必须加文件锁或改为单进程服务。
- `build_context` 不要把非消息 entry（label、custom）当成消息；它们只用于 UI/状态。

---

### S10 — 编码工具集

**目标**：实现 `read`、`write`、`edit`、`bash`、`grep`、`find`、`ls`，输出可被模型行动化使用，行为可离线验证。

**学到什么**

- 工具输出是“模型界面”，不是日志：截断要可继续、错误要可行动、路径要明确。
- 为什么工具依赖 `Operations` 协议，而不是直接 `open()`；这让 SSH/容器/内存 FS 成为可能。
- 文件修改的并发控制：同一路径的 write/edit 必须串行。
- 子进程的取消、超时、进程组清理。

**上游源码**

- `packages/coding-agent/src/core/tools/read.ts`、`write.ts`、`edit.ts`、`edit-diff.ts`、`bash.ts`、`grep.ts`、`find.ts`、`ls.ts`。
- `packages/coding-agent/src/core/tools/truncate.ts`（全文；默认 2000 行 / 50KB）。
- `packages/coding-agent/src/core/tools/file-mutation-queue.ts`。
- `packages/coding-agent/src/core/tools/path-utils.ts`。

**交付物**

- `truncate.py`：`truncate_head`、`truncate_tail`、`truncate_line`、`format_size`。
- `read.py`：文本文件、offset/limit、截断提示；图片先返回占位文本（图片输入留到可选轨道）。
- `write.py`：创建/覆盖，父目录不存在时的行为与 TS 对齐。
- `edit.py`：多段精确替换，基于原始文件匹配，保留行尾/BOM，返回 diff/patch。
- `bash.py`：合并 stdout/stderr、流式 update、超时、进程组 kill、截断 + 完整输出文件。
- `grep.py` / `find.py` / `ls.py`：输出上限、忽略规则、路径格式。
- `mutation_queue.py`：按绝对路径的异步锁。

**契约**

- `read`：默认最多 2000 行或 50KB，先到先得；不返回半行；截断时给出 `offset=<next>` 的继续提示；首行超限时给 bash 回退命令。
- `write`：写入前自动创建父目录（与 TS 一致）；覆盖已有文件；成功后返回 `Successfully wrote to <path>`。
- `edit`：`oldText` 必须在原文件中唯一；多段编辑不能重叠；无匹配/多匹配都报错；保留 CRLF/LF 和 BOM。
- `bash`：默认无超时；超时单位秒；超时/取消时杀掉整个进程组，并把已有输出附在错误里；非 0 退出码是错误结果（`is_error=True`，内容附 `Command exited with code N`），但仍保留完整输出与结构化字段。
- `bash` 的输出截断保留尾部（最近 N 行/字节），因为命令输出通常“结尾最重要”；截断时给完整输出文件路径。
- 所有工具：取消时抛取消错误（由 Agent 转成错误结果）；不要吞掉取消。
- 所有路径：相对路径基于 `cwd`；输出中的路径统一用 `/`。
- 所有工具：`details` 放结构化信息（截断、diff、退出码），模型可见内容只放必要文本。

**测试**

- `read`：小文件、offset/limit、超 2000 行、超 50KB、首行超限、图片占位、二进制文件。
- `write`：新文件、覆盖、父目录自动创建、只读文件。
- `edit`：单段、多段、无匹配、多匹配、重叠、CRLF、BOM、diff/patch 快照。
- `bash`：stdout/stderr 合并、非 0 退出（错误结果）、超时、取消、尾部截断、完整输出文件路径。
- `grep`/`find`/`ls`：空目录、隐藏文件、忽略 `node_modules`/`.git`、结果上限、路径格式。
- 并发：两个 `write` 同一路径，断言串行且最终内容一致。

**验证命令**

```bash
uv run pytest packages/braid-coding-agent/tests/tools -q
uv run python examples/s10_tools.py --workspace /tmp/braid-demo
```

**非目标**

- 不做 PowerShell。
- 不做远程 Operations（接口留好）。
- 不做图片缩放（先返回占位文本）。

**坑**

- `read` 的字节限制按 UTF-8 字节算，不是字符数；中文/emoji 会差很多。
- `edit` 必须在原始内容上匹配所有段，不能边改边匹配；否则重叠编辑会错位。
- 子进程取消只 `kill(pid)` 不够；要杀进程组，否则 `bash -c 'sleep 100 &'` 会残留。
- `bash` 输出截断时，完整输出要写到临时文件并在结果里给路径；否则模型无法继续。
- 文件锁的 key 要用 `resolve()` 后的绝对路径；`a/../b` 和 `b` 必须命中同一把锁。

---

### S11 — 系统提示词与工具装载

**目标**：把系统提示词拆成可替换的 sections，注入项目上下文文件，并在工具集变化时用系统消息向模型声明差异。

**学到什么**

- 提示词是结构化状态，不是一大段字符串；分节让增量更新成为可能。
- 工具声明的“可执行集合”和“转录中已声明集合”是两件事；差异要显式告知模型。
- 上下文文件（AGENTS.md/CLAUDE.md）的发现顺序、去重、路径格式。
- 为什么系统消息可以出现在对话中间：它是对提示词的补丁，不是新一轮对话。

**上游源码**

- `packages/coding-agent/src/core/system-prompt.ts`（全文）。
- `packages/coding-agent/src/core/resource-loader.ts` 的 context files 部分。
- `packages/ai/src/types.ts` 的 `SystemMessage`（sections/toolsAdded/toolsRemoved）。
- `packages/agent/src/agent-loop.ts` 的 `declareToolChanges`。
- `packages/coding-agent/docs/configuration.md` 的 `AGENTS.md` 说明。

**交付物**

`braid_coding_agent/prompt/system_prompt.py`：

```python
def build_system_prompt_sections(
    *,
    cwd: str,
    selected_tools: list[str],
    tool_snippets: dict[str, str],
    tool_guidelines: dict[str, list[str]],
    context_files: list[ContextFile],
    custom_prompt: str | None = None,
    append_system_prompt: str = "",
    skills: list[Skill] | None = None,
) -> dict[str, str]: ...

def diff_system_prompt_sections(previous: dict[str, str | None], current: dict[str, str]) -> dict[str, str | None] | None: ...
```

`context_files.py`：从 `cwd` 向上查找 `AGENTS.md`、`CLAUDE.md`，去重，限制总大小。

**契约**

- 默认 sections 顺序：`preamble`、`tools`、`rules`、`docs`、`addendum`、`project_context`、`skills`、`cwd`。
- 除 `preamble` 外，每个 section 渲染为 `<name>\n...\n</name>`。
- `custom_prompt` 替换 `preamble`，但仍保留工具/规则等 section。
- 工具声明差异：比较“转录中当前工具”与“可执行工具”；新增/移除分别写入 `toolsAdded`/`toolsRemoved` 的系统消息。
- 如果已有待发送的系统消息，差异合并进该消息，而不是再插一条。
- 上下文文件按“离 cwd 越近越优先”排序；同一路径只出现一次；内容用 `<project_instructions path="...">` 包裹。
- 路径统一 `/`；Windows 盘符保留。

**测试**

- 默认提示词快照（固定工具集、固定 cwd）。
- 自定义 prompt + append：preamble/addendum 正确。
- 工具集变化：从 `[read, bash]` 到 `[read, edit]`，断言系统消息包含 `toolsAdded=[edit]`、`toolsRemoved=[bash]`。
- 重放：把系统消息序列重放，得到当前工具集。
- 上下文文件：嵌套目录、重复文件名、空文件、超大文件截断。
- cwd 含空格/反斜杠：输出格式稳定。

**验证命令**

```bash
uv run pytest packages/braid-coding-agent/tests/prompt -q
uv run python examples/s11_prompt.py --cwd /tmp/braid-demo
```

**非目标**

- 不做 skills 的按需加载（只留 section 占位）。
- 不做项目信任（trust）流程。
- 不做提示词模板展开。

**坑**

- section 名不能是 `preamble` 或非法标识符；TS 侧有正则校验，Python 也要。
- 工具差异消息的 `content` 可以是空字符串；不要因为空内容就省略整条消息。
- 上下文文件不要递归扫描整个仓库；只沿父目录链找固定文件名。
- 系统消息的 `timestamp` 是毫秒整数，不是 ISO。

---

### S12 — AgentSession 编排

**目标**：把 Agent、SessionManager、工具、提示词、模型选择组装成一个可持久化、可恢复、可切换模型的会话对象。

**学到什么**

- 组合根（composition root）应该薄；策略（重试、压缩、持久化）拆成独立对象。
- 持久化挂在哪个事件上：`message_end` 是权威消息，适合落盘。
- 模型/思考级别切换要写成 session entry，恢复时才能重放。
- 会话级事件（`agent_settled`、`queue_update`、`model_changed`）与 Agent 事件的边界。

**上游源码**

- `packages/coding-agent/src/core/agent-session.ts`（不要通读 4458 行；按方法地图读：构造、`prompt`、`subscribe`、`persist`、`setModel`、`compact`、`dispose`）。
- `packages/coding-agent/src/core/agent-session-services.ts`。
- `packages/coding-agent/docs/sdk.md` 的 “Session lifecycle”。

**交付物**

`braid_coding_agent/session/agent_session.py`：

```python
class AgentSession:
    def __init__(self, *, agent: Agent, session: SessionManager, settings: Settings, tools: ToolRegistry, prompt_builder: PromptBuilder) -> None: ...
    async def prompt(self, text: str, images: list[ImageContent] | None = None) -> None: ...
    async def steer(self, text: str) -> str: ...
    async def follow_up(self, text: str) -> str: ...
    async def abort(self) -> None: ...
    async def wait_for_idle(self) -> None: ...
    def subscribe(self, listener: SessionListener) -> Callable[[], None]: ...
    async def set_model(self, provider: str, model_id: str) -> None: ...
    async def set_thinking_level(self, level: str) -> None: ...
    async def dispose(self) -> None: ...
```

建议拆出的策略对象：

- `SessionRecorder`：监听 `message_end`，写 session；维护 usage 总计。
- `ToolLoadout`：当前可执行工具、声明给模型的工具、差异计算。
- `PromptBuilder`：在 `before_agent_start`/`prepare_request` 时重建 sections。
- `ModelSwitcher`：写 `model_change`/`thinking_level_change` entry。

**契约**

- 构造后，session 中已有系统消息基线；首次 prompt 前不重复写。
- 用户消息在进入 Agent 前写入 session；助手消息和工具结果在 `message_end` 写入；以此为准写测试。
- 恢复：从 session 的 active branch 重建 `Agent.state.messages`；不要重新跑一遍工具。
- 模型切换：写 entry；下一次请求使用新模型；历史助手消息保留原模型名。
- 思考级别切换：写 entry；下一次请求生效；不支持时钳制。
- `agent_end` 之后仍可能有重试/压缩/队列工作；`agent_settled` 才是会话级结束。
- `dispose` 取消运行、取消订阅、关闭资源；可重复调用。

**测试**

- prompt → JSONL 包含 system/user/assistant；reload 后 `build_context` 一致。
- 工具调用 → JSONL 包含 toolResult；reload 后消息序列一致。
- 切换模型 → entry 存在；下一次请求的 model 正确。
- 切换 thinking → entry 存在；请求参数正确。
- `agent_settled` 在 `agent_end` 之后发出。
- `dispose` 后 `prompt` 抛错；重复 dispose 不崩。
- 订阅者异常：监听器抛错会让当前 run 进入失败处理；断言其他监听器不再收到该事件，且 `is_streaming` 复位。

**验证命令**

```bash
uv run pytest packages/braid-coding-agent/tests/session/test_agent_session.py -q
uv run python examples/s12_session.py --script fixtures/traces/s12_session/input.json
```

**非目标**

- 不做重试、压缩、扩展、RPC。
- 不做多会话运行时（`newSession`/`switchSession`）。

**坑**

- 不要在 `AgentSession` 里再实现一遍循环；它只做编排。
- 持久化失败要能让上层感知（抛出或发事件），不要静默吞掉。
- `message_end` 可能对同一条消息触发多次（重试/恢复）；用消息 ID 去重。
- 模型切换后，旧模型的 `api`/`provider` 仍要保留在历史消息里，否则导出/恢复会错。

---

### S13 — CLI：print 与 JSON 模式

**目标**：提供 `braid -p "..."` 和 `braid --mode json "..."`，行为与 Pi 的核心进程契约一致。

**学到什么**

- stdout 是协议通道，日志必须走 stderr。
- JSON 模式是 delta-only：不发送累计 partial，减少体积；消费方用 `text_end`/`message_end` 校正。
- `agent_end` 与 `agent_settled` 的区别。
- 退出码、SIGINT、管道输入的语义。

**上游源码**

- `packages/coding-agent/src/cli/args.ts`（核心 flag）。
- `packages/coding-agent/src/modes/print-mode.ts`。
- `packages/coding-agent/src/modes/json-event.ts`。
- `packages/coding-agent/docs/cli.md`、`docs/json.md`。

**交付物**

`braid_coding_agent/cli.py`：

```text
braid [options] [--] [@files...] [message...]
  -p, --print
  --mode text|json
  --model provider/model
  --provider NAME
  --thinking LEVEL
  --session PATH
  --no-session
  --tools LIST
  --cwd PATH
  --script PATH                    # testing-only：从 JSON 读取 faux 响应脚本
```

`modes/json_mode.py`：事件序列化 + `message_update` 裁剪。

**契约**

- `-p`：只把最终助手文本写到 stdout；其他信息走 stderr；退出码 0/1。
- `--mode json`：第一行是 session header；之后每条事件一行；`message_update` 只含 `usage` + `assistantMessageEvent`（去掉 `partial`；`toolcall_start` 补 `id`/`toolName`）。
- 管道 stdin：内容前置到第一个 prompt；`@file` 读取文件（文本/图片）。
- JSON 模式 stdout 不允许多余输出；调试日志必须 stderr。
- SIGINT：取消当前 run，输出已产生的事件，退出码 130。
- 无 session 模式：不写文件；`--session` 恢复指定文件。
- `--script PATH`：从一个 JSON 文件读出 faux 响应序列并灌给 faux provider，供离线演示与端到端测试使用。
  只对 `faux/*` 模型有效（其他模型传该参数直接报错）。这是**测试专用入口，不属于与上游对齐的稳定面**，
  逻辑放在 `cli.py`，不要渗进 Provider 或 Agent。

**测试**

- subprocess 跑 faux 脚本：`-p` 输出等于最终文本；退出码 0。
- `--mode json`：逐行解析；第一行 header；事件类型序列与 golden 一致；没有 `partial` 字段。
- 管道 stdin：输出包含输入内容对应的响应。
- SIGINT：启动一个慢 faux 流，发送 SIGINT，退出码 130。
- stdout/stderr 分离：stderr 有日志时，stdout 仍是纯 JSONL。

**验证命令**

```bash
uv run pytest tests/cli -q
uv run python -m braid_coding_agent.cli -p "hello" --model faux/faux-1 --script fixtures/scripts/hello.json
uv run python -m braid_coding_agent.cli --mode json "hello" --model faux/faux-1 --script fixtures/scripts/hello.json | head
```

**非目标**

- 不做 RPC。
- 不做交互式。
- 不做全部 flag。

**坑**

- `print()` 默认带换行和缓冲；JSON 模式要 `flush=True`，并避免其他库往 stdout 写。
- Windows 换行：JSONL 用 `\n`，不要 `os.linesep`。
- SIGINT 处理要幂等；第二次 Ctrl+C 强制退出。
- `@file` 路径相对 `cwd`，不是相对进程启动目录（如果 `--cwd` 不同）。

---

### S14 — 重试与溢出恢复

**目标**：对可重试错误做有界退避；对上下文溢出做一次压缩后重试；对不可重试错误快速失败。

**学到什么**

- 错误分类：瞬时网络/5xx/429 vs 配额/账单 vs 认证 vs 溢出 vs 取消。
- 为什么重试在会话层而不是 Provider 层：需要可见的 retry 事件、可取消的退避、与压缩恢复协同。
- 溢出检测不能只看 HTTP 状态：有些 Provider 静默接受超长输入，有些用 `length` + 0 输出。
- 退避期间取消要归一化成 `aborted` 消息。

**上游源码**

- `packages/ai/src/utils/retry.ts`（全文）。
- `packages/ai/src/utils/overflow.ts`（全文）。
- `packages/coding-agent/src/core/agent-session.ts` 的 retry/overflow 段落（按关键字定位）。
- `packages/coding-agent/docs/json.md` 的 retry 事件。

**交付物**

- `braid_ai/retry.py`：`RetryPolicy`、`retry_assistant_call`、`is_retryable_assistant_error`。
- `braid_ai/overflow.py`：`is_context_overflow`、`is_recoverable_length`。
- `AgentSession` 接入：retry 事件、`_failed_response`、恢复钩子。

**契约**

- 延迟公式：`base_delay_ms * 2^(attempt-1)`，上限 `max_agent_delay_ms`（默认 60s）。
- 初始调用不算重试；`max_retries=0` 表示不重试。
- `aborted` 永不重试；退避中取消返回 aborted 消息。
- 配额/账单/认证错误快速失败，不重试。
- 溢出：优先压缩并重试一次；压缩失败则不重试，保留原始错误。
- `length` 且输出远小于期望：可尝试一次压缩恢复；有工具调用时按 S06 的“全部失败”处理。
- 重试事件：`auto_retry_start`、`auto_retry_end`；压缩重试事件按 JSON 文档。

**测试**

- 可重试错误两次后成功：断言调用次数、延迟序列（注入 fake sleep）。
- 配额错误：只调用一次。
- 取消退避：返回 aborted，`auto_retry_end(success=false)`。
- 达到最大次数：返回最后一次错误。
- 溢出：错误消息匹配 → 触发一次压缩钩子 → 重试成功。
- 静默溢出：`usage.input + cache_read > context_window`。
- `length` + 0 输出：识别为溢出。
- 压缩失败：不重试，保留错误。

**验证命令**

```bash
uv run pytest packages/braid-ai/tests/test_retry.py packages/braid-ai/tests/test_overflow.py -q
uv run python examples/s14_retry.py
```

**非目标**

- 不做压缩实现（S15）。
- 不做 Provider 级 SDK 重试。

**坑**

- 不要用 `asyncio.sleep` 真实等待测试；注入 `sleep_fn`。
- 错误分类用正则时要防止 “too many tokens” 把限流误判成溢出（TS 有排除列表）。
- 重试时不要把失败的消息留在转录里；它应该被替换/省略。
- 退避上限要防止整数溢出；Python 的 int 不会溢出，但 `2**10000` 会卡死，先钳制指数。

---

### S15 — 压缩

**目标**：当上下文接近窗口上限时，把旧消息摘要成一条 `CompactionEntry`，保留最近消息，并从压缩后的投影重建上下文。

**学到什么**

- 预算：`context_window - reserve_tokens` 触发；`keep_recent_tokens` 决定保留多少。
- 切点：只能在 user/assistant/custom 消息处切，不能在 toolResult 处切。
- 摘要格式：Goal / Constraints / Progress / Decisions / Next Steps / Critical Context + 文件列表。
- 重复压缩：从上次保留边界开始，而不是从压缩条目开始。
- 压缩是“替换模型上下文”，不是删除历史；原始 entry 仍在文件中。

**上游源码**

- `packages/coding-agent/src/core/compaction/compaction.ts`（全文）。
- `packages/coding-agent/src/core/compaction/utils.ts`（序列化、文件跟踪）。
- `packages/coding-agent/docs/compaction.md`（全文）。

**交付物**

- `compaction/tokens.py`：`estimate_tokens`（chars/4）、`estimate_context_tokens`。
- `compaction/prepare.py`：找切点、构造 `CompactionPreparation`。
- `compaction/summarize.py`：摘要 prompt、`generate_summary`、`compact`。
- `SessionManager.append_compaction` 接入。
- `AgentSession` 的 threshold 检查与手动 `/compact`。

**契约**

- 触发：`estimated_tokens > context_window - reserve_tokens`。
- 保留：从尾部向前累计到 `keep_recent_tokens`；切点不能是 toolResult。
- 如果一个 user span 超过保留预算，允许在 assistant 处切，并生成“前缀摘要 + 历史摘要”两段合并。
- `CompactionEntry`：`summary`、`first_kept_entry_id`、`tokens_before`、可选 `usage`/`details`。
- 重建：summary 消息 + `first_kept_entry_id` 起的消息 + compaction 之后的条目。
- 重复压缩：摘要范围从上次的 `first_kept_entry_id` 开始。
- 摘要请求禁用 prompt cache 写入（一次性请求）。
- 压缩失败/取消：不写 entry，会话不变。

**测试**

- 构造 20 条消息，阈值调低：断言切点、保留条数、summary 内容请求。
- 切点落在 toolResult：自动前移到 assistant。
- 重复压缩：第二次的摘要输入包含第一次保留的消息。
- 压缩后 `build_context`：旧消息消失，summary 在首位，保留消息顺序不变。
- 手动压缩：自定义 instructions 进入摘要 prompt。
- 取消：无 entry 写入。
- token 估算：中英文混合、空消息、图片占位。

**验证命令**

```bash
uv run pytest packages/braid-coding-agent/tests/compaction -q
uv run python examples/s15_compaction.py --script fixtures/traces/s15_compaction/input.json
```

**非目标**

- 不做分支摘要（可作为 S15b）。
- 不做 per-model 覆盖。
- 不做扩展自定义压缩（S18）。

**坑**

- 摘要请求本身也消耗上下文；输入要截断工具结果（TS 截到 2000 字符）。
- 不要把 thinking 块放进摘要输入；会放大请求且通常不可重放。
- `first_kept_entry_id` 必须真实存在；压缩后分支切换可能找不到，要回退到 compaction 之后的第一条。
- 压缩后系统消息要折叠成一个完整 checkpoint，不能把旧系统消息再重放一遍。

---

### S16 — 交互式 REPL

**目标**：提供可用的终端交互：输入、流式输出、工具进度、slash 命令、Ctrl+C 取消。

**学到什么**

- 把 I/O 与会话解耦：REPL 只订阅事件、渲染、转发输入。
- 流式渲染的刷新策略：增量文本、工具状态行、避免闪烁。
- Ctrl+C 的两级语义：运行中取消，空闲时退出。
- slash 命令是会话操作，不是模型消息。

**上游源码**

- `packages/coding-agent/src/modes/interactive/interactive-mode.ts`（只读结构，不逐行移植）。
- `packages/tui/src/components/editor.ts`、`markdown.ts`、`loader.ts`（组件思路）。
- `packages/coding-agent/docs/slash-commands.md`。

**交付物**

- `modes/repl.py`：`prompt_toolkit` 会话、历史、补全。
- `render/stream.py`：文本增量、thinking 折叠、工具调用状态。
- `cli.py` 增加 `--repl`（S13 的非目标，本切片补上）。
- 命令：`/help`、`/model`、`/compact`、`/resume`、`/clear`、`/quit`。

**契约**

- 运行中 Ctrl+C：取消当前 run，不退出；空闲时 Ctrl+C：退出。
- 工具执行时显示名称和状态；完成后折叠为一行摘要。
- 流式文本按 delta 追加；`message_end` 用权威消息校正。
- slash 命令不进入模型上下文（除非命令本身产生消息）。
- 退出时 `dispose`，确保 session 落盘。

**测试**

- 命令解析单元测试（参数、别名、错误）。
- 渲染快照：固定宽度 80，输入一段文本 + 工具调用，断言输出行（去掉 ANSI 颜色）。
- Ctrl+C 状态机：用 fake key 事件测试。
- 手工验收清单：真实终端跑一次，检查滚动、换行、中文宽字符。

**验证命令**

```bash
uv run pytest packages/braid-coding-agent/tests/repl -q
uv run python -m braid_coding_agent.cli --repl --model faux/faux-1 --script fixtures/scripts/repl.json
```

**非目标**

- 不做全屏 TUI。
- 不做主题、图片、鼠标。
- 不做会话选择器 UI。

**坑**

- `prompt_toolkit` 与 `asyncio` 的事件循环要统一；不要在两个线程里各跑一个 loop。
- 输出流和输入框共享终端；渲染时要处理光标位置，否则输入会被覆盖。
- 中文/emoji 宽度用 `wcwidth`，不要用 `len()`。
- 取消后要清空 loading 状态；否则界面会一直转圈。

---

### S17 — RPC 模式

**目标**：通过 stdin/stdout 的 JSONL 协议控制会话，支持 prompt、steer、abort、状态查询、压缩、分支。

**学到什么**

- 长生命周期协议：命令/响应/事件三类记录，`id` 关联。
- 为什么 RPC 不发送 session header（会话是长期的）。
- backpressure：stdout 消费慢时不能阻塞事件循环。
- 错误码与错误响应。

**上游源码**

- `packages/coding-agent/src/modes/rpc/rpc-mode.ts`。
- `packages/coding-agent/src/modes/rpc/rpc-types.ts`（命令/响应形状）。
- `packages/coding-agent/docs/rpc.md`、`docs/rpc-commands.md`。

**交付物**

`modes/rpc.py`：

```python
class RpcServer:
    async def run(self, stdin: AsyncIterator[bytes], stdout: Callable[[dict], Awaitable[None]]) -> None: ...
    async def handle(self, command: dict) -> dict: ...
```

命令子集（先 10 个）：

- `prompt`、`steer`、`follow_up`、`abort`
- `get_state`、`get_messages`
- `set_model`、`set_thinking_level`
- `compact`、`new_session`

**契约**

- 每条记录一行 JSON，LF 结尾；stdout 只写协议记录。
- 命令可带 `id`；响应原样带回；普通事件不带命令 `id`，仅 `bash_execution_update` 等特定事件带可选 `id`（按 TS 协议）。
- 未知命令：`success: false` + 错误码，不崩溃。
- 并发命令：按到达顺序处理；长命令不阻塞事件发送。
- `abort` 后仍要发送终止事件和响应。
- 关闭 stdin：优雅退出，`dispose` 会话。

**测试**

- subprocess 脚本：发送 `get_state` → 断言响应；`prompt` → 断言事件序列；`abort` → 断言终止。
- 未知命令：错误响应。
- 多行/大消息：JSON 转义正确。
- stdout 背压：慢消费者不丢事件（用管道缓冲测试）。
- 关闭 stdin：退出码 0。

**验证命令**

```bash
uv run pytest tests/cli/test_rpc_mode.py -q
uv run pytest packages/braid-coding-agent/tests/modes/test_rpc.py -q
printf '%s\n' '{"id":"1","type":"get_state"}' \
  | uv run python -m braid_coding_agent.cli --mode rpc --model faux/faux-1 \
      --script fixtures/scripts/hello.json --no-session
```

> 落地时的两处修正（S17）：进程级用例文件名为 `test_rpc_mode.py`（避免与包内
> `test_rpc.py` 的模块名冲突）；离线演示必须带 `--script` 与 `--no-session`——
> S13 的约定是"faux 模型不给脚本就报错"，而原命令缺这两个参数。

**非目标**

- 不做扩展 UI 子协议。
- 不做远程 HTTP/WebSocket 传输。

**坑**

- 不要用 `input()` 读 RPC；会阻塞事件循环。用 `asyncio.to_thread(sys.stdin.readline)` 或 `loop.connect_read_pipe`。
- 事件和响应可能交错；写入要加锁，保证一行完整。
- 异常要转成错误响应，不要把 traceback 写到 stdout。

---

### S18 — 扩展机制

**目标**：提供稳定的 Hook 和注册点，让扩展能加工具、改提示词、拦截工具调用、定制压缩，而内核不需要知道扩展的存在。

**学到什么**

- 扩展点设计：事件（观察）vs 钩子（可改写）vs 注册（增加能力）。
- 失败隔离：扩展抛异常不能杀死主循环。
- 顺序与优先级：多个扩展同时改提示词/工具时，谁生效。
- 为什么不做“继承 AgentSession 覆写方法”：那会把内核和扩展耦合死。

**上游源码**

- `packages/coding-agent/src/core/extensions/types.ts`（事件/上下文类型）。
- `packages/coding-agent/src/core/extensions/runner.ts`（分发、错误隔离）。
- `packages/coding-agent/src/core/extensions/loader.ts`（加载，可简化）。
- `packages/coding-agent/docs/extensions.md`（能力清单）。

**交付物**

```python
class Extension(Protocol):
    def activate(self, api: ExtensionAPI) -> None: ...

class ExtensionAPI(Protocol):
    def register_tool(self, tool: AgentTool) -> None: ...
    def register_command(self, name: str, handler: CommandHandler) -> None: ...
    def on(self, event: str, handler: EventHandler) -> None: ...
    def add_context(self, provider: ContextProvider) -> None: ...
```

Hook 子集：

- `before_agent_start`（可改系统提示词）
- `context`（可改 AgentMessage 列表）
- `before_tool_call`（可阻断）
- `after_tool_call`（可改写结果）
- `session_before_compact`（可取消/自定义摘要）
- `agent_end` / `session_shutdown`（观察）

**契约**

- 扩展注册按加载顺序执行；同一事件多个 handler 顺序执行。
- handler 抛异常：记录 `extension_error` 事件，继续下一个。
- `before_*` 返回 `None` 表示不改；返回对象表示替换/合并。
- 扩展不能直接改 `Agent.state`；只能通过 API。
- 卸载扩展：移除其工具/命令/handler；已产生的消息保留。

**测试**

- 扩展加工具：Agent 能看到并调用。
- 扩展改提示词：下一次请求的 system message 变化。
- 扩展阻断工具：得到错误结果。
- 扩展抛异常：主流程继续，发出 `extension_error`。
- 两个扩展改同一 section：后加载者覆盖，顺序可断言。
- 卸载：工具不再可用。

**验证命令**

```bash
uv run pytest packages/braid-coding-agent/tests/extensions -q
uv run python examples/s18_extension.py
```

**非目标**

- 不做热重载。
- 不做 npm/git 包分发。
- 不做 UI 扩展。

**坑**

- 不要用猴子补丁实现扩展；加载顺序和卸载会失控。
- handler 的异步取消要传递；否则 shutdown 会挂起。
- 扩展注册的工具也要走同一套参数校验和 hook，不能绕过。
- 错误隔离不等于静默；要发事件并写日志。

---

### S19 — MCP 客户端

**目标**：连接一个 MCP Server（先 stdio），完成初始化、列出工具、调用工具，并把结果映射成模型内容。

**学到什么**

- MCP 是 JSON-RPC 2.0：请求/响应/通知、id 关联、错误对象。
- 生命周期：`initialize` → `initialized` 通知 → `tools/list` → `tools/call` → `close`。
- 能力协商：Server 声明的 tools/resources/prompts 能力。
- 内容映射：text/image/resource → 模型的 content blocks；二进制/音频降级为占位文本。
- 信任边界：MCP 工具是外部代码，描述和结果都不可全信。

**上游源码**

- `packages/mcp/src/client.ts`。
- `packages/mcp/src/protocol/jsonrpc.ts`、`types.ts`、`content.ts`。
- `packages/mcp/src/transports/stdio.ts`、`transport.ts`。
- `packages/coding-agent/docs/mcp.md`（工具暴露模式可后置）。

**交付物**

新建 `packages/braid-mcp`（独立包，不依赖 coding-agent，也不依赖 braid-agent）：

```python
class McpClient:
    async def connect(self, transport: Transport) -> None: ...
    async def list_tools(self) -> list[McpTool]: ...
    async def call_tool(self, name: str, arguments: dict) -> CallToolResult: ...
    async def close(self) -> None: ...

class StdioTransport(Transport):
    def __init__(self, command: list[str], env: dict[str, str] | None = None) -> None: ...
```

`to_llm_content(result) -> list[TextContent | ImageContent]`。

**契约**

- 请求 id 单调递增；响应必须匹配 id；未知 id 记录并丢弃。
- `initialize` 发送协议版本、客户端信息、capabilities；等待 result 后再发 `notifications/initialized`。
- `tools/list` 可能分页（`nextCursor`）；先支持单页，分页留 TODO + 测试。
- `tools/call` 的 `isError` 映射到工具结果的 `is_error`。
- 文本/图片原样透传；嵌入资源解包；音频/二进制/resource link 转占位文本。
- 进程退出/管道断开：所有待处理请求收到错误；`close` 幂等。
- 超时：可配置；超时后取消请求并返回错误。

**测试**

- 假 MCP Server（Python 脚本）：initialize、tools/list、tools/call、错误响应。
- 协议错误：未知方法、坏 JSON、id 不匹配。
- 进程崩溃：待处理请求收到错误。
- 内容映射：text、image、embedded resource、binary placeholder。
- 超时/取消：请求被清理。

**验证命令**

```bash
uv run pytest packages/braid-mcp/tests -q
uv run python examples/s19_mcp.py --server "python fixtures/mcp/fake_server.py"
```

**非目标**

- 不做 OAuth。
- 不做 Streamable HTTP（可留接口）。
- 不做 resources/prompts 的完整支持。

**坑**

- stdio 的 framing 是“一行一个 JSON”，不是 Content-Length；不要混用 LSP 的 framing。
- 子进程的 stderr 要转发到日志，否则 Server 报错时你只看到超时。
- `close` 要先关 stdin，再等进程退出，最后 kill；顺序反了会丢响应。
- MCP 工具的 schema 是原始 JSON Schema，直接交给 `jsonschema`，不要试图转成 pydantic。

---

### S20 — TUI（可选）

**目标**：理解并实现一个最小差分渲染器；或者在 Textual 上做一个等价界面。二选一，不要求逐行对齐 Pi。

**学到什么**

- 终端渲染的核心：按行 diff、ANSI 宽度、宽字符、光标定位、同步输出。
- 为什么全量重绘会闪烁；差分渲染的代价与边界。
- 布局（盒模型、裁剪、滚动）与组件生命周期。

**上游源码**

- `packages/tui/src/tui.ts`（渲染循环、diff）。
- `packages/tui/src/layout.ts`（布局、裁剪、滚动）。
- `packages/tui/src/components/editor.ts`、`markdown.ts`、`scroll-view.ts`。
- `packages/tui/README.md`。

**交付物（二选一）**

A. 最小差分渲染器：

- `renderer.py`：维护上一帧行数组，计算最小变更，输出 ANSI。
- 组件：`Text`、`Input`、`Loader`、`ScrollView`。
- 处理：宽字符、换行、裁剪、resize。

B. Textual 适配：

- 用 Textual 的 Widget/Compose 实现同等界面。
- 明确记录“这不是 Pi TUI 的架构移植”，只复用事件和会话层。

**契约**

- 帧输出是幂等的：同样状态渲染两次，第二次无输出。
- resize 后能正确重排；不丢内容。
- 宽字符/emoji 不破坏列对齐。
- 滚动不触发全量重绘。

**测试**

- 帧快照：固定 80x24，输入一组组件，断言输出行。
- 二次渲染：无 diff 时输出为空。
- resize：40x10 → 100x30，断言重排。
- 宽字符：中文/emoji 的列宽。

**验证命令**

```bash
uv run pytest packages/braid-tui/tests -q
uv run python examples/s20_tui.py
```

**非目标**

- 图片协议、鼠标、alt-screen、主题系统。
- 3D 彩蛋。

**坑**

- `len("中") == 1`，但终端占 2 列；必须用 `wcwidth`。
- ANSI 转义序列不占列宽；计算宽度前要剥离。
- 不要每帧 `print("\n".join(lines))`；要用光标定位覆盖，否则会滚动。
- Windows 终端对 ANSI 的支持要检测；可以先只支持 macOS/Linux。

---

## 6. 测试与一致性策略

### 6.1 测试金字塔

```text
                 ┌──────────────────────┐
                 │ 端到端（subprocess）  │  少量：CLI/RPC 真实进程
                 ├──────────────────────┤
                 │ 集成（AgentSession）  │  中量：faux + 临时会话
                 ├──────────────────────┤
                 │ 契约（golden/事件）   │  大量：消息/事件/会话/工具
                 ├──────────────────────┤
                 │ 单元（纯函数）        │  大量：解析、截断、diff、估算
                 └──────────────────────┘
```

原则：

- 越靠下，测试越多、越快、越确定。
- 端到端只验证“进程契约”，不重复验证业务逻辑。
- 任何 bug 修复先加一个失败测试，再修。

### 6.2 Faux Provider 设计

Faux Provider 是整个测试策略的支点。要求：

- 可脚本化：文本、thinking、工具调用、错误、取消、延迟。
- 确定性：固定 seed、固定 ID、固定时钟。
- 可观测：记录调用次数、最后一次请求的 context、usage。
- 可注入：chunk 大小、tokens/秒、是否模拟缓存。

Python 接口：

```python
@dataclass
class FauxScript:
    responses: list[FauxResponse]
    seed: int = 0
    tokens_per_second: float | None = None
```

测试用法：

```python
faux = FauxProvider(seed=1)
faux.set_responses([
    FauxResponse(tool_call=ToolCall(id="call_1", name="read", arguments={"path": "a.txt"}), stop_reason="toolUse"),
    FauxResponse(text="done", stop_reason="stop"),
])
```

### 6.3 Golden Trace 格式

目录：

```text
fixtures/traces/s06_tool_loop/
  input.json          # 模型、初始上下文、脚本
  events.jsonl        # 期望事件（已归一化）
  final.json          # 最终消息/状态
  meta.json           # 来源、日期、Pi 版本
```

**一个场景一个目录**，所有命令里的 `--script` 都指向 `<trace>/input.json`，
不存在 `fixtures/traces/s05_text.json` 这种单文件形态。
理由：归一化后的 `events.jsonl`、`final.json`、`meta.json` 必须和输入待在一起，
否则“这个 golden 是谁、什么时候录的”只能靠文件名猜。

归一化规则：

- `timestamp` → `0`
- `durationMs` → `0`
- 所有 `id` → 按出现顺序 `id_1`、`id_2`
- 临时目录 → `<tmp>`
- 绝对路径 → `<cwd>/...`
- 浮点成本 → 保留 6 位小数或直接置 0（视 fixture 目的）

比较方式：

- 事件类型序列：严格相等。
- 消息内容：解析后结构相等（忽略归一化字段）。
- 会话 entry：字段级相等。
- 文本输出：严格相等（除非标记 `text_mode: "contains"`）。

### 6.4 SSE 录制与回放

- 用 `httpx.MockTransport` 回放字节流，不启服务器。
- fixture 保存原始字节（含 `data:` 行、空行、`[DONE]`），不要先解析再保存。
- 每个 fixture 的 `meta.json` 记录：Provider、模型、录制日期、请求摘要。
- 真实网络测试单独标记 `@pytest.mark.network`，默认跳过。

### 6.5 差分测试（可选但推荐）

目的：发现“你以为对齐了，其实没有”的行为差异。

做法：

1. 在 TS 侧用 faux provider 跑一个场景，导出事件 JSONL。
2. 在 Python 侧跑同一场景，导出事件 JSONL。
3. 归一化后比较。
4. 差异分三类：可接受（记录到 PARITY.md）、待修复、测试本身错了。

不要一开始就做全量差分；先做 S05/S06/S08/S09 四个关键场景。差分测试是“校准”，不是“依赖”。

### 6.6 CI 与禁网

```yaml
# 伪代码
- uv sync --frozen
- uv run ruff check .
- uv run ruff format --check .
- uv run pyright
- uv run pytest -q -m "not network"
```

规则：

- CI 不注入任何真实 API Key。
- 网络测试只在本地手动跑。
- 依赖安装用锁文件；不允许 CI 解析最新版本。
- macOS + Linux 两个 runner；Windows 后置（路径/进程组差异大）。

### 6.7 手工验收清单

自动化测试覆盖不了体验。每个里程碑做一次：

- [ ] 真实终端里流式输出不闪烁、不断行。
- [ ] 中文/emoji 对齐。
- [ ] Ctrl+C 取消后可以继续输入。
- [ ] 工具执行时能看到状态，不是“卡住”。
- [ ] 会话恢复后，模型能接着之前的内容说。
- [ ] 压缩后，模型仍记得关键约束。
- [ ] 错误信息能指导用户下一步（缺 Key、模型不存在、网络失败）。

---

## 7. 学习法：每个切片如何真正学到东西

### 7.1 三段式

**第一段：预测（读源码前）**

合上源码，写下：

- 这个切片的事件序列（至少 8 个事件）。
- 两条失败路径的行为。
- 你认为最难的一个边界条件。

**第二段：对照（读源码时）**

- 只读本切片列出的文件，不做全局搜索。
- 每读到一处与预测不同，停下来写一句“为什么”。
- 不要抄代码；用你自己的话写伪代码。

**第三段：实现与复盘（写代码后）**

- 先让 golden 测试通过，再让失败路径通过。
- 通过后，故意删掉一个关键分支（例如 `stop_reason=length` 的处理），看哪个测试失败。这验证测试是否真的有效。
- 写学习笔记（7.2）。

**源码阅读法（针对大文件）**

- 先读 README/设计文档，形成“这个模块负责什么”的一句话。
- 读类型定义，不读实现；类型是契约，实现是细节。
- 对超过 1000 行的类，先列出方法名和调用关系，再只读 3–4 个关键方法（入口、主循环、失败路径、持久化）。
- 测试留到最后读；测试告诉你边界，不告诉你架构。先自己预测边界，再对照测试。
- 读完后合上源码，用 10 行伪代码复述；写不出来就说明还没读懂。

### 7.2 学习笔记模板

每个切片写一份 `docs/learning/NNN-<topic>.md`（编号按顺序递增，文件里保留切片号以便和本文对照）：

```markdown
# S06 — 工具调用闭环

## 1. 这个切片拥有什么不变量？
（一句话，不超过 40 字）

## 2. 如果删掉它会怎样？
（具体故障场景，不要抽象说“会出错”）

## 3. 最难的失败模式是什么？
（给出触发条件和预期行为）

## 4. 如何无网络验证？
（测试名 + fixture）

## 5. 90 秒面试表述
（问题 → 约束 → 方案 → 代价）

## 6. 与 Pi 的差异
（有意差异 + 原因；没有就写“无”）
```

### 7.3 面试表达模板

以“工具调用”为例：

> 问题：模型返回的 tool call 如何变成可执行的副作用，并且失败可恢复？
>
> 约束：参数可能非法、工具可能抛异常、同一批调用可能并发、结果必须可重放。
>
> 方案：把 tool call 当作消息内容，把工具结果当作独立消息；执行前做 schema 校验和 before hook；执行失败转成 `is_error` 结果而不是异常；并发执行但按源顺序持久化结果；`stop_reason=length` 时整批拒绝执行。
>
> 代价：多了一层消息和校验；但换来可恢复、可观测、可测试。

### 7.4 自测题库

| 阶段 | 问题 | 对应切片 |
|---|---|---|
| P0 | 为什么 AgentMessage 和 LLM Message 要分开？ | S01 |
| P0 | 为什么 Provider 错误要编码进流，而不是抛异常？ | S02 |
| P1 | 如何把三家 Provider 的 tool call delta 归一化？ | S03 |
| P1 | 为什么 API Key 要在每次请求前解析？ | S04 |
| P2 | 画出一轮对话的完整事件顺序。 | S05 |
| P2 | 工具参数校验失败应该返回什么？为什么不是异常？ | S06 |
| P2 | 并行工具为什么结果消息要按源顺序？ | S07 |
| P2 | steering 和 follow-up 的区别？各自何时 drain？ | S08 |
| P3 | 为什么会话是树而不是列表？ | S09 |
| P3 | `read` 的截断为什么要给 `offset` 提示？ | S10 |
| P3 | 工具集变化如何告知模型？ | S11 |
| P3 | AgentSession 应该拥有哪些状态，不应该拥有哪些？ | S12 |
| P4 | JSON 模式为什么去掉 `partial`？ | S13 |
| P4 | 哪些错误重试，哪些快速失败？ | S14 |
| P4 | 压缩切点为什么不能落在 toolResult？ | S15 |
| P4 | Ctrl+C 在运行中和空闲时分别做什么？ | S16 |
| P4 | RPC 如何关联命令和响应？ | S17 |
| P5 | 扩展抛异常为什么不能杀死主循环？ | S18 |
| P5 | MCP 初始化的两个阶段是什么？ | S19 |
| 综合 | 设计一个支持 1 万并发会话的编码 Agent 服务。 | 全部 |
| 综合 | 如何让工具调用在进程崩溃后可恢复？ | S09 + T2 |
| 综合 | 如何评测一个 Harness 的“上下文管理”能力？ | S15 + T3 |

### 7.5 反模式：假学习信号

- 代码能跑，但你说不出事件顺序。
- 测试全绿，但删掉关键分支测试仍然绿。
- 能背出 Pi 的类名，但换一个需求就不知道从哪改。
- 把“移植完成”当成“理解完成”。
- 只做 happy path，失败路径靠“应该不会发生”。

对应的纠偏：

- 每个切片做一次“删分支实验”。
- 每个阶段做一次“白板重画”。
- 每个里程碑做一次“从零讲给外行听”。

---

## 8. 风险与对策

| 风险 | 触发信号 | 对策 | 回滚 |
|---|---|---|---|
| 范围蔓延 | 开始移植 TUI/全部 Provider | 回到 Tier 表；只做当前切片 | 关闭分支，保留笔记 |
| 复制偶然复杂度 | `AgentSession` 超过 1500 行 | 拆策略对象；组合根只编排 | 拆分为独立 PR |
| 异步取消 bug | 取消后仍有工具在跑/事件在发 | `CancelToken` + 每个 await 点测试 | 回退该切片的并发改动 |
| partial 别名污染 | 订阅者改消息后转录错乱 | emit 前深拷贝；测试订阅者修改 | 修复复制层 |
| JSON 形状偏差 | golden 频繁“看起来一样但字段不同” | 固定 wire 映射；结构比较 | 修 wire 层，不改业务 |
| Provider 漂移 | 录制 fixture 过期 | fixture 带日期；契约测试 | 重录 fixture |
| 性能问题 | 长会话卡顿、内存上涨 | M4 再优化；先测量 | 不动架构，优化热点 |
| 终端差异 | 中文错位、闪烁 | 后置 TUI；快照测试 | 先用 rich REPL |
| 动机下降 | 切片越做越大 | 缩小切片；先做可演示的 | 回到上一个 tag |
| 安全风险 | bash 工具执行任意命令 | 明确信任模型；可选容器 | 默认只读工具集 |

安全说明：v1 不内置权限系统，`bash` 以当前用户权限运行。文档、README、示例都要明确这一点。需要隔离时，用容器或受限 `Operations`，不要假装 Python 层能可靠沙箱化。

---

## 9. 里程碑与验收

### M0 — 可流式对话（S00–S05）

演示：

```bash
uv run python examples/s05_text.py --script fixtures/traces/s05_text/input.json
```

验收：

- [ ] 事件顺序与 golden 一致。
- [ ] 错误/取消路径有测试。
- [ ] `make verify` 全绿。
- [ ] 能白板画出 `prompt → stream → message_end → turn_end → agent_end`。

### M1 — 可执行工具（S06–S08）

演示：

```bash
uv run python examples/s06_tool_loop.py --script fixtures/traces/s06_tool_loop/input.json
uv run python examples/s08_steering.py
```

验收：

- [ ] 单工具闭环。
- [ ] 并行顺序语义。
- [ ] steer/follow-up/abort。
- [ ] 能解释“为什么结果按源顺序持久化”。

### M2 — 可恢复会话（S09–S12）

演示：

```bash
uv run python examples/s12_session.py --script fixtures/traces/s12_session/input.json
```

验收：

- [ ] JSONL 可恢复。
- [ ] 分支/fork/clone。
- [ ] 编码工具可用。
- [ ] 提示词/工具装载差异正确。
- [ ] 能解释“上下文是投影出来的”。

### M3 — 可用 CLI（S13）

演示：

```bash
uv run python -m braid_coding_agent.cli -p " summarize this repo" --model faux/faux-1 --script fixtures/scripts/summarize.json
```

验收：

- [ ] `-p` 输出干净。
- [ ] `--mode json` 每行合法。
- [ ] 退出码/SIGINT 正确。

### M4 — 长会话可用（S14–S15）

演示：

```bash
uv run python examples/s15_compaction.py --script fixtures/traces/s15_compaction/input.json
```

验收：

- [ ] 可重试错误有界退避。
- [ ] 溢出恢复只尝试一次。
- [ ] 压缩后上下文正确。
- [ ] 能解释“切点规则”和“重复压缩”。

### M5 — 可扩展（S16–S19）

演示：

```bash
uv run python -m braid_coding_agent.cli --repl --model faux/faux-1
printf '%s\n' '{"id":"1","type":"get_state"}' | uv run python -m braid_coding_agent.cli --mode rpc --model faux/faux-1
uv run python examples/s19_mcp.py --server "python fixtures/mcp/fake_server.py"
```

验收：

- [ ] REPL 可用。
- [ ] RPC 协议稳定。
- [ ] 扩展可加工具/改提示词。
- [ ] MCP 工具可调用。

---

## 10. 执行纪律

### 10.1 分支与提交

本仓库可能同时有多个 pi session 在工作。Python 重构只修改 `packages/`、`tests/`、`fixtures/`、`examples/`、`docs/` 与根级配置文件；`pi/` 是只读快照，一个字节都不要改。不要 `git add -A`，不要在未被要求时提交。需要 fixture 生成器时放在 `tools/parity/`，不要塞进 `pi/`。

```text
分支：py/slice-06-tool-loop
提交：feat(py-agent): execute one tool call and append its result
标签：py-slice-06
```

PR 描述模板：

```markdown
## Slice
S06 — 工具调用闭环（顺序执行）

## Contract
- 未知工具/非法参数/异常都变成 is_error 结果
- stop_reason=length 时整批不执行

## Tests
- packages/braid-agent/tests/test_agent_loop_tools.py（8 个）
- fixtures/traces/s06_tool_loop/（input.json + events.jsonl + final.json + meta.json）

## Demo
`uv run python examples/s06_tool_loop.py ...`

## Non-goals
- 并行执行（S07）
- 真实文件工具（S10）

## Learning note
docs/learning/NNN-tool-call-loop.md
```

### 10.2 每次会话的节奏

1. 选一个切片，读它的“上游源码”清单（只读清单里的）。
2. 写预测（事件序列 + 两条失败路径）。
3. 写测试（先失败）。
4. 实现到绿。
5. 跑示例命令。
6. 写学习笔记。
7. 更新 `PARITY.md` 和进度表。
8. 提交、打 tag。
9. 下一会话只做下一个切片，不“顺手”改别的。

### 10.3 进度表

复制到 `README.md`，每完成一个打勾：

```markdown
- [ ] S00 工程骨架
- [ ] S01 协议类型
- [ ] S02 事件流 + Faux
- [ ] S03 OpenAI-compatible
- [ ] S04 模型/凭证
- [ ] S05 最小 Loop
- [ ] S06 工具闭环
- [ ] S07 并行/钩子
- [ ] S08 有状态 Agent
- [ ] S09 会话树
- [ ] S10 编码工具
- [ ] S11 提示词/装载
- [ ] S12 AgentSession
- [ ] S13 CLI
- [ ] S14 重试/溢出
- [ ] S15 压缩
- [ ] S16 REPL
- [ ] S17 RPC
- [ ] S18 扩展
- [ ] S19 MCP
- [ ] S20 TUI（可选）
```

---

## 附录 A：TS → Python 文件映射

| TS | Python | 切片 |
|---|---|---|
| `ai/src/types.ts` | `braid_ai/types.py` | S01 |
| `ai/src/utils/event-stream.ts` | `braid_ai/event_stream.py` | S02 |
| `ai/src/utils/streaming-json.ts` | `braid_ai/streaming_json.py` | S03 |
| `ai/src/providers/faux.ts` | `braid_ai/providers/faux.py` | S02 |
| `ai/src/api/openai-completions.ts` | `braid_ai/providers/openai_compat.py` | S03 |
| `ai/src/models.ts` | `braid_ai/models.py` | S04 |
| `ai/src/auth/resolve.ts` | `braid_ai/auth.py` | S04 |
| `ai/src/utils/retry.ts` | `braid_ai/retry.py` | S14 |
| `ai/src/utils/overflow.ts` | `braid_ai/overflow.py` | S14 |
| `agent/src/types.ts` | `braid_agent/types.py` | S05 |
| `agent/src/agent-loop.ts` | `braid_agent/loop.py` | S05–S07 |
| `agent/src/agent.ts` | `braid_agent/agent.py` | S08 |
| `coding-agent/src/core/messages.ts` | `braid_coding_agent/messages.py` | S01/S12 |
| `coding-agent/src/core/session-manager.ts` | `braid_coding_agent/session/manager.py` | S09 |
| `coding-agent/src/core/system-prompt.ts` | `braid_coding_agent/prompt/system_prompt.py` | S11 |
| `coding-agent/src/core/tools/*.ts` | `braid_coding_agent/tools/*.py` | S10 |
| `coding-agent/src/core/compaction/*.ts` | `braid_coding_agent/compaction/*.py` | S15 |
| `coding-agent/src/core/agent-session.ts` | `braid_coding_agent/session/agent_session.py` | S12 |
| `coding-agent/src/modes/print-mode.ts` | `braid_coding_agent/modes/print_mode.py` | S13 |
| `coding-agent/src/modes/interactive/interactive-mode.ts`（输入循环 + 命令分发） | `braid_coding_agent/modes/repl.py` + `modes/repl_commands.py` | S16 |
| `coding-agent/src/modes/interactive/interactive-mode.ts`（消息/工具组件） | `braid_coding_agent/render/stream.py` | S16 |
| `tui/src/components/{editor,markdown,loader}.ts` | 行式渲染（不做组件树） | S16 / S20 |
| `coding-agent/src/modes/rpc/rpc-mode.ts` | `braid_coding_agent/modes/rpc.py` | S17 |
| `coding-agent/src/core/extensions/*` | `braid_coding_agent/extensions/*` | S18 |
| `mcp/src/client.ts` | `braid_mcp/client.py` | S19 |
| `tui/src/utils.ts`（宽度/换行/截断） | `braid_tui/layout.py` | S20 |
| `tui/src/tui.ts` + `tui-main-screen.ts`（渲染循环、diff） | `braid_tui/renderer.py` | S20 |
| `tui/src/components/{text,input,loader,scroll-view}.ts`、`tui.ts` 的 `Container` | `braid_tui/components/*.py` | S20 |

## 附录 B：事件协议速查

Agent 事件：

```text
agent_start
turn_start
message_start { message }
message_update { message, assistantMessageEvent }
message_end { message }
tool_execution_start { toolCallId, toolName, args }
tool_execution_update { toolCallId, toolName, args, partialResult }
tool_execution_end { toolCallId, toolName, result, isError, durationMs? }
turn_end { message, toolResults }
agent_end { messages }
```

会话/JSON 事件补充：

```text
agent_settled { aborted }
queue_update { steering, followUp }
model_changed
thinking_level_changed
compaction_start / compaction_end
auto_retry_start / auto_retry_end
extension_error
```

顺序约束：

- `agent_start` 一定在第一个 `turn_start` 前。
- `message_start` 一定先于同一条消息的 `message_update`/`message_end`。
- `tool_execution_start` 在参数预检前；`tool_execution_end` 在 `after_tool_call` 后。
- `turn_end` 在该回合所有工具结果消息之后。
- `agent_end` 是该次低层 run 的最后一个事件；会话级 `agent_settled` 在其后。

## 附录 C：会话 entry 速查

| 类型 | 参与模型上下文 | 关键字段 |
|---|---|---|
| `session` | 否 | `version`, `id`, `cwd`, `parentSession?` |
| `message` | 是 | `message` |
| `model_change` | 否 | `provider`, `modelId` |
| `thinking_level_change` | 否 | `thinkingLevel` |
| `compaction` | 是（作为 summary） | `summary`, `firstKeptEntryId`, `tokensBefore` |
| `branch_summary` | 是（作为 summary） | `summary`, `fromId` |
| `custom` | 否 | `customType`, `data` |
| `custom_message` | 是 | `customType`, `content`, `display` |
| `label` | 否 | `targetId`, `label` |
| `session_info` | 否 | `name` |
| `usage` | 否 | `kind`, `usage` |
| `context_edit` | 间接 | `targetId`, `replacement` |

## 附录 D：工具契约速查

```python
AgentTool(
    name="read",
    label="read",
    description="...",
    parameters={...},          # JSON Schema
    execute=async (tool_call_id, args, signal, on_update) -> AgentToolResult,
    prepare_arguments=None,
    output_schema=None,
    execution_mode=None,       # "sequential" | "parallel" | None
)

AgentToolResult(
    content=[TextContent | ImageContent],
    details=...,               # UI/程序化调用使用，不一定给模型
    structured_content=...,    # 匹配 output_schema，给程序化调用
    is_error=False,
    terminate=False,
    usage=None,
)
```

错误规则：

- 抛异常 = 工具失败，Agent 生成 `is_error=True` 结果。
- 返回 `is_error=True` = 业务失败，但保留 details/structured_content。
- 不要把错误只写进普通文本；模型会以为成功。

## 附录 E：推荐阅读顺序

第一遍（理解 Harness）：

1. `packages/agent/README.md`（全文）
2. `packages/agent/src/types.ts`（全文）
3. `packages/agent/src/agent-loop.ts`（全文）
4. `packages/agent/src/agent.ts`（全文）
5. `packages/ai/src/types.ts`（全文）
6. `packages/ai/src/utils/event-stream.ts`（全文）
7. `packages/ai/src/providers/faux.ts`（全文）
8. `packages/coding-agent/docs/how-pi-works.md`（全文）

第二遍（理解产品化）：

9. `packages/coding-agent/docs/session-format.md`（全文）
10. `packages/coding-agent/src/core/session-manager.ts`（按 entry 类型和 buildContext 读）
11. `packages/coding-agent/docs/compaction.md`（全文）
12. `packages/coding-agent/src/core/compaction/compaction.ts`（全文）
13. `packages/coding-agent/src/core/tools/read.ts`、`edit.ts`、`bash.ts`（全文）
14. `packages/coding-agent/src/core/system-prompt.ts`（全文）
15. `packages/coding-agent/docs/extensions.md`（选读）
16. `packages/mcp/README.md` + `packages/mcp/src/client.ts`

第三遍（按兴趣）：

17. `packages/tui/src/tui.ts` + `layout.ts`
18. `packages/durable/README.md` + `docs/spec.md`
19. `packages/evals/src/harness.ts`

## 附录 F：首周执行清单

不按天排，只按顺序。完成一个再做下一个。

1. 读 `packages/agent/README.md` + `types.ts`，写下你对“一次带工具调用的事件序列”的预测。
2. 做 S00：建 workspace、Makefile、一个 smoke test，`make verify` 通过。
3. 做 S01：8 份消息 fixture + wire 往返测试。
4. 做 S02：EventStream + Faux Provider，纯文本和工具调用两条 golden。
5. 做 S03 的第一半：SSE 解析器 + 纯文本/usage fixture。
6. 做 S03 的第二半：工具调用 delta + 错误路径。
7. 做 S04：`Models` + auth + `stream_simple`。
8. 做 S05：最小循环，事件顺序 golden。
9. 复盘：白板重画一次完整链路；写 S00–S05 的学习笔记；打 M0 tag。

如果某一项卡住超过一个专注会话，缩小它，而不是绕过它。最小编译单元是“一个可验证的行为”，不是“一个文件”。

---

## 结语

这份文档的核心不是 21 个切片，而是三条判断标准：

1. 这个改动是否只引入一个可验证的新行为？
2. 我是否能用测试证明它在失败时也正确？
3. 我是否能用 90 秒把它讲清楚，包括代价？

三条都成立，才算完成一个切片。否则，代码只是写完了，理解还没有发生。
