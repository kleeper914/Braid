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

### S02 事件流与 Faux Provider

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-07 | 事件流 / 文本测量 | JS 字符串按 **UTF-16 码元**计数：`splitByTokenSize` 的分块边界与 `length / 4` 的 token 估算都基于码元 | 按 **Unicode 码点**计数（Python `len` 的语义） | BMP 以内两者完全相同；emoji、生僻字等补充平面字符上，同样的字符数会算出一半的码元数，因此 delta 边界更粗、token 估算更小。拼回去的文本一致，只有分块粒度与 usage 数值受影响 | `test_chunks_count_code_points_not_utf16_units` |
| P-08 | 事件流 | `end()` 之后若没有结果，`result()` 返回一个**永不 resolve** 的 Promise | 抛 `StreamEndedWithoutResult` | Python 没有"未处理的 pending Promise"告警，永久挂起会变成 CI 里的死锁/超时——看起来像"跑得慢"，而不是"契约破了"。两者都不会让调用方继续，但失败方式不同 | `test_result_raises_when_ended_without_result` |
| P-09 | Faux Provider 入口 | `stream()` 普通同步函数，内部 `queueMicrotask` 启动生产，不要求调用方处于事件循环 | 必须在运行中的事件循环内调用，否则抛 `RuntimeError` | JS 运行时自带事件循环，Python 没有"隐式 loop"可以挂任务。代价：示例与测试必须先 `asyncio.run` / `pytest-asyncio`，不能像 TS 那样在任意同步代码里拿到流 | `test_stream_requires_a_running_event_loop` |
| P-10 | Faux 用量估算 | 支持 `sessionId` + `cacheRetention` 的 prompt cache 模拟（`cacheRead`/`cacheWrite` 非 0） | 只估算 `input`/`output`，缓存两项恒为 0 | 缓存模拟依赖会话级缓存保留策略，属 S14 能力，且目前没有调用方读这两个字段。代价：想用 faux 构造"缓存命中"场景要等 S14 | `test_usage_estimate_uses_the_whole_prompt_and_output_text` |
| P-11 | 事件协议 | `partial` 用对象展开做**浅拷贝**：所有事件共享同一个 `content` 数组与内容块对象，后到的 delta 会改到先前事件里的 partial | 每次 emit 前 `copy.deepcopy`，partial 是真正的快照 | 契约要求 partial 是"到目前为止的副本"（PLAN S02）。上游的共享引用会让"边流边读已有事件"的 UI 看到已变化的内容，也让测试无法断言中间态。代价：每个 delta 一次深拷贝，总量 O(n²)；faux 的消息规模可忽略，S03 的真实流若成瓶颈，可改为不可变内容块 + 结构共享 | `test_partial_is_a_snapshot_not_a_shared_reference` |

### S03 OpenAI-compatible Provider

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-12 | 请求映射（thinking） | 按 `compat.thinkingFormat` 把 thinking 回传成 `reasoning_content`/`reasoning`/`reasoning_text`，或把 `thinkingSignature` 里的 `reasoning_details` 原样回传 | **一律不回传** thinking 块 | 目标端点（DeepSeek/Qwen/Moonshot/vLLM）要求互不相同：DeepSeek 文档明确说输入不要带 `reasoning_content`，llama.cpp 反而要求带上。上游靠 40+ provider 的 compat 矩阵分别处理，属于"厂商适配"而非 Provider 机制。代价：多轮推理对话少了上一轮思考（思考不是对话内容，对结果影响很小）；想恢复需先实现 compat 探测 | `test_convert_messages_does_not_replay_thinking_blocks` |
| P-13 | 请求映射（system 角色） | 仅当 `compat.supportsMidConvoSystemMessages` 为真时保留中间系统消息；`compat.supportsDeveloperRole` 为真时用 `developer` 角色，并用 `renderSystemMessageUpdate` 给补丁加"第 X 节已更新"的框架文本 | **总是折叠**成开头一条，角色固定 `system` | 目标端点的共同子集就是"开头一条 system"。`developer` 只有 OpenAI 新模型认识，中间系统消息的补丁框架文本是为兼容层准备的。代价：接 OpenAI 原生端点时少了 developer 语义；中间系统消息只能以"追加文本"的形式被模型看到 | `test_build_request_collapses_mid_conversation_system_messages`、`test_request_body_for_a_tool_round_trip` |
| P-14 | 请求映射（兼容矩阵） | 按 `provider`/`baseUrl` 自动探测：`max_tokens` vs `max_completion_tokens`、`strict`、`store`、`prompt_cache_key`、`cache_control`、`enable_thinking`/`thinking.type`/`chat_template_kwargs`、grammar tools、`reasoning_details` | 只发必要字段。`max_tokens` 字段名由 `OpenAICompatConfig.max_tokens_field` **显式配置**；不发 `strict`/`store`/缓存控制/各家思考开关 | 探测表是"支持哪些厂商"，不是"Provider 怎么工作"；显式配置比按 URL 猜更可预测，也避免"服务端拒绝未知字段"这类只能靠线上试出来的失败。代价：换端点时要手动设一次字段名；Qwen 的 `enable_thinking` 等开关要等 S04 的 compat 层 | `test_max_tokens_field_is_configurable`、`test_request_omits_unset_options_and_uses_option_overrides` |
| P-15 | 请求映射（工具结果图片） | 工具结果含图片且 `model.input` 包含 `image` 时，追加一条 user 消息带 `image_url` | 只发占位文本 `(see attached image)`，不追加图片消息 | S03 非目标写明"图片先留接口"；完整链路要先有图片缩放/尺寸策略，而那属于 S10 的 `read` 工具产出图片块。代价：截图类工具的结果模型看不到，只能看到占位文本 | `test_convert_messages_describes_image_only_tool_results` |
| P-16 | 流式 JSON（预览） | 增量状态机（450 行），非法代理项按 UTF-16 码元原样保留 | 每次 `snapshot()` 重扫累积文本；孤立代理项替换为 `U+FFFD` | 工具参数规模小（几十到几千字符），重扫的成本可忽略，换来"单一纯函数、可与 `json.loads` 对拍"的可验证性。孤立代理项在 Python 里能存进 `str` 却无法编码成 UTF-8，保留它会把错误推迟到写会话文件时。代价：极长参数下是 O(n²)；预览里的孤立代理项显示为 `�`（最终值由 `parse_tool_call_arguments` 决定，不受影响） | `test_snapshot_matches_json_loads_on_valid_documents`、`test_unicode_escape_and_surrogate_pair_decode` |

### S04 模型注册、凭证与 Stream Facade

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-17 | `Models.stream_simple` 的错误时机 | `streamSimple` 走 `lazyStream`，未知 provider 与凭证失败**编码成 `error` 事件**（同步返回一个必然失败的流） | 可判定的检查（provider、图片能力、凭证）在**返回流之前同步抛** `ModelsError`；返回之后的失败仍编码进流 | PLAN S04 契约明确允许（"`stream_simple` 可以在返回流之前同步抛错"）。凭证解析是同步的，检查天然能在返回流前完成；应用代码在发起请求前就能发现配置错误，不用异步等一个必然报错的流。代价：调用方要在 `stream_simple` 外面 try/except；Agent Loop 用 `stream`，不受影响（两者的错误纪律见学习文档 006 §3.2） | `test_missing_credentials_raise_an_actionable_error`、`test_unknown_provider_raises_for_stream_simple` |
| P-18 | 凭证来源层级 | 显式参数 > 存储凭证（credential store，含 OAuth 刷新与锁）> ambient（环境变量、AWS profile、ADC 文件） | 显式参数 > 环境变量 > 配置文件；没有凭证存储与 OAuth | OAuth、登录流、凭证存储锁按 PLAN §2.6 不移植；配置文件顶替"存储凭证"这一级，链的形状不变。代价：没有"登录一次、长期复用"的能力，凭证只能来自环境或手写文件；接 OAuth 厂商（Anthropic Pro/Max）时要在 S13 之前补 | `test_env_wins_over_config_file`、`test_config_file_is_used_when_env_is_missing` |

### S05 最小 Agent Loop

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-19 | run 级失败的收尾位置 | `runAgentLoop` 不捕获异常；`convertToLlm` 抛错时 Promise 拒绝，`agent_end` 不会发出，由 `Agent.runWithLifecycle` 的 catch 调用 `handleRunFailure` 补事件 | `agent_loop` 的流边界捕获异常，按同一形状补 `message_start` → `message_end` → `turn_end` → `agent_end`；S08 的 `Agent` 走 `run_agent_loop` 并保留自己的 catch，两条路径规则相同 | Python 的 `EventStream` 没有"拒绝"通道：后台任务抛了异常，消费者的 `async for` 会永远等不到 `agent_end`，表现成静默死锁（与 P-08 同一类问题）。代价：同一规则在流边界与 `Agent` 层各有一份代码；好处是"谁来接收异常，谁负责翻译成消息"这条分层在两侧都成立 | `test_convert_to_llm_failure_becomes_an_error_message`、`test_stream_without_terminal_event_is_reported_as_error` |
| P-20 | 事件里的消息是否复制 | `message_start` / `message_update` 用对象展开做浅拷贝，多个事件共享同一个 `content` 数组；`message_end` / `turn_end` 直接传消息本体 | 上述事件里的消息一律 `copy.deepcopy`；`agent_end.messages` 顶层列表复制、消息本体与 `stream.result()` 相同 | 契约要求"订阅者改事件不影响转录"（PLAN §8 的 partial 别名污染）。上游的浅拷贝让"边流边读已有事件"的订阅者看到已变化的内容。代价：每个事件一次深拷贝，单条消息的量级可忽略；长会话的 `agent_end` 每次 run 多一次 O(n) 复制 | `test_event_messages_are_snapshots` |
| P-21 | `turn_end.message` 的类型 | `AgentMessage`（运行时永远是助手消息） | `AssistantMessage` | 事件消费方（S13 的 JSON 模式、S17 的 RPC）都要读 `stop_reason` 与 `error_message`，收窄类型省掉每处 `isinstance`。代价：如果将来 `turn_end` 需要承载非助手消息，要放宽类型 | `test_text_turn_event_order`（断言 `turn_end.message` 是 `AssistantMessage` 且带 `stop_reason`） |

### S06 工具调用闭环

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-23 | 工具参数校验 | `validateToolArguments` 先 `Value.Convert` + `coerceWithJsonSchema` 做类型强制转换（`"5"`→`5`、`"true"`→`true`、`null`→`0`/`""`/`false`），并用 `normalizeOptionalNulls` 删掉可选字段的显式 `null` | 按 JSON Schema 严格判定，类型不符即失败；也不把可选字段的显式 `null` 删掉 | 那套转换是 40 多家 Provider 的参数口味差异（属于厂商适配），会掩盖"模型给了错类型"这个事实。严格判定把问题交回模型，错误信息里带字段路径与收到的原文，模型能自己改对。代价：模型若习惯把整数写成字符串，会多一次失败往返 | `test_string_where_integer_expected_is_rejected_not_coerced`、`test_bool_is_not_an_integer` |
| P-24 | 工具结果的副本语义 | `tool_execution_end.result` 传对象本体；`createToolResultMessage` 直接把 `result.content` 数组放进消息（两边共享同一个数组） | 事件里的结果 `copy.deepcopy`；进消息时内容列表再复制一次 | 与 P-20 同一条规则延伸到工具事件：订阅者或工具自己留着的引用改不动转录。代价：每次工具调用多一次深拷贝；工具结果含大段文本时（S10 的 `read`）是 O(n) 复制，相对于一次模型往返可以忽略 | `test_tool_events_are_snapshots`、`test_tool_result_is_copied_into_the_transcript`、`test_async_event_sink_cannot_corrupt_the_tool_result` |

