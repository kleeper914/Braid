# 025 — 输出预算：把"回答多长"交回模型目录

> 对应切片：S23（`plan/2026-10-30-existing-defects.md`）
> 实现：`packages/braid-coding-agent/src/braid_coding_agent/cli.py:66-76,328-337,397-410,441-442,802-803`、
> `packages/braid-agent/src/braid_agent/agent.py:189-196`、
> `packages/braid-coding-agent/src/braid_coding_agent/session/agent_session.py:1247-1257,1395,1752`
> 上游：`pi/packages/ai/src/api/openai-completions.ts:827-834`、
> `ai/src/utils/overflow.ts:184-186`、`coding-agent/src/core/model-config.ts:62-63`、
> `core/model-runtime.ts:740-749`、`core/agent-session.ts:3069`
> 前置阅读：[016](./016-retry-overflow.md)（截断与溢出是两条恢复路径）、
> [017](./017-compaction.md)（压缩改变的是上下文，不是输出预算）

---

## 1. 原项目如何实现

### 1.1 预算来自模型目录，请求体是可选的

一个模型最多写多少 token，在 Pi 里由 `Model.maxTokens` 声明。目录层给了默认值：
配置里没写这个字段时按 16384 处理（`model-config.ts:62-63`，Provider 组装处
`provider-composer.ts:245` 同一个数字）。`Agent` 自己的兜底模型把 `maxTokens` 写成 0
（`agent/src/agent.ts:68`），语义是"没有目录信息"，不是"不许输出"。

请求体里的写入是**条件**的（`openai-completions.ts:827-834`）：

```ts
if (options?.maxTokens) {
  if (compat.maxTokensField === "max_tokens") {
    (params as { max_tokens?: number }).max_tokens = options.maxTokens;
  } else {
    params.max_completion_tokens = options.maxTokens;
  }
}
```

也就是说：没人传 `maxTokens` 时，字段根本不出现在 JSON 里，长度由服务端的默认值决定。
`maxTokens` 从两条路进来：SDK 调用方显式传参，或者配置层把目录值下发给调用方。

虚拟模型（按上下文挑一个真实模型的场景）会额外钳一次（`model-runtime.ts:740-749`）：

```ts
const maxTokens = options?.maxTokens && limit > 0
  ? Math.min(options.maxTokens, limit)
  : options?.maxTokens;
```

钳制的理由是"调用方的预算是按虚拟模型算的，路由到的真实模型可能更小"。

### 1.2 截断判定拿的是同一个上限

一次回答以 `stopReason === "length"` 结束，可能是三种事：模型真的写满了、请求方
把预算压低了、端点或上下文把它截了。Pi 用一个纯函数把它们归成两类
（`ai/src/utils/overflow.ts:184-186`）：

```ts
export function isRecoverableLength(message: AssistantMessage, desiredMaxOutput: number): boolean {
  return message.stopReason === "length" && desiredMaxOutput > 0 && message.usage.output < desiredMaxOutput;
}
```

"低于期望上限却停了"被当成可恢复的截断：上下文里可能挤掉了空间，压缩一次再续跑
也许能写完整。调用点只有一处（`agent-session.ts:3069`），传的是
`messageModel.maxTokens`，也就是模型目录值。

上游之所以能一直传目录值，是因为它没有"调用方压低预算"的产品路径：CLI 参数表里
没有 `--max-tokens`，预算要么来自配置，要么来自编程调用。

### 1.3 预算影响的三条链路

```mermaid
flowchart LR
  A["Model.maxTokens<br/>目录声明"] --> B["调用方 maxTokens<br/>SDK 参数"]
  B --> C{"请求体<br/>max_tokens 字段"}
  C -->|写了| D["端点按 N 截停"]
  C -->|没写| E["服务端默认值"]
  B --> F["isRecoverableLength<br/>desiredMaxOutput"]
  F -->|usage.output < desired| G["压缩 + 续跑一次"]
  F -->|写满或超预算| H["当作终态"]
```

这三条链路是同一个数字的三种用法：发给端点、判断截断、判断要不要再花钱。任何一条
用了不同的值，用户看到的行为就对不上。S23 的缺陷正是"发给端点的是 200，判断截断
的是 8192"。

