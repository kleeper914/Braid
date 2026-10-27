# 学习文档索引

每个逻辑改动对应一份 `NNN-<topic>.md`，格式见仓库根 `AGENTS.md` 第 3 条：
**原项目如何实现 → 本次做了什么 → 提炼出的 Agent 知识 → 如何验证**。

| 编号 | 主题 | 对应切片 | 状态 |
|---|---|---|---|
| 000 | [上游基线](./source-baseline.md) | — | 已固定（Pi 1.4.0） |
| 001 | [工作区骨架：让 `uv sync` 一次装好可验证的环境](./001-workspace-skeleton.md) | S00 | 完成 |
| 002 | [协议类型与 JSON 往返：让消息无损穿过 Python](./002-protocol-types-wire.md) | S01 | 完成 |
| 003 | [事件流与 Faux Provider：把不确定性关进协议](./003-event-stream-faux.md) | S02 | 完成 |
| 004 | [EventStream 逐方法拆解：一个 135 行的原语如何定义"一次响应"](./004-event-stream-design.md) | S02 专题 | 完成（含待修缺陷 D-01） |
| 005 | [OpenAI-compatible Provider：把一家厂商的 SSE 归一化成事件协议](./005-openai-compatible-provider.md) | S03 | 完成 |
| 006 | [模型注册、凭证与 Stream Facade：把"用哪个模型、以谁的身份、走哪条传输"拆开](./006-models-auth-facade.md) | S04 | 完成 |
| 007 | [最小 Agent Loop：把一次 prompt 变成一串事件和一条转录](./007-minimal-agent-loop.md) | S05 | 完成 |

相关文档：

- [PLAN.md 初步评估](../plan-review.md) —— 重构方案的质量/准确性/合理性对账，含 8 条修订建议。
- [PARITY.md](../../PARITY.md) —— 与 Pi 的已知行为差异台账（逐条带测试证据）。
- `003` 第 5 节是**设计追问**（2026-10-26 追加，无代码改动）：为什么 `EventStream` 是
  "单生产者、多消费者"，以及"多消费者"其实是分摊而非广播。后续切片若改了这条契约，
  先改那一节。
- `004` 是同一契约的**实现层**拆解（逐方法 + 时序 + 与上游对账）。其中 **D-01**
  （`result()` 在"只推终态事件、不调 `end()`"时不醒）是已复现的待修缺陷，
  修它时必须同时补测试并回填 `004 §7`。
- `005` 的 §2.3 记了一处**与 PLAN 措辞的差异**（完成判定以 `finish_reason` 为准，
  不以 `[DONE]` 为准）。改 PROVIDER 行为前先读那一节。
- `006` 的 §2.3 列了**与 PLAN 草图签名的四处偏离**（`AuthResolver` 收 Provider 对象、
  Provider 协议多两个成员、`Models` 多一个时钟、`list_models` 可按 provider 过滤）。
  §3.2 的"失败时机是 API 契约"是 `stream` 与 `stream_simple` 错误纪律不同的依据，
  改这两处之前先读那一节。
- `007` 的 §2.2-1 记了 **Protocol 在 pyright strict 下被否掉的三次尝试**，以及最终为什么
  用 `Message | CustomAgentMessage` 联合类型。§4.3 是两次"删分支看测试变红"的真实结果，
  重构失败收尾与快照逻辑之前先读那一节。

## 阅读顺序

1. 先看 `source-baseline.md`：确认"照着哪一版写"。
2. 再看当前切片的文档：重点读"与 Pi 的差异"和"尚未覆盖"两节，避免把未验证的东西当结论。
3. 需要追溯时，文档里的上游路径可以直接在 `./pi/packages/` 下打开。

## 约定

- 编号即顺序，不复用、不跳号。
- 文档一旦发现自己写错（例如把 Pi 的行为说反了），**先改文档再改代码**，并在原处留一句说明改了什么。
- 每份文档都必须有"如何验证"，且写的是**真实跑过的命令与输出**，不是"应该可以"。