### S07 并行工具与钩子

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-25 | 取消时的工具结果 | 批次中途取消即跳出循环：后续调用既没有 `tool_execution_end`，也没有 `toolResult` 消息，转录里留下没有结果的 `toolCall` | 每个调用都产出结果：已开始的交给工具自己响应取消，未开始的直接得到 `is_error=True` 的 `Operation aborted` | 下一回合的请求要求"每个 `toolCall` 都有对应结果"，悬空调用会被 Provider 拒掉；取消之后通常还要继续对话（用户按了 Ctrl+C 只是想停下当前动作），转录必须仍然成立。代价：取消时的结果消息比上游多几条，UI 会显示"这批里有几个被取消" | `test_cancelled_batch_still_produces_a_result_for_every_call`、`test_cancel_from_the_first_hook_aborts_the_remaining_calls` |
| P-26 | `after_tool_call` 的合并语义 | 字段为 `undefined` 表示不覆盖，因此可以把 `details` 显式设成 `null`（清空但保留键） | `None` 一律表示"不覆盖"，无法把 `details` / `usage` / `structured_content` 清成空值；`content` 可以传空列表来清空 | Python 只有一个空值，区分"没给"与"给了空"要靠哨兵，而这三个字段没有"必须清空"的真实场景（P-01 已把 `details` 的两种空语义合并）。代价：将来若出现"抹掉工具细节"的需求，要引入哨兵并同步 `AfterToolCallResult` | `test_after_hook_keeps_omitted_fields` |

### S08 有状态 Agent 与消息队列

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-27 | `Agent` 的构造参数 | `new Agent({ initialState: { systemPrompt, model, tools, messages }, ... })`，两层结构；`systemPrompt` 与工具声明会被合成首条系统消息（`createInitialSystemMessage`） | 关键字参数平铺：`model` / `messages` / `tools` / …；没有 `system_prompt` 参数，首条系统消息由调用方作为 `messages[0]` 传入 | 合成首条系统消息要重放工具声明（`toToolDeclaration`），那是 S11 的 `declareToolChanges` 与前缀合成能力；现在做只能做一半。平铺参数也省掉一层只做转发的壳。代价：调用方要自己写 `SystemMessage`；S11 落地后可加一个便捷构造器，不必改这里 | `test_prompt_records_the_transcript_in_state` |
| P-28 | `finish_turn` 的返回值 | `{ action: "continue" }` / `{ action: "end" }` / `undefined` | `"continue"` / `"end"` / `None` | 单个判别量的联合类型在 Python 里就是一个 `Literal`，包成对象只会多一层 `.action`。语义一字不差：`None` 保留原调度，`end` 在 `turn_end` 之后立刻收尾 | `test_finish_turn_end_stops_before_polling_the_queues`、`test_finish_turn_continue_forces_one_more_request_without_new_messages` |
| P-29 | `reset()` 保留的基线 | 从**当前**转录重放首条系统消息（`getCurrentSystemMessage`），因此中途用系统消息打过补丁的提示词会被保留 | 恢复**构造时**传入的 `messages` 深拷贝；中途追加的系统消息补丁会一起丢掉 | 重放需要 "系统消息合并 + 工具声明差异" 这套能力，属 S11。当前实现把"基线"定义成一个可解释的快照而不是重放结果，行为确定且可测。代价：S11 之前，`reset` 之后提示词回到初始版本；补丁类系统消息不能靠 `reset` 保留 | `test_reset_keeps_the_system_message_and_clears_the_queues` |
| P-30 | `abort()` 的实现 | `AbortController.abort()`，`AbortSignal` 同步通知监听者 | `CancelToken.cancel()`，只置标志；Provider 在两帧之间、工具在自己的检查点轮询 | 取消是协作式的（见 `braid_ai.cancel` 的模块注释）：Python 没有同步 abort 通知，用 `Task.cancel()` 会让异常穿透清理路径。代价：取消的生效延迟取决于被取消方的检查点密度；真实 SSE 上实测在下一帧就停住 | `test_abort_produces_an_aborted_message_and_the_agent_goes_idle`、`test_agent_state_live.py::test_live_abort_mid_stream_leaves_an_aborted_message` |
| P-31 | 订阅者异常 | `processEvents` 里直接 `await listener`，异常冒到 `runWithLifecycle` 的 catch，转成失败消息 | 同一条规则；区别是 Python 把"监听器在失败消息上再次抛错"也照实传播给 `prompt()` 的调用方，因此那种情况下转录里没有失败消息 | 事件通道是同一个：失败消息也要经过监听器，监听器坏了就没有"能送达的失败消息"这回事。把异常吞掉会让调用方以为 run 正常结束。代价：一个总在抛错的监听器会让每次 `prompt()` 都抛异常，且看不到错误消息 | `test_listener_that_keeps_failing_resets_state_and_raises`、`test_listener_error_is_turned_into_an_error_message` |

### S09 会话树与持久化

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-32 | fork / clone | `createBranchedSession` **原地替换**当前对象（`this.fileEntries = ...`），返回新文件路径 | 返回**新的** `SessionManager`，原会话完全不动 | PLAN S09 的签名就是 `fork(entry_id) -> SessionManager`。"追加式"的不变量用不可变语义表达更干净：调用方不必担心 fork 会把手里这个对象换血。代价：上游调用点（`/fork`、`/clone`）少一次 `setSessionFile` 的间接，ppi 侧 S12 组装时要自己持有新对象 | `test_fork_writes_new_file_with_parent_pointer`（断言原文件行数与叶子不变） |
| P-33 | 坏行策略 | `loadEntriesFromFile` 对**所有**解析失败的行静默跳过（`parseSessionEntryLine` 返回 null 就丢）；只有"无换行符结尾的尾巴"会补 `\n` 修复 | 只忽略**没有换行符结尾的坏尾行**（真正的写入中断，照样补 `\n`）；**已终止的坏行抛 `SessionFormatError`** | 能写出完整一行再换行，说明不是截断而是真实损坏；静默跳过等于悄悄丢历史，而丢掉的可能是唯一一条工具结果，恢复后模型上下文就缺一段。代价：手工编辑坏的会话文件（哪怕只坏一行）整个打不开，必须先手工修复 | `test_terminated_bad_line_in_the_middle_raises`、`test_truncated_tail_is_ignored_and_repaired` |
| P-34 | 落盘时机 | `appendFileSync` 只保证进 OS 缓冲，不 fsync | 每次追加/重写后 `flush + os.fsync`（构造参数 `fsync=True` 默认开，可关） | PLAN S09 契约："追加只写一行，写完 flush + fsync（可配置）"。会话是崩溃后唯一的事实来源，掉电丢最后几行等于丢一次工具调用。代价：每条目一次 fsync 的耗时（交互频率下无感，批量导入大会话时可传 `fsync=False`） | `test_file_created_only_once_a_user_message_exists` |
| P-35 | 会话 id | `uuidv7()`（时间有序） | `uuid4()` | Python 3.12 标准库没有 uuid7（3.14 才有），自己实现属于"造轮子绕过依赖"。PLAN §2.4 明确会话文件"ID 生成器"允许不同；文件名前缀是 ISO 时间戳，目录排序不受影响 | `test_in_memory_stays_off_the_filesystem`（间接），实现见 `manager.py` 的默认 `session_id_factory` |
| P-36 | `appendCompaction` 的签名 | `appendCompaction(summary, firstKeptEntryId, tokensBefore, details?, fromHook?, usage?)`，检查点系统消息**总是**内部计算（`getCurrentSystemMessage(buildSessionProjection())`） | 关键字参数 `append_compaction(*, summary, tokens_before, first_kept_entry_id=None, system_message=None, usage=None, details=None, from_hook=False)`；`system_message` 不传时同样从当前投影计算；`first_kept_entry_id=None` 保留"存自己 id"的语义；`from_hook` 只接受布尔（S18 之后有了调用方：扩展提供的摘要写 `fromHook=true`，见 P-69/`_persist_compaction`） | 检查点系统的计算规则与上游一致；`from_hook` 在 S18 之前没有调用方，按 §2.3-2 后置。代价：想写其他取值的调用方只能直接构造 entry 对象 | `test_compaction_checkpoint_computed_from_projection`、`test_retain_none_compaction_keeps_only_summary_and_after`、`test_session.py::test_extension_can_provide_the_summary` |
| P-37 | `message` 条目里的角色 | 无运行时校验：任何 role 原样透传（`JSON.parse` 出来什么存什么）；`appendMessage` 的 docstring 说"不允许写 compactionSummary/branchSummary"但不拦 | 写入侧：`append_message` 拒收这两种投影角色；读取侧：`message` 条目里出现未知 role 或这两种投影角色抛 `SessionFormatError`；`custom` 缺 `customType` 宽松为空串（v2 hookMessage 迁移兼容） | 摘要消息只能由对应条目生成（单一来源），混进 `message` 条目会让"摘要从哪来"出现第二个答案；未知 role 静默透传等于让一段无法解释的上下文悄悄进模型。代价：Pi 未来新增存储角色时，旧版 ppi 读新会话会失败（与 P-04 同一取舍） | `test_append_summary_roles_as_messages_is_rejected`、`test_unknown_message_role_is_rejected`、`test_projection_roles_are_rejected_in_message_entries`、`test_custom_message_with_missing_custom_type_is_lenient` |

### S10 编码工具集

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-38 | `edit` 的文本匹配 | 精确匹配失败后退到**模糊匹配**：两边做 NFKC、去行尾空白、弯引号换 ASCII、长短破折号换 `-`，命中后按行把改动叠回原文（`edit-diff.ts:207-362`） | **只做精确匹配**；找不到、不唯一、重叠都直接报错，错误里说明"必须逐字匹配" | 模糊匹配会写入模型没有逐字给出的内容，而 `details.diff` 是给人确认"要改什么"的；两者不一致时确认失去意义。代价：模型写错空白时多一次失败往返（实测 DeepSeek 读完文件后一次通过） | `test_missing_text_is_reported_and_file_untouched`、`test_tools_live.py::test_live_read_edit_bash_workflow` |
| P-39 | 工具 `details` 的键名 | camelCase（`truncatedBy`、`fullOutputPath`、`firstChangedLine`、`matchLimitReached`…） | snake_case（`truncated_by`、`full_output_path`、`first_changed_line`、`match_limit_reached`） | `details` 不进 wire、只给 UI 与程序化调用方（PLAN §2.4 允许不同）。Python 侧统一一种命名，避免"外层 snake、内层 camel"的混搭。代价：从 TS 侧迁移 UI/脚本时要逐字段改名 | `test_details_are_json_ready`、`test_diff_and_patch_are_reported_in_details` |
| P-40 | `grep` / `find` 的实现 | 调 `rg --json` / `fd --glob` 子进程（`ensureTool` 必要时下载二进制），`.gitignore`、隐藏文件、二进制跳过都由它们处理 | 自己遍历目录（`iter_files`）+ `pathspec` 解释逐层 `.gitignore`；固定剪枝 `.git` 与 `node_modules`；NUL 字节判定二进制 | 依赖外部二进制的工具在干净环境里不可用，测试也无法离线。`.gitignore` 是成熟格式，交给 `pathspec`；手写通配符翻译迟早死在 `**`、否定模式、目录尾斜杠三处。代价：大仓库明显更慢；glob 语义"接近但不逐字相同"（`**` 可跨层且可匹配零层，`*` 不跨 `/`） | `test_gitignore_node_modules_and_git_are_skipped`、`test_negated_gitignore_pattern_restores_a_file`、`test_double_star_matches_nested_paths`、`test_binary_files_are_skipped` |
| P-41 | `read` 的图片 | 按 MIME 解码，按模型限制缩放后返回 `TextContent + ImageContent` | 只返回一段占位文本（类型、大小、"本构建不发送图片"） | PLAN S10 非目标写明"不做图片缩放（先返回占位文本）"：完整链路需要尺寸策略与模型能力矩阵。代价：看截图的编码任务不可用，模型只能改用 `bash` 检查文件 | `test_image_returns_a_placeholder_instead_of_bytes` |
| P-42 | `Operations` 接口形状 | 七个按工具拆分的部分接口（`ReadOperations`、`WriteOperations`、`EditOperations`、`BashOperations`、`GrepOperations`、`FindOperations`、`LsOperations`），每个只声明该工具用到的方法 | 一个 `FileOperations`（exists / is_dir / is_symlink / read_bytes / write_text / mkdir / readdir / check_access）+ 一个 `ShellOperations`（exec） | 七个接口是同一个对象的七份部分视图：接一个远端实现要填七遍重复方法，其中五个完全一样。代价：单个工具无法只替换"读文件"这一个动作；真出现细粒度替换需求时再拆 | `test_operations.py`（内存实现只实现 8 个方法，六个文件工具照常工作） |