---

## 2. 本次做了什么

### 2.1 删掉写死的 200，默认交给目录

缺陷版本里 CLI 把 `MAX_OUTPUT_TOKENS = 200` 塞进每个真实端点的 `Agent`。后果在三个
地方可见：text 模式打截断告警并退出码 1；REPL 显示"回答被输出长度上限截断"；工具
调用批次被整批拒绝（`braid_agent/loop.py` 对 `length` 停的批次不执行）。更隐蔽的一条是
1.2 节的判定：200 永远小于目录里的 8192，于是**每次**长回答都被判成"可恢复截断"，
多跑一次压缩摘要请求，然后再截一次，最后报一句"恢复失败"。

现在的装配只做一件事（`cli.py:802-803`）：

```python
# None 表示不设上限：Provider 用模型目录的 max_tokens 填请求体。
stream_options=SimpleStreamOptions(max_tokens=args.max_tokens),
```

`args.max_tokens` 缺省是 `None`，一路传到 `build_chat_completions_request` 的
`options.max_tokens`；那里的回退规则没变（`openai_compat.py:688-692`）：

```python
max_tokens = options.max_tokens if options is not None and options.max_tokens else model.max_tokens
if max_tokens:
    payload[config.max_tokens_field] = max_tokens
```

于是默认值只有一个来源：模型目录。DeepSeek `deepseek-chat` 是 8192，faux 是 16384。
这条"没给就用目录值"的选择与上游不同（上游根本不发这个字段），差异记在 PARITY P-88。

```mermaid
flowchart TD
  A["--max-tokens N"] --> B["CliArgs.max_tokens"]
  N["不给"] --> B
  B --> C["SimpleStreamOptions(max_tokens=...)"]
  C --> D["Agent._stream_options"]
  D --> E["Models.stream_simple<br/>复制选项 + 注入凭证"]
  E --> F["build_chat_completions_request"]
  F -->|"选项有值"| G["请求体 max_tokens = N"]
  F -->|"选项为 None"| H["请求体 max_tokens = model.max_tokens"]
```

### 2.2 `--max-tokens` 的参数面

解析在 `cli.py:329-337`，只有一种合法形态：十进制正整数。

```python
elif arg == "--max-tokens":
    raw = values[i + 1] if i + 1 < len(values) else None
    if raw is None:
        args.error("--max-tokens requires a value")
    elif not raw.isdigit() or int(raw) <= 0:
        args.error(f'--max-tokens requires a positive integer (got "{raw}")')
    else:
        args.max_tokens = int(raw)
        i += 1
```

`0` 不放过，是因为它在 Provider 里等价于"没设"（`if max_tokens:`），静默变成目录值
与用户"我要最短"的意图正好相反。负数、小数、`1_000` 这类写法一并拒绝：这个参数只
有一个读者，就是请求体。

### 2.3 截断判定要区分"预算命中"和"端点截断"

有了显式预算，"停在 length"多了一种合法解释。会话层新增一个判定
（`agent_session.py:1247-1257`）：

```python
def _is_output_truncation(self, message: AssistantMessage, message_model: Model) -> bool:
    if self._agent.stream_options.max_tokens is not None:
        return False
    return is_recoverable_length(message, message_model.max_tokens)
```

两处调用点（`1395` 的内建压缩路径、`1752` 的扩展钩子路径）都换成它。判断放在会话层，
是因为恢复发生在会话内部、回合之间；CLI 只有装配那一刻的信息，管不到后面的每一次判定。

新增的 `Agent.stream_options` 只读属性（`agent.py:189-196`）是这条判定的数据来源。
不另立一个 `AgentSession(max_output_tokens=...)` 参数，是为了让"这一次请求发了多少
预算"只有一个存放点：请求参数本来就是 `Agent` 持有的东西，复制一份到会话上，两处
不一致时没人说得清哪份算数。

