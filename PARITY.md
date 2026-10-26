# PARITY — 与 Pi 的行为差异台账

> 对照基线：Pi 1.4.0（见 [docs/learning/source-baseline.md](./docs/learning/source-baseline.md)）
> 地位：这是 PLAN.md §2.4「一致性契约」的落地台账。规则只有一条——
> **每一处有意差异占一行，并且必须有一条测试固定它**；台账里没有的差异按缺陷处理。

## 0. 怎么读

- **差异（P-xx）**：我们**故意**与 Pi 不同，且能说出理由与代价。
- **保留但未建模**：字段原样读写但不参与语义，属 PLAN §2.6 的"不移植清单"，不是差异。
- **范围**：本切片没做（而不是做不到），后续切片补上，不写进差异表。
- **证据**：测试名或 fixture 名。回归时先跑证据，再读理由。

## 1. 差异台账

### S01 协议类型与 JSON 往返

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-01 | 消息 JSON | 区分 `details: undefined`（键不存在）与 `details: null`（键存在但空），后者会被 `JSON.stringify` 写出 | 两者都表示"没有 details"，写回时**省略键** | Python 只有 `None` 一种空值。`details` 里的 `null` 与缺失语义相同（都没有结构化细节），S06 的 `AgentToolResult.details` 也按 `JsonValue \| None` 设计，全项目保持一个约定。代价：显式 `null` 会在写回时消失；若将来需要精确三态，改为哨兵 `MISSING` 并同步 S06 | `test_details_null_loses_the_key` |
| P-02 | 消息 JSON | 只有一种 `number`：`JSON.stringify(0.0)` 输出 `0`，`JSON.stringify(1.0)` 输出 `1` | 保留 `int`/`float` 区别：`0.0` 输出 `0.0` | 结构相等（`0.0 == 0`）不受影响，只影响**文本**形式。因此 golden 一律比较解析后的结构，不比较字节（PLAN §3.4） | `test_round_trip_preserves_structure` |
| P-03 | 系统消息重放 | `sections` 的顺序由 JS 对象决定：整数样式的键（`"0"`、`"1"`）会被提到最前，其余保持插入顺序 | 完全保持读入顺序（Python `dict` 保序） | 上游文档自己也建议"避免用整数做节名"，正常节名（`preamble`/`tools`/`cwd`）两边一致。代价：若真用了整数节名，重放顺序会与 Pi 不同 | `test_system_message_text_order` |
| P-04 | 消息 JSON | 无运行时校验：未知内容块 `type` 原样透传，直到 Provider 适配器才可能出错 | 立刻抛 `WireError`，错误信息带字段路径 | 块类型决定它能不能进 Provider 请求；在解析层失败比在适配层失败定位更近。代价：Pi 未来新增块类型时，旧版 ppi 读新会话会失败（S09 加载会话时由调用方决定跳过还是中止） | `test_unknown_block_type_is_rejected` |
| P-05 | 消息 JSON | 类型允许 `redacted: false`，但实际只在被遮蔽时写 `true` | 读入 `false` 等价于"未设置"，写回省略该键 | 与上游实际输出保持一致；避免产生 TS 永远不产生的键 | `test_thinking_redacted_only_written_when_true` |
| P-06 | 内部类型 | `type`/`role` 是对象上的普通字段，可被运行时改写 | 类常量（`ClassVar`），不可作为构造参数 | 判别量是"这个类是什么"，不是"这个对象现在是什么"。构造不出 `type="image"` 的 `TextContent`，也不让判别量混进 `__eq__`。wire 形状不变 | `test_role_maps_to_expected_class` |

## 2. 保留但未建模的字段（PLAN §2.6）

这些字段**读得进、写得出**，但不参与任何语义，也不会被发送给 Provider：

| 字段 | 位置 | 处置 |
|---|---|---|
| `thoughtSignature` | `ToolCall` | 进 `ToolCall.extra` |
| `namespace` | `ToolCall` | 进 `ToolCall.extra` |
| `deferred` | `AssistantMessage` | 进 `extra`（`DeferredHandle` 与延迟回取不移植） |
| `diagnostics` | `AssistantMessage` | 进 `extra`（Provider 诊断，只给排查用） |
| `nestedCalls` | `ToolResultMessage` | 进 `extra`（codemode 嵌套调用记录） |
| `constrainedSampling` | `Tool` | 进 `extra` |

「保留但未建模」的代价：这些字段在 Python 里没有类型，写代码时拿不到补全和校验。
收益：会话文件的前向兼容不会因为某个 Provider 特有字段而崩，且不需要为不用到的能力
维护类型（PLAN §2.3-2「不引入未使用的抽象」）。

## 3. 本切片未覆盖的范围（不是差异）

| 内容 | 归属 |
|---|---|
| `Model`（模型目录项、能力、价格） | S03 / S04 |
| `AgentMessage` 与自定义角色（`bashExecution`/`custom`/…） | S05（`pi_agent`） |
| `AssistantMessageEvent` 流式事件 | S02 |
| 会话 entry 的 ISO 8601 时间戳、JSONL 树 | S09 |
| `DeferredHandle` / 延迟结果回取 | 不移植（PLAN §2.6） |

## 4. 变更流程

1. 先在这里加一行（或在原行上修订），写清 Pi 行为、ppi 行为、理由、代价。
2. 再写一条能失败的测试固定它，把测试名填进"证据"。
3. 最后改代码。顺序反了就会出现"代码这么写，但没人知道为什么"。