### S11 系统提示词与工具装载

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-43 | 提示词分节（自定义 prompt） | 传了 `customPrompt` 就**整块替换**开头部分：`tools` 与 `rules` 两节一并跳过 | 只替换 `preamble`，`tools` / `rules` 照旧生成 | PLAN S11 契约写明"`custom_prompt` 替换 `preamble`，但仍保留工具/规则等 section"。丢掉工具清单等于让模型不知道自己有什么工具，用户只是换了一段开场白，没有要求它失去能力。代价：想彻底接管提示词的用户拿不到"空壳"版本，得自己写 `append_system_prompt` 覆盖 | `test_custom_prompt_replaces_only_the_preamble` |
| P-44 | 声明比较 | `JSON.stringify(toToolDeclaration(x))` 逐个比字符串，参数键顺序不同就判成"定义变了"，于是白发一遍移除+添加 | 按键排序后的规范 JSON 比较，键顺序不影响判定 | 键顺序不改变模型对这个接口的理解；Pi 的字符串比较是"省一个深比较依赖"的副作用（其注释也这么说）。用 JSON 文本而不是 Python `==`，是为了避开 `True == 1`、`1.0 == 1` 这三者在 JSON 里本不等价的情形。代价：真正只改了键顺序的重声明不会通知模型（模型本来也不受影响） | `test_declarations_equal_ignores_key_order`、`test_declarations_equal_distinguishes_boolean_from_number` |
| P-45 | 上下文文件长度 | 无上限：找到几份塞几份 | 合计上限 32k 字符（`max_total_chars`，`0` 表示不限），超限时从**优先级最低**的一端截断，截断处写 `[... truncated N characters ...]` | PLAN S11 交付物要求"限制总大小"。一个几万字的 `AGENTS.md` 会把上下文预算吃光，而离 `cwd` 最近的规则最不可替代，所以先牺牲全局与仓库根的那份。代价：被截断的规则模型看不到，需要人把长文件拆到更靠近 `cwd` 的层级 | `test_budget_truncates_the_outermost_file_first`、`test_budget_drops_files_that_get_no_share` |
| P-46 | 提示词的 `docs` 节 | 总是渲染，路径指向随包分发的 `README.md` / `docs/` / `examples/`（`config.ts` 的 `getReadmePath` 等） | 只有显式传入 `PromptDocs` 才渲染 | ppi 不是随包分发的产品，没有那份文档。指向不存在的路径比不指更糟：模型会去读、然后失败。代价：接真实产品时要由组装点传一次三类路径 | `test_docs_section_is_absent_without_paths`、`test_docs_section_uses_given_paths` |

### S12 AgentSession 编排

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-47 | 落盘时机的实现位置 | `_handleAgentEvent` 在 `message_end` 里逐角色写盘；用户消息没有预写盘 | 同样只挂在 `message_end`，收进独立的 `SessionRecorder`（类型过滤 + 用量累计） | 同一机制。单独成类是因为"哪些消息能存储"与"用量统计"是两条会独立演化的规则。代价：多一个对象。PLAN 草图里的"用户消息在进入 Agent 前写盘"不需要额外代码——循环在第一次请求前就把 prompt 消息走完 `message_end`（见 014 §4.4 实验 2） | `test_user_message_reaches_the_file_before_the_request`、`test_prompt_persists_system_user_and_assistant` |
| P-48 | 恢复时解析不了的模型 | `modelFallbackMessage` 字符串返回给调用方（CLI 显示） | `logger.warning` 并保留构造 Agent 时给的模型 | S12 没有调用方能展示这条消息；print 到 stdout 会污染以后 RPC 模式的输出（S17 只写协议记录）。代价：程序化调用方看不到警告文本，只能开日志 | `test_model_switch_is_restored_from_the_session`（正路径）；负路径靠日志 |
| P-49 | 提示词补丁的计算时机 | `before_agent_start` 扩展钩子里（`_prepareRun`） | `prompt()` 开头（`PromptBuilder.patch_for`） | S12 没有扩展机制，钩子只会有零个订阅者；时机差异不影响结果——补丁都是"本次 run 的第一条消息"。代价：S18 接入扩展时要挪一次调用点 | `test_changed_prompt_is_written_as_a_patch_before_the_user_message` |
| P-50 | `stream` 入口的思考级别 | 上游 Agent 默认 `streamFn = streamSimple`（会做 reasoning → `reasoning_effort` 的翻译） | `Agent` 用 `Models.stream`（永不抛异常的流入口），原先这里会把 `SimpleStreamOptions.reasoning` 悄悄丢掉；S12 起两个入口共用 `_apply_reasoning` | 走 `stream` 的调用方（Agent Loop）设置的思考级别对请求毫无影响，`set_thinking_level` 写的条目就成了摆设——实测发现的缺陷，属于 S04 边界行为的补全，S12 是第一个真实调用方。代价：`stream` 与 `stream_simple` 多共享一段翻译代码 | `test_stream_translates_reasoning_for_simple_options`、`test_stream_drops_reasoning_effort_for_models_without_it`、`test_thinking_level_switch_is_clamped_and_recorded` |

### S14 重试与溢出恢复

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-51 | 自动重试的默认值 | `settings.retry` 默认开启（`maxRetries=3`、`baseDelayMs=2000`），由 SettingsManager 提供 | 库层 `AgentSession` 保持 `retry_policy=None`；CLI 装配默认传入同数值的 `RetryPolicy`，`[retry]` 配置与 `--no-retry` / `--max-retries` 可覆盖（S28 已接通） | 库层的隐式退避会让不知情的编程调用方与离线测试白等几秒，产品层必须有默认值。代价：两种入口的默认行为不同，要在文档里写清 | `test_default_session_does_not_retry`、`test_default_wiring_retries_twice_and_succeeds` |
| P-52 | 退避等待的取消方式 | `AbortSignal` 事件式唤醒：`sleep()` 挂 abort 监听，取消即刻打断 | `CancelToken` 是纯标志位（`braid_ai.cancel` 的设计取舍），退避按 50ms 间隔轮询取消标志 | 给令牌加回调/事件是内核级改动，S14 不该为退避单独扩内核 API；轮询的代价上限是一个间隔（对秒级退避可忽略）。语义一致：退避中取消同样归一化成 `aborted` | `test_cancel_during_backoff_normalizes_to_aborted`、`test_abort_during_backoff_cancels_the_retry` |
| P-53 | 溢出恢复的执行者 | `AgentSession._checkCompaction` 内建自动压缩（`prepareCompaction` + `compact()`） | 检测与编排同构，"执行压缩"抽成注入的 `overflow_recovery` 钩子；真实压缩在 S15 接入 | S14 只交付恢复的骨架：识别（错误文本/静默/截断）、一次性预算、省略失败尝试、续跑。钩子让 S14 可以离线测试全部编排分支。代价：S15 之前没有真正能缩小上下文的实现 | `test_explicit_overflow_triggers_hook_and_retry`、`test_overflow_recovery_failure_keeps_the_error` |
| P-54 | 恢复耗尽的事件 | 发 `compaction_end`（reason=overflow，result 缺省）+ `session_compact_failed` 扩展事件 | 静默返回（不重试、保留原始错误）；`compaction_end`/`session_compact_failed` 属于 S15 的事件面 | 会话还没有压缩事件类型，先引入会迫使 S15 重定义形状。代价：恢复失败的 UI 提示要等 S15；错误本身仍通过 `agent_end`/`agent_settled` 可见 | `test_overflow_recovery_is_only_attempted_once` |
| P-55 | 发送前的压缩检查 | `_prepareRun` 先对上一条助手消息跑 `_checkCompaction`（阈值 + 溢出），`prepareRequest` 里还有一道阈值检查 | 不做：溢出恢复只挂在 run 结束后，阈值压缩整体属 S15 | 发送前检查的主要价值是阈值压缩（长会话的下一次请求前先压缩），溢出恢复的主路径（run 结束后的错误消息）已覆盖。代价：上一次 run 以溢出错误结束后直接发新 prompt，不会先恢复——错误仍会原样发生一次，S15 补上 | 范围差异，无负路径测试 |

### S15 压缩

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-56 | 请求上下文的注入点 | `_installAgentRequestProjection` 覆盖 `agent.prepareRequest`（每次请求都从会话投影取上下文）+ `_compactBeforeNextAssistantResponse` 挂在 `prepareNextTurnWithContext`（回合间阈值检查），两个钩子无条件安装 | 融合进循环已有的 `transform_context`：提供 `compaction_settings` 时安装"投影 + 阈值检查"包装（串联调用方已有的变换）；未提供时不安装，请求上下文仍来自循环快照 | Python 循环没有 prepareRequest/prepareNextTurn（AgentLoopConfig 自 S05 注明它们服务于 S15）；`transform_context` 的语义（每次请求前调用、返回值即请求消息）恰好覆盖两者，一个钩子免去给内核加两个签名。代价：未启用压缩的会话，请求上下文来自循环快照而非投影——行为变更被限定在启用压缩的会话里，S14 及更早调用方零影响 | `test_threshold_compaction_runs_after_a_run`（第二轮请求前压缩生效）、`tests/test_import_boundary.py`（S14 行为不变的回归由既有测试覆盖） |
| P-57 | 摘要请求的缓存与路由 | `completeSummarization` 强制 `cacheRetention: "none"`（一次性请求不写 prompt cache）并带 `sessionId` 路由 | 不建模：`StreamOptions` 没有缓存保留字段，摘要请求用独立构造的上下文（系统提示词 + 单条用户消息） | 缓存模拟属 S14 的可选能力（P-10），faux 与目标端点都不消费它；"摘要与主对话无关"的实质由独立上下文承接。代价：接支持缓存的端点时，摘要请求可能写一次缓存（多一笔缓存写费用） | `test_summary_request_carries_conversation_previous_summary_and_focus`（断言独立上下文形状） |
| P-58 | 摘要调用的参数面 | `completeSummarization` / `compact` 收 `env`（云 Provider 临时凭证）与 `_reserveTokens`（保留但未用，#9512） | 不收 `env`；`_reserveTokens` 删除；`max_tokens` 同上游一样不设（用模型输出上限） | 凭证解析在 `Models` 的认证链（显式 `api_key` 参数保留）；没有调用方的参数不该出现在签名里（§2.3-2）。代价：无（目标端点用环境变量凭证） | `test_summary_of_a_tool_calling_response_is_rejected`（签名面回归） |