```mermaid
sequenceDiagram
  participant C as CLI
  participant A as Agent
  participant S as AgentSession
  participant P as Provider
  C->>A: stream_options.max_tokens = 128
  C->>S: 同一份 Agent
  S->>P: 请求（max_tokens=128）
  P-->>S: stopReason=length, usage.output=120
  S->>A: stream_options.max_tokens
  A-->>S: 128（非 None）
  Note over S: 预算命中，不压缩、不续跑
  S-->>C: 终态：截断的回答
```

### 2.4 faux 脚本多了一种步骤：回显预算

`--max-tokens` 的落点是一个请求参数，不进事件流，离线断言没有观察窗口。faux 脚本
通道（本来就是 testing-only）增加一种步骤（`cli.py:397-410,441-442`）：

```json
{ "echo_max_tokens": true }
```

对应的响应工厂把收到的 `StreamOptions.max_tokens` 写成回答文本 `max_tokens=<值>`。
脚本通道承担这件事，`FauxProvider` 就不必记录每次调用的选项：后者是产品代码里的
状态，只为一个断言存在；前者是测试入口的既有职责，把脚本翻译成响应。

---

## 3. 提炼出的 Agent 知识

### 3.1 输出预算有两个读者，必须同源

请求体里的 `max_tokens` 决定端点停在哪，`isRecoverableLength` 的第二个参数决定
harness 要不要为这次停摆再花一次钱。两者读的不是同一个值，就会出现"每一次长回答都
被当成异常"这种系统性浪费：表面上只是多花了钱，实际是每一轮都多一次摘要请求，并且
用户最终看到的是一句与问题无关的错误。

设计上的推论是，**凡是"发给对端的限制"和"判断对端行为的阈值"，都应该来自同一个配置
对象**。这条在上下文窗口（`context_window` 同时决定阈值压缩与溢出识别）上也成立，
在重试策略（`max_retries` 同时决定退避次数与终止条件）上也成立。

### 3.2 默认值是产品决策

同一个字段有四个可能的默认来源：调用方不传（服务端定）、目录声明、harness 写死、
配置文件。S23 的缺陷就是把 harness 写死当成了默认，而它当初的动机是"实测省钱"，
一个测试期的成本约束被留成了所有用户的产品行为。

判断某个默认值是否合理，可以问一句"它服务的对象是谁"：服务端默认服务的是端点运营
方（省算力），目录声明服务的是模型能力（写多少是可能的），写死的数字只服务于写下它
那一刻的具体场景。前两者可以进产品，第三者只能进测试。

### 3.3 恢复机制的前提要写在它的判据里

`isRecoverableLength` 的文档写着"`desired_max_output` 必须是任何基于上下文的钳制
之前的原始上限"。这句话本身就在提示：判据里藏着"调用方期望多少"这个前提。前提变了
（调用方真的只要 128 token），判据的结论也要跟着变；否则恢复机制会对着一个不可能
被恢复的状态反复尝试。

**自动恢复只在"失败的原因可以被自动消除"时成立**。压缩能消除的是
上下文挤压；调用方给定的输出上限不在这个集合里，重试再多次也是同一个上限。

### 3.4 "参数到达端点"要三段证明

参数从命令行到请求体穿过四层（解析、装配、选项复制、请求构造），任何一层都可以
悄悄丢掉它。三段证明各管一段：

| 段 | 断言什么 | 手段 |
|---|---|---|
| 选项层 | CLI 的参数进了 `StreamOptions.max_tokens` | 进程级 + faux 回显 |
| 请求体层 | 选项优先于目录值，缺省时用目录值 | 纯函数 `build_chat_completions_request` + 抓请求体 |
| 端点层 | 服务端真的按这个数字停 | 真实端点实测，比对 `usage.output` |

只做第一段，会漏掉"请求构造忽略了选项"；只做第三段，则每次回归都要花钱。三段各司
其职，缺哪一段都会留下一种"看起来对、其实没接线"的可能。

---

## 4. 如何验证

### 4.1 离线

```bash
uv run pytest tests/cli/test_max_tokens.py \
  packages/braid-ai/tests/providers/test_openai_compat.py \
  packages/braid-coding-agent/tests/session/test_agent_session_retry.py \
  packages/braid-coding-agent/tests/compaction/test_agent_session_compaction.py -q
```