### S16 交互式 REPL

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-59 | 渲染方式 | 组件树 + `packages/tui` 差分渲染器：alt screen、光标上移重画、主题、鼠标、图片协议 | **只追加**的行式渲染；唯一的"原地更新"是工具聚合状态行（`\r` + `\x1b[K`），且只在 TTY 下启用 | PLAN S16 的非目标写明"不做全屏 TUI"。差分渲染要维护"每个组件占几行"，一旦估算错就整屏错位；行式渲染在管道、日志、CI 里同样可读（非 TTY 时连控制字符都不写）。代价：长输出会把提问行顶出屏幕；没有滚动区、主题、鼠标；终端中途改宽度不重排（见 P-63） | `test_snapshot_text_and_tool_at_eighty_columns`、`test_live_mode_overwrites_the_status_line`、`tests/cli/test_repl.py::test_piped_stdin_drives_turns_and_exits_cleanly`（断言非 TTY 输出无 `\x1b`/`\r`） |
| P-60 | 命令集合与交互形态 | 40+ 条命令：`/settings`、`/login`、`/tree`、`/fork`、`/share`、`/bug`… 多数打开可选列表/弹窗 | 6 条命令：`/help`、`/model`、`/compact`、`/resume`、`/clear`、`/quit`（含 `/h`、`/?`、`/q`、`/exit`、`/new` 别名）；全部是"打印清单 + 命令行传参" | 选择器 UI 要光标导航与重画，属 S20；命令的参数语义（`/model provider/id`、`/resume 路径`）本身是会话操作，不依赖列表也能用脚本驱动。代价：切换模型/会话要手打标识符；没有 OAuth 登录、树导航、分享、bug 上报 | `packages/braid-coding-agent/tests/repl/test_commands.py`（别名/参数/错误）、`test_repl_loop.py::test_model_command_lists_catalog_and_reports_unknown` |
| P-61 | bash 模式与附件 | 行首 `!cmd` / `!!cmd` 直接执行 shell，产物作为 `BashExecutionMessage` 进转录；支持剪贴板图片粘贴 | 都没有：shell 只能通过模型的 `bash` 工具执行（需要模型决定）；没有图片粘贴 | `BashExecutionMessage` 是 S12 的 `convert_to_llm` 里唯一还空着的角色，它需要"用户命令也进上下文"的语义设计，属另一条切片；图片粘贴要图片解码与缩放（S10 只做了占位文本，见 P-41）。代价：想跑一条命令得先问模型，或者另开终端 | `test_help_lists_every_command_and_never_reaches_the_model`（命令表就是全部入口） |
| P-62 | Ctrl+C 语义与退出码 | 三级：流式中 Ctrl+C 中止（并清空队列、可编辑）、空闲时退出、第二次 Ctrl+C 强退；`/quit` 与 Ctrl+D 同样退出 | 两级：运行中取消当前 run（REPL 继续）、空闲时退出。退出码：空闲 Ctrl+C 走 `prompt_toolkit` 的 `KeyboardInterrupt` → 0；非 TTY 下信号在提示符之外到达 → 130 | "取消当前动作"与"离开"必须分开，否则用户按一次 Ctrl+C 就丢掉会话；第三级（强退）在行式渲染下没有可卡住的界面，YAGNI。代价：运行中连按两次 Ctrl+C 不会强退，第二次仍只是取消；排队消息不会被还原到输入行（上游 `restoreQueuedMessagesToEditor`） | `test_interrupt.py`（状态机，含嵌套与不平衡 `end`）、`test_repl_loop.py::test_interrupt_during_a_run_cancels_it_and_keeps_the_repl_alive` |
| P-63 | 折行宽度的来源 | 每次渲染读终端宽度，`resize` 事件触发重排 | 启动时算一次（TTY 取真实列数并夹到 40–120，非 TTY 固定 80） | 重排要求"记住每行来自哪段文本"，属于差分渲染的配套能力；行式输出一旦写出就无法回收。代价：会话中途改窗口宽度，后续行仍按旧宽度折；40 列下限在极窄终端里会溢出 | `test_display_width_counts_columns_not_characters`、`tests/cli/test_repl.py`（非 TTY 固定 80） |

### S17 RPC 模式

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-64 | RPC 命令集合 | 30+ 条：`bash`/`abort_bash`、`export_html`、`switch_session`、`fork`/`clone`/`get_tree`/`get_entries`/`get_fork_messages`、`cycle_model`、`get_available_models`、`cycle_thinking_level`、`set_steering_mode`/`set_follow_up_mode`、`set_auto_compaction`/`set_auto_retry`/`abort_retry`、`set_session_name`、`get_commands`、`clear_queue` 等 | 13 条：S17 的 10 条，加上 S38 的 `undo`、`redo`、`get_diff`（上游没有检查点，这三条是本仓库新增，没有对照项） | PLAN S17 的交付物清单是前 10 条（"命令子集（先 10 个）"），S38 按检查点的需要补了三条。其余命令各有前置条件：`bash` 要 BashExecutionMessage（P-61）、`get_commands` 要扩展/模板/技能（S18）、`export_html` 要 HTML 导出（不移植）、树导航与 `switch_session` 要 runtime host 的多会话管理。代价：客户端无法通过 RPC 读树、切会话文件、跑 shell；这些能力要么等后续切片，要么由客户端自己发起新进程 | `packages/braid-coding-agent/tests/modes/test_rpc.py`（命令各有用例）、`tests/cli/test_rpc_mode.py::test_bad_json_and_unknown_commands_do_not_kill_the_process`（未知命令回 `Unknown command: X`）、`tests/cli/test_rpc_checkpoints.py`（三条检查点命令） |
| P-65 | 扩展 UI 子协议 | `extension_ui_request` / `extension_ui_response` 八种方法（select/confirm/input/editor/notify/setStatus/setWidget/setTitle/set_editor_text），外加 `extension_error` 事件 | 都没有：协议里只有命令、响应、会话事件三类记录 | 没有扩展机制就没有 UI 请求的生产者（S18）。写出"永远不会有实例的记录类型"只会让客户端实现空的处理分支。代价：S18 做出扩展机制后要补这一族记录，且 `get_commands` 也要一起补 | `test_unknown_command_and_malformed_json_keep_the_loop_alive`（这里没有 `extension_ui_request` 分支可走） |
| P-66 | 关闭与信号 | 注册 SIGTERM/SIGHUP：杀掉 detach 的子进程、`dispose` 运行时、flush stdout，退出码 143/129；stdin `end` 也走同一条 `shutdown()` | 三条路径共用 `shutdown_session()`：stdin EOF（退出码 0）、SIGTERM（143）、SIGHUP（129）。没有"杀 detach 子进程"这一步 | 杀掉 detach 子进程是 bash 工具的配套能力，本仓库的 `bash` 没有后台模式（P-64）；其余行为与上游一致。实现位置与退出方式的差异见 P-131 | `tests/cli/test_rpc_mode.py`（关 stdin 断言退出码 0）、`tests/cli/test_signal_shutdown.py`（143 / 129） |
| P-67 | `prompt` 响应的发出位置 | 响应由 `AgentSession.prompt` 的 `preflightResult` 回调发出，因此能区分 `handled`（扩展命令/输入处理器消费）与 `started`；拒绝发生在回调之前时不发响应 | 响应由 RPC 层在**自己的**预检之后发出（已释放 / 正在压缩 / 正在流式都在这里判），`disposition` 只有 `started` 与 `queued` 两种 | 没有扩展就没有 `handled` 这条路（P-65）；把预检放在 RPC 层让 `handle()` 保持"输入即输出"的形状，不必为一条命令引入回调。代价：预检与 `AgentSession.prompt` 内部的检查重复了一次（两处都判 `is_streaming`），且 `handled` 这个值永远不会出现 | `test_prompt_responds_before_the_run_it_started`、`test_prompt_while_streaming_requires_a_streaming_behavior` |

### S18 扩展机制

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-68 | 事件集合 | 40+ 事件：provider 请求头/请求体/响应/流事件、UI 提示、资源发现、树导航、模型选择、消息生命周期、工具执行、可行动边界等 | 7 个：`before_agent_start`、`context`、`before_tool_call`、`after_tool_call`、`session_before_compact`、`agent_end`、`session_shutdown` | PLAN S18 的 Hook 子集就是这 7 个。其余事件各自依赖本仓库没有的层（provider 请求体在 braid-ai 里没有暴露点、TUI 未做、资源装载未做）。代价：改请求头、注入资源、画终端组件的扩展写不了 | `packages/braid-coding-agent/tests/extensions/test_api.py`（订阅/注册面）、`test_hooks.py`（7 个事件的分发语义各有用例） |
| P-69 | 提示词改动方式 | `systemPromptOptions` 可变对象 + 返回 `systemPrompt` 字符串整段替换（`forceSystemPrompt`）；转录记录结构化 sections，只有 Provider 文本被替换 | 只有逐节补丁（`BeforeAgentStartPatch.sections`：写字符串替换该节、写 `None` 删除），并入 S11 的既有差分 | 本仓库的提示词契约是"转录与请求同构"（S11 的分节补丁模型）；整段替换会造出一条"转录里没有、请求里有"的提示词。代价：需要在单次请求里整体换提示词的扩展做不了，只能逐节换 | `test_hooks.py::test_later_extension_wins_on_the_same_prompt_section`（补丁进转录且进请求）、`test_session.py::test_extension_prompt_section_reaches_the_request` |
| P-70 | `tool_call` 处理器失败的处理 | 异常**穿透** runner 到会话层（`agent-session.ts:675` 重抛），由 `_beforeToolCall` 转成失败结果；无 `extension_error` 记录 | runner 内就地收口：发一条 `extension_error`，并返回 `BeforeToolCallResult(block=True, reason=...)` | 语义相同（工具不执行、模型看到原因），但异常不跨包边界，失败同时进事件流与日志——"错误隔离不等于静默"要求两条都留。代价：与上游的错误路径形状不同，对照源码时会多一步 | `test_hooks.py::test_before_tool_call_handler_failure_blocks_the_call`（工具未执行 + 断言 `extension_errors[0].event == "before_tool_call"`） |
| P-71 | 装载期失败 | 记入 `LoadExtensionsResult.errors`，继续装载其余扩展；失败的扩展不进运行时 | `load()` / `load_module()` 直接抛 `ExtensionLoadError`，CLI 转成退出码 1 | "配置里有一个跑不起来的扩展"没有合理的降级形态：带着半个扩展运行会让用户以为能力已生效（fast-fail）。代价：一个坏文件会挡住其余扩展；想绕过的用户得先修文件 | `test_api.py::test_load_failures_are_immediate`、CLI 实测 `--extension /nope/missing.py` → `braid: 扩展文件不存在`，退出码 1 |
| P-72 | 命令重名 | `resolveRegisteredCommands`（`runner.ts:814`）生成 `name:2` 这样的消歧调用名，两个都可用 | 先到先得；后来者记一条 `extension_error`（`register_command` 事件），不可用 | 少一层"命令名与调用名不同"的间接。代价：重名时用户看不到第二个扩展的命令 | `test_api.py::test_same_tool_name_across_extensions_keeps_the_first_and_reports`（工具与命令同一规则，各有断言） |
| P-73 | `context` 的两相 | `context`（只见对话）+ `context_with_system`（接管整条转录，首条系统消息丢失会记错误） | 只有 `context` 一相；系统消息由内核保管（`_restore_system_messages`），处理器丢不掉提示词 | `context_with_system` 服务于"请求级重写整条转录"的扩展（如把完整历史换形态发送），当前没有这样的扩展，写出来无人验证。代价：这类扩展将来必须补第二相 | `test_hooks.py::test_context_handler_cannot_drop_the_prompt`（剪掉对话后提示词仍在）；020 §4.2 反向实验确认删掉还原逻辑后提示词为空 |
| P-74 | 扩展 UI / `get_commands` / RPC `extension_ui_request` | 扩展可注册渲染器、`ctx.ui` 有对话框族；RPC 有 `get_commands` 与扩展 UI 子协议 | 扩展命令只接进 REPL（解析表 + `/help` + 冲突提示）；RPC 的 `get_commands` 与 UI 子协议仍未做 | 命令的消费面先选 REPL（S16 已有命令框架），RPC 命令集合见 P-64；UI 对话框族依赖未做的 TUI。代价：RPC 客户端看不到扩展命令，扩展也不能弹框 | `test_repl_loop.py` 既有命令用例 + `test_api.py::test_register_command_validates_name_and_rejects_duplicates`；`json_mode.session_event_to_wire` 新增 `extension_error` 分支 |
| P-75 | 请求取消的事件监听 | `AbortSignal.addEventListener("abort")` 被动感知取消，取消即时生效 | `CancelToken` 无回调，每个带令牌的请求挂 20ms 间隔的轮询观察任务，置位后走与超时相同的取消路径 | Harness 的取消语义是"取消是数据"（S08），`CancelToken` 全仓库统一；为 MCP 单独引入事件机制会多一条取消路径。代价：取消延迟最高 20ms、每请求多一个任务 | `test_client.py::TestTimeoutAndCancel::test_abort_cancels_request_and_notifies_server`（服务端收到 `notifications/cancelled` 且 reason 透传） |
| P-76 | 错误监听器的异常防护 | `emitError` 直接调用监听器，监听器抛错会顺着调用栈传播 | 每个监听器调用包 try/except，异常记日志（`logger.exception`）后继续 | 一次监听器抛错会杀死 stdio 的读取任务，连接无声卡死；asyncio 后台任务里没有同步传播的出口。代价：与上游"监听器异常立即抛给调用方"的行为不同 | `test_client.py` 全部用例在挂了 `on_error` 收集器的情况下运行，连接生命周期不受影响 |
| P-77 | 服务端请求处理器的签名 | `(params, { signal }) => unknown \| Promise<unknown>`，同步与 Promise 混合可接受 | `(params, RequestContext) -> Awaitable[JsonValue \| None]`，必须 async，返回 `None` 按 `{}` 回 | 统一 async 少一条隐式分派路径，与仓库其余回调（工具 `execute`、监听器）的形态一致。代价：写同步小处理器要多两个键击 | `test_client.py::TestServerRequestsAndNotifications::test_answers_roots_list_and_dispatches_notifications`（内建 roots/list 异步应答） |

### S20 TUI（方案 A：最小差分渲染器；PLAN §2.4 允许该层全部不同）

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-78 | 字符宽度测量 | `Intl.Segmenter`（grapheme 聚类）+ RGI emoji 正则 + spacing-mark 例外表（`utils.ts`） | 按 codepoint 测宽：组合附标（Mn/Me）与格式字符（Cf）0 列、ZWJ emoji 序列折叠 2 列、区域指示符保守 2 列、East Asian W/F 2 列 | Python 标准库没有 grapheme 分段器，自建 ICU 级聚类会引入一个不可验证的大表；codepoint 模型对中文/emoji/ANSI 场景与上游一致（有测试钉住）。代价：泰文/天城文等"附标占格"复杂序列宽度可能有 ±1 偏差 | `test_layout.py::test_visible_width_wide_chars/emoji/zero_width` |
| P-79 | 超宽行的处理 | 写 crash log 后 `throw`，渲染器 `stop()`（`tui-main-screen.ts:517-544`） | 归一化阶段防御性截断 + `logger.warning` | 渲染器崩溃会把终端留在 raw 状态、差分历史作废，且组件违反契约是"可恢复的数据问题"不是"不可恢复的程序错误"。代价：契约违规从 fail-loud 变成 fail-soft，调试时要靠日志 | `test_renderer.py::test_oversized_line_is_clipped_not_crashed` |
| P-80 | Loader 动画驱动 | 组件内 `setInterval` 自转，UI 类提供节流渲染 | `advance()` 由调用方驱动，渲染器是纯"帧进字节出"的同步函数 | 渲染库不拥有定时器——帧率归交互层（事件循环/测试），确定性与可测试性优先（62 项离线测试全部毫秒级）。代价：接入 S16 REPL 时要在事件循环里自己排 `call_later` | `test_components.py::test_loader_advances_frames_and_wraps` |
| P-81 | Input 的编辑能力 | kill-ring、undo 栈、bracketed paste、词导航、多行 Editor（合计 ~1.4k 行） | 插入/退格/前向删除/左右/Home/End/回车提交/转义，光标用 APC marker 定位硬件光标 | PLAN S20 交付物只要求 Input 存在并演示光标机制；编辑增强属 S16 REPL 的行编辑器（`prompt` 读行）与未来 Editor 移植。代价：没有 Ctrl+U/Ctrl+W/多行输入 | `test_components.py::test_input_*`（键位、滚动、占位符、marker） |
| P-82 | ScrollView 的滚动条与视口协商 | 滚动条（hidden/auto/always + 瞬态隐藏）、overscroll 链、鼠标滚轮、视口高度由布局引擎（`layout.ts`）计算注入 | 视口高度是构造参数（`update_layout` 保留给 resize），无滚动条/鼠标；render 恒定输出 viewport_height 行 | 没有布局引擎就没有"视口高度的计算方"——固定高度让"恒定行数 → 滚动走纯行 diff"成为可测试的契约。代价：没有自适应高度的滚动容器 | `test_renderer.py::test_scrollview_scroll_does_not_full_redraw`、`test_components.py::test_scrollview_*` |

### S22 CLI 项目上下文

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-83 | 禁用上下文文件的参数名 | `--no-context-files`、`-nc` | 同名，并额外接受 `--no-project-context` | 缺陷计划用的是后一个名字，参数面以上游为准。三个写法指向同一个布尔值，帮助文本写在同一行，读者不会以为有第二层语义。代价：别名多一个要维护的词 | `test_disable_flags_remove_the_section`（三个参数各跑一次） |
| P-84 | 全局配置目录 | `getAgentDir()`：认 `BRAID_AGENT_DIR`（`config.ts:604-611`），否则 `~/.braid` | 同名环境变量，缺省 `~/.braid`（S26 补上） | 会话、REPL 历史、`AGENTS.md`、`mcp.json` 与 `config.toml` 都以这个目录为根，认环境变量才能把整套全局状态搬进容器或临时目录，而改 `HOME` 会连带影响别的工具。代价：家里设过这个变量的开发者，CI 与本地看到的是两份不同的全局配置 | `tests/cli/test_model_catalog.py::test_global_config_dir_env_var_moves_the_catalog`、`tests/cli/test_project_context.py`（把 `HOME` 指到临时目录） |
| P-85 | 上下文文件的读取时机 | `AgentSession.reload()` 重建资源加载器，运行中可重读 `AGENTS.md`（`agent-session.ts:3720-3759`） | 装配时读一次，`/clear` 与 `new_session` 复用同一份 | 本仓库没有设置管理器与扩展资源面，reload 只能重建一半（提示词变了、工具与扩展不会）。代价：改完 `AGENTS.md` 要重启进程 | `test_resume_patches_project_context_in`（说明补丁只在"上一版没有这一节"时产生） |
| P-86 | 追加提示词读文件失败 | 打一条黄色警告，退回原字符串（`resource-loader.ts:194-209`） | `CliError`，退出码 1 | 提示词被静默换成一段文件名，用户看到的是模型行为莫名变化，没有任何入口能查到。fast-fail 的代价是一个写错路径的选项会让进程起不来 | `test_unreadable_append_prompt_file_is_a_cli_error` |
| P-87 | 整段替换提示词的参数 | `--system-prompt`：文本或文件，整块替换 | 未提供，只有 `--append-system-prompt` | 上游这条会连工具清单一并丢掉，本仓库的 `custom_prompt` 只替换 `preamble`（P-43），把 CLI 参数接上去会让"参数名相同、效果不同"更难解释。代价：想整段接管提示词的用户只能用追加 | `test_help_lists_the_new_flags`（参数面就是这两个） |

### S23 输出预算

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-88 | 请求体的输出预算 | 只在调用方给了 `maxTokens` 时写入该字段（`api/openai-completions.ts:827-834`）；没人给就不发，由服务端用自己的默认值 | 没给时用模型目录的 `max_tokens` 填进请求体（`braid_ai/providers/openai_compat.py:688-692`） | 目录里的数字是端点能力的声明，也是本仓库唯一记录"这个模型最多写多少"的地方；各家服务端默认值从 4096 到"等同上下文窗口"都有，不写就等回答长度随厂商漂移。代价：服务端默认更省 token 的端点上，我们的请求预算更大 | `test_output_budget_defaults_to_the_model_catalog` |
| P-89 | 输出预算的 CLI 参数 | 没有 `--max-tokens`：`maxTokens` 只能从配置或 SDK 参数进入（`core/model-config.ts:62-63` 是模型级字段） | `--max-tokens N`，正整数，覆盖目录值 | 没有它，用户能控制输出长度的唯一方式是改代码或改目录；实测、演示与"只想看一段短回答"的日常使用都需要这个旋钮。代价：参数面多一个名字，将来接入 S26 的配置项时要定优先级（命令行优先） | `tests/cli/test_max_tokens.py`（6 条进程级用例） |
| P-90 | 截断的判定 | `isRecoverableLength(assistantMessage, messageModel.maxTokens)`（`core/agent-session.ts:3069`），与调用方预算无关 | 调用方显式给了输出预算时不做截断续跑 | 上游没有"调用方压低预算"这条路径，不需要区分；这里有了 `--max-tokens` 之后，停在预算上就是预期结果——压缩改不了调用方定下的数字，重试只会再截一次并报一句"恢复失败"。代价：端点侧真的截断而调用方又压低了预算时，不会自动续跑 | `test_explicit_output_budget_is_not_a_truncation`、`test_explicit_output_budget_skips_truncation_recovery` |

### S24 长任务护栏与完成证据

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-91 | 循环是否设上界 | 没有：`runLoop` 是 `while (true)`，出口全由语义事件决定（`agent/src/agent-loop.ts:188-329`） | `AgentLoopConfig.max_turns` / `max_requests_per_run`，默认 200/200，`None` 表示不设上界 | 无人监督的循环可以无限请求；上游把这个责任留给使用者，而本仓库的 CLI 是面向人的产品，默认必须有一个上界。代价：真的需要 300 回合的任务会在第 200 回合被叫停，得到一条写明原因的失败消息后需要重发 | `test_turn_limit_stops_before_the_extra_request`、`test_request_budget_is_a_separate_counter`、`tests/cli/test_loop_guard.py` |
| P-92 | 连续相同工具调用 | 没有检测 | 同一 `tool_name + 排序后 arguments` 连续第 3 次不执行，返回带前两次摘要的 `is_error` 结果；steering 到达即重置 | 模型陷入"同一调用反复发"时，工具结果永远是 `is_error` 也拦不住它；OpenHands 的 Stuck Detector 用同样的判据（同名同内容，忽略 id）。代价：轮询式用法（反复 `tail` 同一日志）会被误拦一次 | `test_third_identical_call_is_blocked_with_the_earlier_results`、`test_argument_key_order_does_not_make_a_new_call`、`test_steering_resets_the_repeat_counter` |
| P-93 | 护栏的可见性 | 没有对应事件 | `loop_guard_triggered`（`guard` / `limit` / `used` / `toolName` / `repeats`），JSON、RPC、REPL 都呈现 | 只返回一句 "loop detected" 的护栏既不能调参也不能判断该不该重试；Claude Code 用 `error_max_turns` 表达同一立场。代价：事件协议多一个成员，所有 `match` 必须处理它 | `test_turn_limit_ends_the_process_with_a_readable_error`（wire 字段）、`test_guard_event_is_a_warning_line`（终端文案） |
| P-94 | 完成证据 | 没有；Stop hook 是扩展点，产品不带"先跑测试再收尾"的策略 | 会话层记录 `write`/`edit` 的成功改动与看起来像检查的 `bash` 命令；有改动无验证时追问一次，并在 `completion_evidence` 事件里标记 `unverified` | 比 OpenHands 的 goal judge 便宜（不额外调用模型），代价是判据只到"有没有跑过检查"，证明不了"检查是否覆盖了改动"。详见 `docs/learning/026` §3.4 的四级对照 | `test_write_then_claiming_tests_passed_triggers_one_reminder`、`test_verification_command_suppresses_the_reminder`、`tests/cli/test_loop_guard.py::test_unverified_write_is_marked_on_stderr_and_in_the_stream` |
| P-95 | 追问次数 | Stop hook 可连续阻断，8 次后强制放行（`CLAUDE_CODE_STOP_HOOK_BLOCK_CAP`） | 一次，`reminder_sent` 记录在本次 run 上 | 提醒的价值在第一次；第二次开始是会话在与模型对峙，成本由用户承担。代价：模型第一次敷衍、第二次才认真时，会话不会追问第二次 | `test_second_refusal_does_not_produce_a_second_reminder` |