实际结果：

```text
tests/cli/test_max_tokens.py                                   6 passed
test_openai_compat.py                                         46 passed（含新增 2 条）
test_agent_session_retry.py                                   14 passed（含新增 1 条）
test_agent_session_compaction.py                               9 passed（含新增 1 条）
```

新增的 10 条用例各自钉住一条断言。

| 断言 | 用例 |
|---|---|
| 不给参数时 Provider 收到 `None`（目录值随后生效） | `test_default_budget_leaves_the_catalog_value_in_charge` |
| `--max-tokens 128` 进到 `StreamOptions.max_tokens` | `test_explicit_budget_reaches_the_provider_options` |
| JSON 模式同样生效（参数属于装配，与输出模式无关） | `test_budget_applies_in_json_mode_too` |
| 0 / 负数 / 小数 / 非数字 / 缺值五种非法输入 | `test_budget_must_be_a_positive_integer`、`test_budget_without_a_value_is_a_cli_error` |
| 帮助文本列出参数 | `test_help_lists_the_budget_flag` |
| 请求体默认取目录值、显式值优先 | `test_output_budget_defaults_to_the_model_catalog`、`test_output_budget_option_overrides_the_catalog` |
| 显式预算下的 `length` 不做续跑（钩子路径 / 内建压缩路径） | `test_explicit_output_budget_is_not_a_truncation`、`test_explicit_output_budget_skips_truncation_recovery` |

全量：

```bash
uv run pytest -q
# 1028 passed, 22 deselected in 24.75s
make verify
# ruff / ruff format / pyright 全通过
```

### 4.2 反向实验

| 改回缺陷状态 | 变红的用例 |
|---|---|
| `stream_options=SimpleStreamOptions(max_tokens=200)` | `test_default_budget_leaves_the_catalog_value_in_charge`、`test_explicit_budget_reaches_the_provider_options`、`test_budget_applies_in_json_mode_too` |
| `_is_output_truncation` 去掉预算判断 | `test_explicit_output_budget_is_not_a_truncation`、`test_explicit_output_budget_skips_truncation_recovery`（后者直接报出 `CompactionStartEvent(reason='overflow')`，也就是那个多出来的压缩请求） |

### 4.3 真实端点（DeepSeek `deepseek-chat`，3 次请求）

```bash
uv run --env-file .env pytest tests/cli/test_max_tokens_live.py -m network -q -s
```

实际结果：

```text
[live] 默认预算 runs=1 output_tokens=891
[live] --max-tokens 120 runs=2 chars=220
2 passed in 9.55s
```

第 1 条：不给 `--max-tokens`，同一个提示写出 891 个输出 token，`stopReason=stop`。
写死 200 的版本在这条上只能给出 200 与 `length`；891 这个数字就是缺陷已经消失的证据。

第 2 条：`--max-tokens 120`，text 模式打出 `Response was truncated` 并退出码 1。

第 3 次单独跑了一次 JSON 模式看请求侧的账：

```bash
uv run --env-file .env python -m braid_coding_agent.cli --mode json \
  "写一段介绍会话树的中文说明，不少于600字，不要使用任何工具。" \
  --model deepseek/deepseek-chat --no-session --no-context-files --max-tokens 120
```

```text
stopReason= length usage.output= 120 chars= 221
```

`usage.output` 精确等于 120，说明这个数字真的进了请求体，端点按它执行。

### 4.4 未覆盖与限制

1. **预算超目录值不做客户端校验**：`--max-tokens 20000` 会原样发给 DeepSeek，由一个
   400 错误收场。理由是不替端点做它自己的判断（见 3.2），代价是一条需要读服务端错误
   文本才能定位的失败。
2. **真实端点只验了 DeepSeek**：OpenAI 等端点用 `max_completion_tokens` 字段名，由
   `OpenAICompatConfig.max_tokens_field` 配置，离线有 golden，但没有真实请求覆盖。
3. **预算不影响压缩阈值**：压缩看的是上下文窗口与 `reserve_tokens`，与输出预算无关。
   压低输出预算不会让压缩更早触发。