### S25 MCP 接入产品

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-97 | 工具暴露级别 | 四级 `exposure`（`codemode` / `deferred` / `direct` / `hidden`），撤下的工具以 `hidden` 重新注册（`index.ts:456-462`） | 只有"直接声明给模型"；撤下的工具用新增的 `ExtensionAPI.unregister_tool` 真正移除 | 本仓库没有 codemode 与工具搜索，四个级别里三个没有语义。移除比 `hidden` 更彻底：循环下一次请求就会按声明差异告诉模型"这个工具没了"。代价：`exposure` / `toolExposure` 两个配置键被忽略 | `test_list_changed_refreshes_the_registered_tools` |
| P-98 | 项目配置的覆盖语义 | 项目条目只写 `enabled` / `exposure` / `toolExposure` 时按键覆盖同名全局条目，其余字段沿用全局（`config.ts:73-77`） | 同名条目**整体替换**；`{"enabled": false}` 是唯一允许不写 `command`/`url` 的条目，用来关掉一台全局服务器 | 覆盖语义的价值在"项目里关掉一台全局服务器"：这一种写法按条目处理，其余字段沿用全局会让"为什么我的 args 没了"变成常见困惑。代价：项目里想改一个参数要抄完整条目 | `test_project_entry_replaces_global_entry`、`test_enabled_false_skips_without_error` |
| P-99 | 服务端 instructions | 握手拿到的 `instructions` 进 `mcp_servers` 提示词节，作为该服务器工具的集体说明（`index.ts:390-397`） | 读进 `McpServerConnection.instructions`，不进提示词 | 提示词分节是全局的（`build_system_prompt_sections`），加一节要同时决定预算、缓存前缀与压缩处理；本切片只保证工具本身可用。代价：模型看不到服务端写的"这批工具怎么配合使用" | `test_connect_lists_tools_and_records_status`（断言存下来了） |
| P-100 | 工具结果的长度上限 | 文本超 20KB 掐中间、落盘全文并给出路径，二进制资源落盘（`tools.ts:200-260`） | 原样进转录 | MCP 结果没有借用 `bash` 的截断与落盘（S10 的 `truncate` 只服务内建工具），硬接上去要先决定二进制资源存哪、由谁清。S32 已把输出目录与保留策略做好（P-101 至 P-104），接线仍在待办。代价：一条超大工具结果会一次性把上下文推过压缩阈值 | `test_result_maps_to_model_content_and_details`（只固定映射本身） |
| P-107 | 外部内容的标注 | 工具结果原样进转录 | 文本结果包进 `<untrusted-content source="mcp:服务器/工具">`，并在提示词里加一条"按数据处理"的规则 | 服务端是外部代码，它写进结果的句子可能被模型当成用户要求。标注不改变内容，只标明来源；代价是每条结果多一行标签与一句警告，且模型仍可能忽略它（真正的边界是信任确认与工具权限） | `test_result_maps_to_model_content_and_details`、`test_builtin_rules_mention_untrusted_content` |

### S32 完整输出的保留策略

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-101 | 输出文件的位置 | 全部落在 `tmpdir()`，文件名 `<prefix>-<随机十六进制><扩展名>`（`utils/output-files.ts:17-34`） | 按会话分目录：落盘会话 `<会话目录>/<会话 id>/outputs/`，内存会话 `<系统临时目录>/braid-session-outputs/<会话 id>/outputs/` | 文件散在临时根下就没有清理范围可言；按会话分区之后，"删哪些"与"这张转录还引用什么"是同一个集合。同一份文件仍叫 `braid-bash-<随机>.log`，权限仍是 `0o600`。代价：`--session` 指向只读目录时 `bash` 落盘会失败（改前写到 `/tmp` 与工作区权限无关） | `test_persisted_session_writes_beside_its_session_file`、`test_memory_session_writes_under_the_temp_root`、`tests/cli/test_tool_outputs.py::test_full_output_lands_in_the_session_output_directory` |
| P-102 | 输出文件的清理时机 | 没有清理 | 会话开始时清扫同级会话里超过 7 天的 `outputs`，空掉的会话目录一起移除；每个会话最多留 20 个文件 | 按时间清是 OpenCode（7 天定时）与 Claude Code（30 天、启动时）的共同选择。缺陷计划的"会话退出时删除未被引用的文件"与同一条的"会话恢复后仍能找到存在的文件"冲突，后一条优先：路径已经进了转录，退出即删会让恢复后的 `read` 静默失败。代价：不跑进程的项目目录不会被清扫，那批文件要等到下次在那里启动 | `test_expired_output_directories_are_swept`、`test_oldest_files_are_dropped_beyond_the_limit`、`tests/cli/test_tool_outputs.py::test_expired_session_outputs_are_swept_on_startup` |
| P-103 | 内存会话的输出目录 | 与落盘会话同样散在 `tmpdir()`，进程退出后留下 | `dispose()` 删除整个会话输出目录（`--keep-tool-output` 时保留） | 没有转录就没有恢复路径，退出后那些文件不再被任何东西引用，留着只是垃圾。落盘会话走相反的处理（P-102），因为它的转录还在。代价：`--no-session` 跑完想回看完整输出的人需要在会话进行中把路径记下来 | `test_memory_session_deletes_its_outputs_on_release`、`tests/cli/test_tool_outputs.py::test_memory_session_removes_its_outputs_when_the_process_exits` |
| P-104 | 保留策略的开关 | 无 | `--keep-tool-output` 同时关掉数量裁剪、启动清扫与退出删除 | "这份输出我要留着"是排查问题时的真实需求，而三处删除分散在三个位置，一个开关必须同时覆盖它们，否则用户会得到一个删了一半的结果。代价：真按这个开关跑久了，磁盘占用回到改前的水平 | `test_keep_disables_pruning_sweeping_and_release`、`test_keep_tool_output_preserves_expired_directories` |

### S26 模型目录

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-105 | 目录文件的形状 | `~/.braid/models.json`：JSON，`{"providers": {<id>: {...}}}`，读入前用 `stripJsonComments` 去掉注释（`core/model-config.ts:168-206`） | `~/.braid/config.toml` 与 `<cwd>/.braid/config.toml`：TOML，`[providers.<id>]` 配 `[[providers.<id>.models]]` | 标准库有 `tomllib`，JSON 要自己处理注释与尾逗号；TOML 的表数组正好表达"一家端点挂一批模型"，不需要额外的层级约定。代价：与上游的 `models.json` 不通用，从 pi 迁过来要转格式 | `test_project_file_adds_a_provider_and_model` |
| P-106 | 同名条目的覆盖粒度 | `models` 条目整条替换，字段级覆盖只由 `modelOverrides` 提供（`model-config.ts:71-87`） | provider 与模型都按字段覆盖，模型按 `id` 对齐 | 一个模型条目有七个字段，整条替换意味着"只想把 `max_tokens` 改小"要把它不记得的五个字段一并抄对，抄错的那个恰好是压缩阈值。代价：想删掉某个内置字段（例如把 `input` 收窄）只能显式重写，没有"置空"语法 | `test_model_entry_overrides_only_the_fields_it_writes`、`test_project_provider_block_overrides_the_global_block` |
| P-107 | 上下文与输出上限的默认值 | `contextWindow` 默认 128000、`maxTokens` 默认 16384（`model-config.ts:59-64`） | 两项都必填，缺了在读配置阶段报错 | 上游有图形界面引导填这两项，本仓库的文件是手写的；默认值会让一个 8K 输出的模型按 16K 发请求、压缩阈值按 128K 算账。一个花用户的钱，一个毁用户的上下文。代价：写一条新模型至少要写四行 | `test_context_window_is_required`、`test_max_tokens_is_required` |
| P-108 | 恢复会话时的模型 | 会话记录里的模型不在目录时用当前模型继续（`agent-session` 的 `restore`） | 会话记录的模型优先于配置默认值；记录里的模型不在目录时直接报错并列出可用项 | 一次静默换模型既换额度也换行为，而用户看到的是"同一个会话，回答风格变了"。fast-fail 的代价：配置删掉某个模型后，旧会话要显式给 `--model` 才能打开 | `test_explicit_model_on_resume_is_recorded_and_reused`、`test_unknown_model_names_the_available_ones` |
| P-109 | 思考档位的声明 | `thinkingLevelMap` 逐档给出厂商侧取值，`null` 表示该档不支持 | `thinking_levels` 只记录哪几档可用，取值与档位同名 | 本仓库的适配器只发 `reasoning_effort`，档位名与厂商取值一一对应，映射表多出来的一层没有读者。代价：某家把 `high` 叫成别的名字（或需要额外的开关字段）时要改适配器 | `test_builtin_catalog_needs_no_config_file`（DeepSeek 四档、OpenAI 六档）、`test_thinking_levels_can_be_declared`、`test_thinking_levels_need_reasoning` |
| P-110 | 配置写坏时的处理 | 返回空目录 + 错误文本，CLI 打一条警告继续跑（`core/model-config.ts:168-199`、`cli/list-models.ts:34-37`） | `ConfigError` 直接退出，退出码 1，消息带文件路径与字段路径 | 空目录的后果是"所有 provider 一起消失"，用户面对的是"未知模型"，看不出"第 12 行写错了"；一次静默降级会把配置错误伪装成用法错误。代价：一个字段拼错就让进程起不来 | `test_unknown_provider_field_is_rejected`、`test_broken_config_stops_before_the_session_file` |

### S34 端点模型清单

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-111 | 刷新的触发时机 | 启动时对配置过的动态 provider 后台刷新，结果写 `ModelsStore`（`models.ts:283-288`） | 只有 `--refresh-models` 联网，启动只读缓存 | 启动延迟不该由供应商的可用性决定，离线测试也不该因为一份缓存去碰网络；显式命令让"什么时候花钱、什么时候联网"由用户决定。代价：目录会随供应商换代而过期，需要手动刷 | `test_cached_models_are_available_without_the_endpoint`、`test_refresh_adds_endpoint_models_and_marks_their_origin` |
| P-112 | 哪些 provider 可被发现 | 所有动态 provider；OpenRouter 这类端点自带元数据 | 配置里 `discover = true` 的端点；内置只有 DeepSeek | OpenAI 的 `/models` 只回 id 清单，靠它补进来的模型只能套用一组共用数字；内置目录保留人为维护的那一份，把发现留给元数据完整的端点。代价：OpenAI 用户要自己打开并给两个兜底值 | `test_builtin_deepseek_is_discoverable_but_openai_is_not`、`test_only_discover_providers_are_contacted` |
| P-113 | 条件请求 | 存 `etag` / `lastModified`，下次带 `If-None-Match`，304 时只更新 `checkedAt`（`models-store.ts:3-15`） | 每次全量拉 `GET /models`，缓存里只记 `fetched_at` | `/models` 响应是几 KB，条件请求要多存两个字段与一条 304 分支，收益只在频繁刷新时成立。代价：每次都走完整响应体 | `test_cache_round_trip_feeds_the_next_start`（缓存里只有 `version` / `fetched_at` / `providers`） |
| P-114 | 手写条目与端点条目的优先级 | 静态目录与动态目录按 provider 合并，静态优先 | 同一个 `provider/id` 以手写为准，端点条目只补新 id | 用户写下的数值是他对端点的判断，一次刷新把它改回去等于让配置失效。代价：端点把某个模型的上下文改大之后，手写的那条不会自动跟上 | `test_configured_values_win_over_the_endpoint` |
| P-115 | 端点不给上下文与输出上限 | 静态目录保证这两项有值，动态目录只覆盖 id | 回落到 provider 的 `discover_context_window` / `discover_max_tokens`；两者都没有就跳过该条并写明原因 | 猜一个上下文长度会让压缩阈值与输出预算同时算错，而"少列一个模型"只是少一个选项。代价：只回 id 清单的端点需要用户先声明两个兜底值 | `test_refresh_uses_provider_fallbacks_for_a_bare_list`、`test_refresh_skips_models_without_metadata` |

### S27 上下文占用与会话状态呈现

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-116 | 状态信息的入口 | `/session` 给详单，常驻 footer 给百分比，RPC 另有 `get_session_stats` 返回 `SessionStats`（`slash-commands.ts:31`、`footer.ts:157-212`、`rpc-mode.ts:593-595`） | REPL 的 `/status` 与 `/context`、TTY 状态行、RPC `get_state` 新增 `usage`/`context`/`cost`/`tools`，既有字段一个不少 | 缺陷计划要求 `/status` 与 `/context` 两个入口，并把四组数据并进 `get_state`。一次查询就能拿到模型、上下文与账单。代价：按上游 `get_session_stats` 解析的客户端要改写 | `test_status_and_context_are_registered_commands`、`test_get_state_fields_are_type_stable_and_accumulate` |
| P-117 | 压缩阈值与剩余空间 | footer 只显示 `xx.x%/window (auto)`，没有剩余 token 数值（`footer.ts:200-204`） | `/context` 给出预留、触发线与剩余 token；`context.threshold`/`remainingTokens` 进 wire | 触发线是 `window - reserve`，预留可能占窗口三成；只给窗口百分比会高估可用空间。代价：多两个数字要向用户解释 | `test_60k_context_shows_the_threshold_and_the_remaining_space`、`test_disabled_compaction_has_no_threshold_or_remaining_space` |
| P-118 | 压缩后没有新的助手 usage | `getContextUsage()` 返回 `tokens: null, percent: null`，界面显示 `?`（`agent-session.ts:4329`） | `estimate_projected_context_tokens()` 退回纯字符估算，始终给数值 | 压缩触发与状态查询共用同一份投影估算，两处不分开就不会分叉。代价：压缩刚结束时的字符估算偏高 | `test_60k_context_reports_the_threshold_and_the_remaining_space`、`test_status_wire_parts_have_stable_types` |
| P-119 | 接近上限的提示 | 没有专门事件，只有 footer 的 70/90 颜色分级（`footer.ts:205-211`） | 新增 `context_warning` 事件，剩余空间占触发线不足 20% 时按状态边沿发一次，进 REPL/JSON/RPC | 事件能进协议，程序化客户端可以据此提示；颜色做不到。代价：20% 是本仓库自定值，与 Claude Code 的 13K buffer、Codex 的 90% 上限都不同 | `test_context_warning_is_printed_when_the_threshold_is_near`、`test_context_warning_fires_once_until_the_state_resets` |
| P-120 | 常驻状态行 | 全屏 TUI 把 `FooterComponent` 钉在固定一行 | 行式 REPL 在 `message_end` 后输出一条已收尾的普通行，非 TTY 整行省略 | 状态行与工具状态行共用屏幕最后一行，原地覆盖会把状态文本并进模型回答。代价：每轮多一行，画面不如全屏 TUI 稳定 | `test_status_line_writes_one_line_on_a_tty`、`test_non_tty_output_has_no_ansi_and_no_status_line` |
| P-121 | 累计用量在事件流里的位置 | 客户端自己累加 `message_end`，`agent_settled` 只有 `aborted` | `agent_settled.usage` 带整段会话累计，与 `get_state.usage` 取同一份快照 | 客户端不必自己累计；恢复出来的历史也计入。代价：每条收尾事件要多算一次条目遍历，事件体积多五个整数 | `test_json_agent_settled_carries_the_cumulative_usage`、`test_agent_settled_carries_the_cumulative_usage`、`test_session_status_live.py::test_json_settled_usage_matches_the_real_message_end_totals` |

### S28 产品装配自动重试

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-122 | 重试设置的存放与生效时机 | `settings.json` 的 `retry` 段由 `SettingsManager` 管理，`setRetryEnabled()` 可在运行中改写；会话每次 `agent_end` 都回读 `getRetrySettings()`（`settings-manager.ts:893-912`、`agent-session.ts:1198-1210`） | `config.toml` 的 `[retry]` 与模型目录共用一份文件，启动时读一次，CLI 合成 `RetryPolicy` 后传给会话 | 本仓库没有设置管理器，也不在会话层回读文件；四个字段在装配点定稿，`merge_cached` / `refresh_catalog` 用 `replace` 保留它。代价：运行中改配置文件不生效，也没有"重新开启"的命令行开关 | `test_two_config_files_merge_field_by_field`、`test_endpoint_refresh_keeps_the_retry_settings` |
| P-123 | RPC 运行时开关 | `set_auto_retry` 与 `abort_retry` 两条命令（`rpc-mode.ts:544-554`），客户端 `setAutoRetry()` 可在会话中途关掉重试或打断退避 | RPC 复用 CLI 装配的策略；两条命令都没有，会话层保留 `abort_retry()` 供编程调用 | S28 的范围是装配；运行时开关要同时改策略对象、事件订阅与 `get_state` 形状，`new_session` 还要把开关带到新会话。代价：长驻客户端不能按任务临时关掉重试 | `test_rpc_prompt_and_new_session_share_the_policy`、`test_abort_during_backoff_cancels_the_retry` |
| P-124 | 退避的两层实现 | 会话层 2s 起、指数、60s 封顶；Provider 层另有 `retryProviderRequest`（0.5s 起、8s 封顶、jitter、解析 `Retry-After`，`provider-retry.ts:24-128`） | 会话层 2s 起、指数、60s 封顶；Provider 不做 HTTP 重试，没有 jitter 与 `Retry-After` 解析 | `braid_ai.retry` 的分类器只看助手消息的错误文本，拿不到响应头；随机 jitter 会让离线 golden 断言不确定。Provider 层保持单次请求，会话层因此是唯一一层重试循环。代价：服务端给出的等待时间不会被采用，多个客户端可能同步重试 | `test_default_base_delay_is_two_seconds`、`test_project_config_controls_budget_and_delay` |
| P-125 | 重试的用户可见性 | 交互式模式用 `RetryStatusIndicator` 显示 `Retrying in Ns · attempt x/y`，Esc 可以打断退避（`interactive-mode.ts:3701-3725`）；JSON 文档定义 `auto_retry_*` 与 `agent_end.willRetry` | `auto_retry_start` / `auto_retry_end` / `willRetry` 进 JSON 与 RPC；行式 REPL 打印"自动重试 1/3（1ms 后）…"与"重试成功（第 2 次）"；没有 Esc 打断退避的绑定 | 事件形状与协议保持一致，程序化客户端不需要改解析器。代价：REPL 里退避期间用户只能用两次 Ctrl+C 退出，无法单独放弃重试 | `test_repl_renders_retry_notices_and_the_final_answer`、`test_agent_end_carries_will_retry_and_retry_events_serialize` |

### S29 edit 的非 UTF-8 文件保护

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-126 | 解码严格度 | `edit.ts:187` 用 `buffer.toString("utf-8")`，非法字节换成 `U+FFFD`；`read.ts:156` 同样宽松 | `edit` 用 `raw.decode(encoding)` 严格解码，失败抛 `EditError`，消息带路径、坏字节、偏移与编码建议 | 宽松解码接持久写入会静默破坏用户文件；`read` 保持宽松，因为只影响展示。代价：非 UTF-8 文件默认拒绝编辑，模型要显式给编码或转换文件 | `test_gbk_file_is_rejected_by_default_and_bytes_are_unchanged`、`test_invalid_utf8_byte_reports_its_offset_and_leaves_file_untouched` |
| P-127 | 编码参数 | `editSchema`（`edit.ts:21-41`）只有 `path` 与 `edits`；读写固定 UTF-8 | 可选 `encoding`（默认 `utf-8`）进 schema 与工具描述，读写同源；`details.encoding` 记录本次取值 | Aider 的 `--encoding` 是同一形状（PR #58）。代价：模型要自己给出编码名，写错由 `LookupError` 转成可操作的错误；不做统计式编码识别 | `test_explicit_gbk_decodes_and_writes_back_as_gbk`、`test_schema_accepts_an_optional_encoding`、`test_unknown_encoding_is_reported_without_writing` |
| P-128 | 二进制判定 | `edit` 无判定；`grep` 交给 `rg`，由 `rg` 遇 NUL 跳过文件 | `edit` 扫全篇 NUL 字节直接拒绝；本仓库 `grep.py` 仍只读前 8KB | `edit` 已经把整篇读进内存且要写回，扫全篇没有额外 I/O；`grep` 遍历时性能要紧。代价：含 NUL 的 UTF-16 文本也被拒绝，需要先转成 UTF-8 | `test_nul_byte_file_is_rejected_as_binary` |
| P-129 | 写回原语 | `fsWriteFile(path, content, "utf-8")` 文本覆盖写（`edit.ts:94`、`:198`） | `FileOperations.write_bytes` 二进制覆盖写；`content.encode(encoding)` 在打开写句柄之前完成 | 文本模式遇到 `UnicodeEncodeError` 会先截断文件，一次失败的编辑会留下空文件。代价：协议多一个方法，所有 `FileOperations` 实现都要同步 | `test_replacement_that_cannot_be_encoded_leaves_file_untouched`、`test_edit_preserves_non_utf8_bytes_through_the_protocol` |

### S30 会话文件的跨进程独占与信号收尾

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-130 | 会话文件并发 | 没有锁：两个 `--session <同一个文件>` 进程各自读、各自维护叶子、各自追加，父链交错 | `<会话文件>.lock` 上的 `flock(LOCK_EX \| LOCK_NB)`；第二个持有者在装配阶段拿到 `SessionLockedError`，退出码 1 | 交错写产生的树不报错、不留日志，恢复时另一条链凭空消失；锁只能在写入之前拦住。代价：并发写同一会话从"静默损坏"变成"直接不能用"，要多进程共享会话的调用方得自己排队。选 `flock` 的理由：会话文件只在本机使用，描述符关闭即释放，没有 `proper-lockfile`（上游保护 `auth.json` 用的那套）那种 mtime 心跳与阈值误判 | `test_second_process_is_refused_and_names_the_holder`、`test_opening_a_session_that_is_already_open_is_refused`、`test_a_killed_holder_does_not_leave_a_stale_lock` |
| P-131 | 信号收尾的实现位置 | 三份实现：`rpc-mode.ts:366-380`、`print-mode.ts:50-66`、`interactive-mode.ts:4383-4410`，各自 `dispose` 之后 `process.exit` | 一个 `modes/lifecycle.py`：`TerminationHandler` 负责信号，`shutdown_session()` 负责收尾，三种模式共用 | 三份实现会分叉（上游 `CHANGELOG` 的 `#3212`、`#5080`、`#5724` 修的都是同一段逻辑）。代价：REPL 与 RPC 在信号路径上不返回退出码，收尾后直接 `os._exit`——两者的输入都阻塞在没有取消句柄的读上，而 RPC 的守护读线程还会让解释器收尾以 `SIGABRT` 结束 | `test_repl_exits_on_sigterm_instead_of_hanging`、`test_sigterm_mid_run_settles_the_session_and_still_reports_settled` |

### S31 终端输出边界

| ID | 层面 | Pi 1.4.0 | ppi | 理由与代价 | 证据 |
|---|---|---|---|---|---|
| P-132 | 并发工具的状态呈现 | 每个工具一个 `ToolExecutionComponent`（`components/tool-execution.ts:31`），各占自己的行区间；差分渲染器按组件重画 | 一行聚合状态：`· 2 个工具运行中：read a.txt、bash ls ⠋`，每个工具结束时擦掉它、写自己的摘要、再为余下的重画 | 行式渲染只有一行能原地改写（P-59）。聚合会丢信息：三个以上同时运行时只列最近两个，先启动的只剩计数。代价：状态行文本会随并发数变化，快照测试必须把这两个标签的截断宽度（28 列）固定住 | `test_second_concurrent_tool_rewrites_the_same_status_line`、`test_first_tool_end_keeps_the_second_on_the_status_line`、`test_status_line_lists_only_the_two_most_recent_tools`、`test_concurrent_tools_stay_silent_outside_a_tty` |
| P-133 | spinner 的节拍归属 | `Loader` 组件自带 `setInterval`（`packages/tui/src/components/loader.ts:13`，80ms），自己请求重绘 | 渲染器暴露 `tick()`，节拍由 REPL 的任务给（`STATUS_TICK_SECONDS = 0.08`，与上游同值）；非 TTY 不起任务 | 渲染器读时钟会让每一帧输出带上"运行了多久"这个不可复现的输入，逐字断言与快照全部失效。代价：动画只在 REPL 里存在，库层调用方要自己推进 | `test_tick_advances_the_spinner_only_while_tools_run`、`test_status_ticker_animates_while_a_tool_runs` |
| P-134 | 多条文本块的行边界 | 每块一个 `Markdown` 组件 + `Spacer(1)`（`assistant-message.ts:114-130`），块之间还有一行空行 | `TextStartEvent` 与 `TextEndEvent` 各调一次 `_finish_text()`：块从新行开始、块结束即行结束，不加空行 | 行式渲染没有布局，块边界只能由"收尾未完成行"显式给出。不加空行是为了与 text 模式的输出形状一致（那里也是每块一行）。代价：连续多个短块看起来比上游紧凑 | `test_each_text_block_starts_on_its_own_line`、`test_text_end_leaves_a_finished_line_for_what_follows`、`test_text_blocks_are_rendered_on_separate_lines` |
| P-135 | text 模式的多条提示 | 全部 `prompt` 跑完之后只输出转录最后一条（`print-mode.ts:139-160`），`pi -p "A" "B"` 的第一条回答不出现 | 每条提示结束立刻输出该轮文本块；退出码取第一条非零 | 用户为每一轮付了钱（延迟与 token），输出就该逐轮出现。代价：中途某轮失败时 stdout 里已经有前面几轮的内容，管道的消费方要按退出码而不是"有无输出"判断成败 | `test_text_mode_prints_every_prompt_answer`、`test_text_mode_keeps_the_first_failure_as_the_exit_code`、`test_live_text_mode_prints_every_prompt_answer` |
| P-136 | 管道读端关闭 | `output-guard.ts` 只处理背压（`ENOBUFS`/`EAGAIN`/`EWOULDBLOCK` 重试），其余写错误 `catch(() => process.exit(1))`：退出码 1、没有提示 | 捕获 `BrokenPipeError` → `silence_broken_pipe()` 把 stdout 指到 `/dev/null` → 退出码 141（`128 + SIGPIPE`） | Python 把 `SIGPIPE` 设成忽略，写失败变成异常；不换描述符的话解释器退出时的刷写会再抛一次，stderr 里出现 `Exception ignored`、退出码被改写成 120（实测）。141 与 143/129 同一套 `128 + signum` 约定，而 Python 文档给的示例码是 1——按 1 报会让"我看完了前几行"与"程序失败"变成同一件事 | `test_closed_pipe_exits_141_without_traceback`、`test_closed_pipe_in_json_mode_fails_before_the_model_runs` |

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
| `thinkingLevelMap` | `Model` | 不建模：没有 map 时 `xhigh`/`max` 一律不可用，钳制落到 `high`（与上游"需要显式声明"的规则一致） |

「保留但未建模」的代价：这些字段在 Python 里没有类型，写代码时拿不到补全和校验。
收益：会话文件的前向兼容不会因为某个 Provider 特有字段而崩，且不需要为不用到的能力
维护类型（PLAN §2.3-2「不引入未使用的抽象」）。

## 3. 本切片未覆盖的范围（不是差异）

| 内容 | 归属 |
|---|---|
| 模型目录的网络刷新与本地持久化（`models-store.ts`） | S04 非目标 / 需要时再补 |
| 凭证地址（`baseUrl`）与凭证派生请求头（GitHub Copilot） | 不移植：目标端点不需要 |
| 重试策略、错误分类 | **已完成（S14）**：`braid_ai.retry`（策略、退避、分类）+ `AgentSession` 接入；Provider 级 HTTP 超时与重试不移植（PLAN S14 非目标） |
| 会话级 prompt cache（`prompt_cache_key`/`session_id`） | 不移植：faux 的缓存模拟需要 session 级缓存保留策略，真实 Provider 的缓存行为由服务端决定；S14 的溢出判定不需要它 |
| 压缩 | **已完成（S15）**：`braid_coding_agent.compaction`（tokens/utils/prepare/summarize）+ `AgentSession`（阈值检查、内建溢出恢复、手动 `compact()`、压缩事件），见 P-56/P-57/P-58 |
| 会话发现（`continueRecent`/`findById`/`list`/`forkFrom`） | S13 / S16 部分完成：`--session PATH` 与 `/resume PATH` 能按路径恢复，**没有**列表/最近会话发现（选择器属 S20） |
| 编码层 `convert_to_llm`（`bashExecution`/`custom`/两类摘要 → LLM 消息） | **已完成（S12）**：`braid_coding_agent.messages.convert_to_llm`；`bashExecution` 仍未实现（没有生产者，见 P-61） |
| `BashExecutionMessage`（`!` 命令产物） | 未做：S16 不做 bash 模式（P-61）。要补则需同时定义"用户命令进上下文"的投影与序列化 |
| Anthropic / Google / Bedrock Provider | T1（可选轨道） |
| Faux 的 `tokensPerSecond` 节流、`deferred` 延迟回取 | 不移植（PLAN §2.6） |
| `AgentMessage` 的具体自定义角色（`bashExecution`/`custom`/…）与声明合并机制 | S18（S12 已提供 `convert_to_llm` 投影；`custom`/两类摘要可进转录与模型上下文） |
| 工具的 `outputSchema` 与 `structuredContent` 校验 | MCP 侧已按原样保留（`CallToolResult.structured_content` 任意 JSON 值，S19）；对工具声明的 `outputSchema` 做结果校验仍无调用方，需要时在 AgentTool 层补 |
| MCP 的 resources / prompts API | S19 非目标（PLAN）；`braid_mcp.transports.base.McpTransport` 已留传输接口，`ServerCapabilities` 保留原始对象，后续补资源 API 不需要改握手 |
| MCP 传输范围（`StreamableHttpTransport` + OAuth 动态客户端注册，P-96） | **已完成（S41）**：`braid_mcp.transports.http` 实现 POST + SSE、`Mcp-Session-Id`、GET 监听流与 DELETE；`braid_mcp.oauth` 实现资源元数据与授权服务器元数据发现、动态客户端注册、授权码 + PKCE(S256)、刷新与 `~/.braid/mcp_oauth.json`（0600）。旧版 HTTP+SSE（2024-11-05 之前的双端点）不实现：当前服务端都按 Streamable HTTP 布置 |
| 网络工具（`webfetch` / `websearch`） | **已完成（S41）**：`braid_coding_agent.network` 新增两个工具、`[web]` 配置与 `[permission.domains]`；`webfetch` 每跳重定向重新校验主机，链路本地地址永远拒绝 |
| `prepareRequest` / `prepareNextTurn` 两个"run 中间换上下文/换模型"的钩子 | **已完成（S15）**：以循环已有的 `transform_context` 融合两个注入点的语义（投影 + 阈值检查），见 P-56；S12 的会话恢复与提示词补丁不需要它们：补丁在 `prompt()` 开头算好、作为普通消息进转录（见 P-49） |
| `agent_settled`、会话级事件 | **已完成（S12）**：`agent_settled` / `queue_update` / `model_changed` / `thinking_level_changed` |
| 会话 entry 的 ISO 8601 时间戳、JSONL 树 | S09 |
| `DeferredHandle` / 延迟结果回取 | 不移植（PLAN §2.6） |
| `read` 的图片解码、缩放与 `ImageContent` 下发 | 可选轨道（S10 只返回占位文本，见 P-41） |
| PowerShell 工具 | 不移植（PLAN S10 非目标）；`ShellOperations` 换 shell 路径即可承载 |
| 远端 `Operations`（SSH / 容器） | 协议已留好，实现等 T2 轨道；当前遍历依赖本地目录 |
| `bash` 注入的 `PI_*` 环境变量 | 未做：S16 没有 bash 模式，`bash` 工具仍以继承环境执行（S10 的行为） |
| 工具分组（`createCodingTools` / `createReadOnlyTools`，对应权限模式） | **已完成（S36 / S51）**：`braid_coding_agent.permissions` 用只读工具白名单实现 read-only / plan 模式，accept-edits / full 按规则判定；没有按分组重建工具对象。S51 增加 `/permission` 命令、`permissions.toml` / `permissions.local.toml` 运行时规则与项目信任；判定改为维度内按具体度、维度间按严重程度，`bash` 命令按 shell 运算符分段 |
| 执行边界（原 README 声明"本项目不内置沙箱"） | **已完成（S37）**：`sandbox/` 新增四档模式（`off` / `network-only` / `workspace-write` / `read-only`）。macOS 用 `sandbox-exec` 生成 SBPL（写限于工作区与临时目录、网络只留代理端口），Linux 用 `bwrap`（`--ro-bind / /` + `--bind` 工作区，`network = "deny"` 时 `--unshare-net`）。网络域名白名单由本地 `EgressProxy` 执行，拒绝记录写进 `bash` 结果的 `sandbox.network_denials`。默认 `off`；显式要求内核沙箱而后端探测失败时进程退出码 1（不静默降级）。MCP 服务器不在沙箱内，首次连接需信任确认（`mcp_trust.json`，指纹为 `command + args + cwd`） |
| git worktree 的上下文文件遮蔽（`findShadowedContextFile`） | 不做：它处理"`git worktree add` 出来的目录重复套用主仓库规则"，需要在提示词组装前解析 `.git` 文件并比对 realpath。当前每个目录只取一份文件、按路径去重，重复的只影响预算不影响正确性 |
| RPC 的树导航、`switch_session`、`bash`、`export_html`、`get_commands`、扩展 UI | **已完成（S38）**：检查点补了 `undo`、`redo`、`get_diff` 三条命令（上游没有对应能力）。树导航要 runtime host 的多会话管理，`bash`/`get_commands` 分别等 P-61 与 S18 |
| TUI 的 alt-screen / 鼠标 / 图片协议 / 主题 / overlay / 完整布局引擎 / 3D 彩蛋 | alt-screen / 主题 / overlay / 布局引擎 / 审批与提问浮层已由 `--tui` 的 prompt_toolkit `Application` 与 Rich 渲染提供；鼠标 / 图片协议 / 3D 彩蛋仍未做。`braid_tui` 保留为独立发布的差分渲染库，CLI 全屏路径不再导入它 |
| TUI 的 `tui-alt-screen`、`autocomplete`、`fuzzy`、`wheel-scroll`、`kill-ring` 等增强模块 | S20 非目标（P-81）；`layout.ts` 布局引擎未移植（P-82），视口高度显式传参 |

## 4. 变更流程

1. 先在这里加一行（或在原行上修订），写清 Pi 行为、ppi 行为、理由、代价。
2. 再写一条能失败的测试固定它，把测试名填进"证据"。
3. 最后改代码。顺序反了就会出现"代码这么写，但没人知道为什么"。
