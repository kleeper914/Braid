# Braid 可观测性与审计详解

本文回答一个面试高频问题：**一个 Agent Harness 在真实运行里，怎么回答"模型看到了什么、调用了什么工具、谁批准了什么、花了多少钱"这四件事？** 所有结论都来自本仓库的 Python 源码（`packages/` 目录），文中给出具体文件、类名与函数，方便对照阅读。

可观测性考察的是工程成熟度：一个能跑通 demo 的循环和一个能上生产、能被审计、能控成本的循环，差别往往就在这四件事上。Braid 的做法是把它们做成事件流的只读投影，跟着会话一起走，而不是另起一套独立系统。

阅读本文不需要 asyncio 功底。遇到代码片段重点看注释与字段含义即可。

---

## 1. 四个问题与四种载体

先把问题和答案的存放位置对上，后面所有内容都围绕这张表展开：

| 问题 | 载体 | 落盘位置 | 用户入口 |
|---|---|---|---|
| 模型看到了什么 | span 树的 `model` span（模型名、用量、耗时） | 会话目录 `observability/<session_id>.audit` | `/status` 的 trace id、`braid serve` 的会话状态 |
| 调用了什么工具 | span 树的 `tool` span（tool_call_id、耗时、成败） | 同上 | 结构化日志的 `tool_call_start` / `tool_call_end` |
| 谁批准了什么 | `AuditRecord`（规则、路径、范围、拒绝原因、批准来源） | 同上 + 内存环形缓冲 | `/status` 的最近拒绝 |
| 花了多少钱 | `usage` 汇总（token 与费用） | 同上；会话文件里每条助手消息自带 usage | `/status` 的累计用量与费用 |

再加一层横切关注点：**敏感信息过滤**。上面所有输出在写出前都过一遍过滤器，API Key、凭证文件内容、环境变量原文不会落到日志或审计里。

```mermaid
flowchart TB
    subgraph E["事件源（既有，不改）"]
        A1["AgentEvent<br/>agent/turn/message/tool 事件"]
        A2["PermissionDecision<br/>权限判定"]
    end
    subgraph O["观测层（S46 新增）"]
        B1["SpanTreeBuilder<br/>事件 → span 树"]
        B2["permission_audit<br/>判定 → 审计记录"]
        B3["Redactor<br/>敏感信息过滤"]
        B4["usage 累加器<br/>用量与费用"]
    end
    subgraph S["输出"]
        C1["stderr 结构化日志<br/>text / json"]
        C2["span 树 → exporter<br/>noop / 内存 / JSONL"]
        C3["会话目录 .audit<br/>run_summary + 审计"]
        C4["/status<br/>trace id + 最近拒绝"]
    end
    A1 --> B1
    A1 --> B4
    A2 --> B2
    B1 --> B3
    B2 --> B3
    B4 --> B3
    B3 --> C1
    B1 --> C2
    B3 --> C3
    B2 --> C4
```

这个图的关键在于，左边两列都是**已经存在的东西**。S46 没有改内核，只在事件流旁边接了一个只读的观察者。

---

## 2. 为什么观测必须是事件流的只读投影

这是理解整个设计的第一把钥匙。

`braid-agent` 的内核在 `loop.py` 里发出完整的 `AgentEvent`：运行开始、回合开始、消息进入转录、工具开始与结束、护栏触发、运行结束。会话层 `AgentSession` 订阅这些事件，在 `_on_agent_event` 里完成落盘与重试记账，再把它们连同会话级事件一起通过 `_dispatch` 转给自己的订阅者（`session/agent_session.py`）。

于是有了一个天然的观察点：`AgentSession._dispatch()`。任何 `SessionEvent` 经过这里时，观测器都能看到。S46 就是在 `_dispatch` 开头加了一行：

```python
async def _dispatch(self, event: SessionEvent) -> None:
    if self._observability is not None:
        self._observability.on_event(event)   # 观测先记，只读
    for listener in list(self._listeners):
        ...
```

把它放在 UI 监听器之前有两个原因。观测器是只读的，不会改变事件内容；订阅者如果抛错，事件也已经进了 span 树与用量账本，不会因为界面出问题就丢掉观测数据。

**为什么不另起一套事件？** 有一种做法是让循环额外发一套"观测事件"。这会带来顺序漂移：两套事件各自推进，重试与压缩续跑时很容易出现观测事件比业务事件多一轮或少一轮。订阅已有的 `SessionEvent`，拿到的就是模型与界面看到的同一条时间线。

**为什么观测不参与决策？** 收集器只接收事件与判定结果，不返回任何值给内核。权限引擎该拒绝还是拒绝，观测器只是把它记下来。观测与决策耦合，是很多系统里"日志一开行为就变"的根源。

---

## 3. run、span 与 trace：一次用户输入是一条线

事件本身没有 run_id。要回答"这一次运行"的数据，得先定义运行的边界。

Braid 的定义很贴近用户直觉：**一次 `prompt()` 调用 = 一个 run = 一条 trace**。从用户输入开始，到 `agent_settled` 结束。中间的自动重试、溢出压缩续跑、`follow_up` 触发的额外循环，都属于同一个 run——因为用户在它们结束前拿不回控制权。

边界代码在 `session/agent_session.py`：

```python
# prompt() 里，进入循环之前
if self._observability is not None:
    current = self.model
    self._observability.begin_run(
        session_id=self._session.get_session_id(),
        model=f"{current.provider}/{current.id}",
    )
await self._run(await self._prepare_prompts(text, images))
```

收尾在 `_run()` 的 `finally` 里，`agent_settled` 发出之后：

```python
if self._observability is not None:
    self._observability.finish_run(totals=status.totals, session=self._session)
```

放在 `finally` 是为了覆盖被取消、失败与护栏退出的 run。半成品的观测数据比没有更该交代清楚。

`begin_run` 生成两个标识：`run_id` 是本次运行的短 id，`trace_id` 是整条线的 id。它们会写进日志、span 树与审计记录，是跨越三种载体的关联键。

### span 树的四层

`observability/spans.py` 的 `SpanTreeBuilder` 按事件类型建 span：

| 事件 | 生成的 span | 携带信息 |
|---|---|---|
| `agent_start` | `run`（根） | trace_id、开始时间、总耗时 |
| `turn_start` | `turn`（run 的子） | 回合边界 |
| `message_end`（助手消息） | `model`（turn 的子） | 模型名、usage、耗时、成败 |
| `tool_execution_start` / `end` | `tool`（turn 的子） | tool_call_id、工具名、耗时、`is_error` |

一次"模型调用工具 → 拿到结果 → 再回答"的运行，树长这样：

```mermaid
flowchart TB
    R["run: agent.run<br/>duration_ms=1240"]
    T1["turn: agent.turn #1"]
    M1["model: faux/faux-1<br/>usage: 180 in / 24 out"]
    TO["tool: tool.read<br/>tool_call_id=call_1<br/>duration_ms=12"]
    T2["turn: agent.turn #2"]
    M2["model: faux/faux-1<br/>usage: 220 in / 38 out"]
    R --> T1
    T1 --> M1
    T1 --> TO
    R --> T2
    T2 --> M2
```

每个 span 都有 `span_id`、`parent_span_id`、`trace_id`。`SpanTreeBuilder.finish()` 会给未关闭的 span 按当前时钟补上长度，保证树里没有半截数据。事件的父子关系不靠事件里的 id，靠 `turn_start` / `turn_end` 形成的栈：`tool` 与 `model` span 挂在当时的 turn 下面。

验收场景"一次包含工具调用的运行产生完整 span 树"，判据就是这棵树里有 `run`、`turn`、`tool`、`model` 四类节点，且每个非根节点的 parent 都在树里。

---

## 4. 结构化日志：六个统一字段与两种格式

`observability/logging_setup.py` 的 `ObservabilityLogger` 是日志出口。它不碰 stdlib logging 的全局配置，直接写 stderr——因为 stdout 已经被 print/json/rpc 通道占用，日志混进去会破坏协议。

每条记录都带六个字段，缺失的写 `null`：

| 字段 | 含义 | 用例 |
|---|---|---|
| `session_id` | 会话标识 | 跨运行关联同一段对话 |
| `run_id` | 本次运行标识 | 过滤一次提问的全部日志 |
| `turn_id` | 回合序号（当前缺省为 null） | 定位到某个回合 |
| `tool_call_id` | 工具调用标识 | 把工具开始与结束配对 |
| `model` | `provider/model` | 按模型统计用量与成本 |
| `duration_ms` | 耗时毫秒 | 找出慢工具与慢请求 |

再加 `timestampMs`、`level`、`event`、`message` 四个通用字段。`event` 的取值是契约：`run_start`、`model_usage`、`tool_call_start`、`tool_call_end`、`permission_decision`、`run_summary`。

### JSON 格式

命令行加 `--log-format json --log-level INFO`：

```bash
braid -p "读一下 notes.txt" \
  --model deepseek/deepseek-flash \
  --log-format json --log-level INFO
```

stdout 只有模型回答，stderr 是这样的逐行 JSON：

```json
{"timestampMs":1760000000000,"level":"INFO","event":"run_start","message":"开始一次运行","session_id":"6c6a...","run_id":"32ac...","turn_id":null,"tool_call_id":null,"model":"deepseek/deepseek-flash","duration_ms":null}
{"timestampMs":1760000000000,"level":"INFO","event":"tool_call_start","message":"调用 read","session_id":"6c6a...","run_id":"32ac...","turn_id":null,"tool_call_id":"call_1","model":"deepseek/deepseek-flash","duration_ms":null}
{"timestampMs":1760000000000,"level":"INFO","event":"tool_call_end","message":"read 成功","session_id":"6c6a...","run_id":"32ac...","turn_id":null,"tool_call_id":"call_1","model":"deepseek/deepseek-flash","duration_ms":12}
{"timestampMs":1760000000000,"level":"INFO","event":"run_summary","message":"运行结束，汇总用量与费用","session_id":"6c6a...","run_id":"32ac...","turn_id":null,"tool_call_id":null,"model":"deepseek/deepseek-flash","duration_ms":null}
```

字段固定，消费方不需要判断"这一行有没有 model"。`jq` 一行就能过滤：

```bash
braid ... 2> >(jq -c 'select(.event == "tool_call_end")' >&2)
```

### text 格式

默认格式，给人直接看：

```text
[INFO] run_start 开始一次运行 (session_id=6c6a... run_id=32ac... model=deepseek/deepseek-flash)
[INFO] tool_call_end read 成功 (session_id=6c6a... run_id=32ac... tool_call_id=call_1 duration_ms=12 model=deepseek/deepseek-flash)
```

### 级别

`--log-level` 接受 `DEBUG / INFO / WARNING / ERROR / CRITICAL`，默认 `WARNING`。级别在 `normalize_level()` 里校验，写错直接报参数错误。配置里也能写：

```toml
[observability]
log_level = "INFO"
log_format = "json"
```

命令行优先于配置文件。两者都经由 `cli.py` 的 `_observability_settings()` 合成一份 `ObservabilitySettings`。

---

## 5. 权限决策审计：规则、路径、范围与批准人

`observability/audit.py` 定义 `AuditRecord`。它只保留最小充分信息：

| 字段 | 回答的问题 |
|---|---|
| `rule` | 命中了哪条规则，例如 `paths:**/.env`、`approval:bash:git status` |
| `paths` | 动了哪些路径（已经按工作目录归一化成绝对路径） |
| `command` / `host` | 命令或网络目标主机 |
| `action` | `allow` / `ask` / `deny` |
| `scope` | 批准范围：`once` / `session` / `deny` |
| `approver` | 批准来源：`user` / `session` / `policy` |
| `reason` | 允许或拒绝的原因文本 |

`permission_audit()` 把 `PermissionDecision` 与 `PermissionRequest` 折成这条记录。这里的分工很重要：权限引擎 `permissions/engine.py` 只负责判定，它不知道观测层的存在；`permission_audit()` 负责抽取，两者解耦。

接线在 `session/agent_session.py` 的工具钩子里。`before` 钩子先让权限引擎判定，判定完立刻把结果交给收集器：

```python
decision = await engine.authorize(
    context.tool_call.name, context.tool_call.id, context.args, signal
)
if self._observability is not None:
    request = build_permission_request(
        context.tool_call.name, context.tool_call.id, context.args,
        str(self._prompt.cwd),
    )
    self._observability.record_permission(decision, request)
if decision.action == "deny":
    return BeforeToolCallResult(block=True, reason=decision.reason)
```

顺序是"判定 → 记录 → 拦截"。拒绝必然留痕，不存在"拦了但没记"的窗口。

`approver` 从规则前缀推导：`approval:` 与 `session:` 前缀说明是用户批准，`mode:full` 等其余来源是策略自动判定。这样一条记录就能区分"人放的行"和"规则放的行"。

验收场景"权限拒绝事件包含规则与路径"，判据是拒绝记录里同时有 `rule`、命中的绝对路径与 `reason`。测试直接驱动 `engine.authorize(".env")`，拿到 `paths:**/.env` 判定，再交给 `record_permission`，断言记录里有 `/proj/.env`。

---

## 6. usage 与费用：一个事实来源，三处一致

这是四个问题里最容易做错的一个。错误做法是三处各算一遍：日志算一次、会话文件算一次、UI 算一次。数字迟早漂移，用户不知道该信哪个。

Braid 的做法是**只有一个事实来源**：`ObservabilityCollector` 在 `message_end` 事件里累加助手消息自带的 `usage`。

```python
elif kind == "message_end":
    message = getattr(event, "message", None)
    if getattr(message, "role", None) == "assistant":
        usage = getattr(message, "usage", None)
        if usage is not None:
            self._accumulate(usage)
```

累加器把 input、output、cache_read、cache_write、total_tokens 与四个费用分项都加起来。这份数据随后出现在三个地方：

1. 日志的 `run_summary` 事件里，序列化成 `usage` 字段；
2. 会话目录的 `.audit` 文件里，`type` 为 `run_summary` 的一行；
3. `/status` 的"累计用量 / 累计费用"两行（这一路读会话树的 `SessionTotals`，与本次 run 的汇总口径不同，见下）。

验收场景"会话文件中的 usage 与日志汇总一致"，判据是：会话文件里所有助手消息的 `usage.totalTokens` 之和，等于 `.audit` 里 `run_summary.usage.totalTokens`。测试用同一份 JSON 数据同时断言这两处。真实端点实测也用同一条断言，确认服务端自报的 token 数在两边一致。

**为什么汇总不写成会话条目？** 会话树的最后一条必须是助手消息，恢复时据此判断对话停在哪一句。追加一条 `custom` 汇总会让末条变成观测数据，破坏这条不变量，也会让"一次进程只写一个会话文件"这类既有契约失效。所以汇总写进会话目录的旁路文件 `observability/<session_id>.audit`，与会话同目录、同 id、一起归档。扩展名用 `.audit` 而不是 `.jsonl`，是为了避开工具里按 `*.jsonl` 枚举会话文件的逻辑。

**本次 run 与整段会话的区别。** `/status` 显示的是整段会话的累计值（`SessionTotals.from_entries` 遍历会话树），`.audit` 里的是本次 run 的值。两者口径不同，用途也不同：前者回答"这段对话一共花了多少"，后者回答"刚才这一问花了多少"。

---

## 7. 敏感信息过滤：三层策略

验收场景"日志中搜索不到 API Key"对应 `observability/redaction.py` 的 `Redactor`。三层策略按开销从低到高：

1. **已知秘密值**：装配时从 `config.providers` 收集。每个 provider 的 `env_key`（例如 `DEEPSEEK_API_KEY`）或静态 `api_key` 一旦有值，就加入秘密清单，逐字替换成 `[REDACTED]`。
2. **敏感键名**：`api_key`、`token`、`password`、`secret`、`authorization`、`private_key` 一类键的值整体替换，哪怕不知道值长什么样。
3. **值形状**：`sk-`、`ghp_`、`github_pat_`、`AKIA` 开头的长串，以及 PEM 私钥块、`Bearer <token>`，用正则匹配替换。

`redact_value()` 递归处理 JSON 值：字符串走文本规则，字典对每个键判断敏感名，列表逐项处理。

过滤**只作用于观测输出**。它是写向 stderr 的日志与 `.audit` 文件前的最后一道工序，绝不改发往模型的消息——工具参数要照原样交给执行层，改了会让工具拿到错误输入。

实测怎么证明？把真实 `DEEPSEEK_API_KEY` 的值取出来，跑一次带日志的真实请求，然后断言这个字符串不出现在 stdout、stderr 和 `.audit` 文件里。三条断言都过，才算这一条验收成立。

---

## 8. OpenTelemetry 导出接口：默认关闭

`observability/exporter.py` 定义 `SpanExporter` 协议：

```python
class SpanExporter(Protocol):
    def export(self, tree: SpanTree) -> None: ...
    def shutdown(self) -> None: ...
```

方法形状对齐 OTel SDK 的 `SpanExporter`。内置三种实现：

| 实现 | 行为 |
|---|---|
| `NoopSpanExporter` | 默认，什么都不做 |
| `InMemorySpanExporter` | 收集到内存，供测试与 `/status` 读取 |
| `JsonFileSpanExporter` | 把每棵树写成一行 JSONL |

`otel_enabled = true` 但调用方没注入 exporter 时，仍然是 noop。这是刻意的失败关闭：可观测性不能悄悄把会话数据发到外部。要接真实 OTLP，调用方在装配时把自己的 exporter 放进 `AssemblyOptions.span_exporter`。

配置段长这样：

```toml
[observability]
enabled = true
log_level = "WARNING"
log_format = "text"
otel_enabled = false
export_jsonl = ""
```

`export_jsonl` 给了路径就启用 `JsonFileSpanExporter`；留空且 OTel 关闭则用 noop。

---

## 9. `/status`：用户在界面上怎么看到这些

前八节讲的是数据怎么产生，这一节讲用户怎么摸到它。

在 REPL 里输入 `/status`，除了原有的模型、上下文、用量、费用、工具，末尾多出观测行：

```text
观测：trace 5f0a2b1c9d3e4f70 · run 7c785660c08843a1 · span 6 · 最近拒绝 1
  拒绝 read：paths:**/.env · /proj/.env
```

代码在 `modes/repl.py` 的 `_show_observability()`。它从 `self._session.observability` 读收集器，取 `status()` 快照：

| 字段 | 来源 |
|---|---|
| `trace_id` | 本次运行的 trace，用来在日志里过滤同一条线 |
| `run_id` | 本次运行的短 id |
| `span_count` | span 树里的节点数，粗略反映这次跑了几个模型请求和工具 |
| `recent_error_count` | 审计缓冲里拒绝记录的数量 |

最近三条拒绝会逐条列出工具名、命中的规则和路径。没有观测数据时显示"本次会话未启用"，没有运行记录时显示"已启用，还没有运行记录"。

几个实际用法：

- 用户看到回答不对，先记下 `/status` 里的 trace id，再去 JSON 日志里 `grep` 这个 id，能看到这次运行的完整事件序列；
- 用户想知道"为什么刚才那个文件没读成"，看 `/status` 的最近拒绝，规则与路径都在；
- 用户想核对花了多少 token，看 `/status` 的累计用量，或读会话目录里的 `.audit` 看单次运行的细分。

HTTP 服务用户可以通过会话状态接口读到同一份用量与费用数据（`server/service.py` 的 `state_wire`），它复用的也是会话树的 `SessionTotals`。

---

## 10. 走一遍完整例子

把前面的环节串起来。用户在 REPL 里输入：

> 读一下 notes.txt，告诉我讲了什么

**装配阶段**：CLI 读 `[observability]` 配置，叠加 `--log-format json --log-level INFO`，构造 `ObservabilitySettings`。从 provider 的 `env_key` 收集 API Key 值交给 `Redactor`。`SessionAssembler.build()` 为会话造一个 `ObservabilityCollector`，通过 `AgentSession(observability=...)` 传进去。

**第 1 步**：REPL 调 `session.prompt(text)`。`prompt()` 调 `begin_run`，生成 `run_id` 与 `trace_id`，打 `run_start` 日志。

**第 2 步**：`agent.prompt()` 进入循环，依次发 `agent_start`、`turn_start`。`_dispatch` 把这些事件先送给收集器，建出 `run` span 与第一个 `turn` span。

**第 3 步**：第一次模型请求返回，带一个 `read` 工具调用。`message_end` 到达：收集器累加这次的 usage，建 `model` span。

**第 4 步**：循环执行工具。`tool_execution_start` 到达：`before` 钩子先让权限引擎判定，判定通过，`record_permission` 记一条 allow 审计；收集器建 `tool` span 打 `tool_call_start` 日志。工具读文件返回，`tool_execution_end` 到达：`tool` span 记上 `duration_ms=12` 与 `status=ok`，打 `tool_call_end` 日志。

**第 5 步**：第二个回合，模型根据文件内容给出回答。`message_end` 累加 usage，建第二个 `model` span。

**第 6 步**：循环结束，`agent_settled` 到达。`_run()` 的 `finally` 调 `finish_run`：封口所有 span，导出到 exporter，把 run 汇总写进 `.audit` 文件，打 `run_summary` 日志。

**第 7 步**：用户敲 `/status`，看到 trace id、run id、span 数、最近拒绝，以及累计用量与费用。

从用户视角看：敲了一句话，看见工具执行、拿到回答；想深究时，用 trace id 在日志里还原全过程，用 `.audit` 核对这一次花了多少，用 `/status` 看有没有被权限拒绝过。从系统视角看：这中间多了三行 span 节点、两条审计记录、一份用量汇总，全都是事件流的只读投影。

---

## 11. 初学者最容易困惑的六个问题

**问题一：开了观测会不会改变模型看到的东西？**

不会。收集器订阅 `_dispatch` 的事件，只读不改。工具参数照原样传给执行层，过滤器只作用于输出。权限判定也由权限引擎独立完成，观测器只记录结论。

**问题二：一次提问里模型请求了好几轮，算一个 run 还是几个？**

算一个 run，一条 trace。`begin_run` 在 `prompt()` 开头调一次，`finish_run` 在 `agent_settled` 后调一次。中间的自动重试、压缩续跑、工具往返都在同一条线上，体现为多个 `turn` span。

**问题三：为什么审计记录不写进会话文件？**

会话树的叶子代表当前对话末端，末条必须是助手消息。追加观测条目会破坏这个不变量，也会让"一次进程只写一个会话文件"这类既有契约失效。旁路 `.audit` 文件与会话同目录、同 id，归档与清理跟会话走，还不进模型上下文。

**问题四：日志里的 usage 和 `/status` 的费用对不上，正常吗？**

口径不同。日志 `run_summary` 是本次 run 的用量，`/status` 是整段会话的累计值。要对齐就看相同口径的两处：会话文件里助手消息 usage 之和，对应 `.audit` 里 `run_summary.usage`。

**问题五：OpenTelemetry 是默认开启的吗？**

默认关闭。`otel_enabled = false`，导出器是 noop。即使打开开关却没注入 exporter，也还是 noop。观测数据不会因为开了配置就外发。

**问题六：API Key 真的不会出现在日志里？**

已知值、敏感键名、密钥形状三层过滤兜底。实测用真实 API Key 跑一次请求，断言它的原文不在 stdout、stderr 和 `.audit` 文件里。需要注意过滤器是启发式的，新增 provider 时要确认其密钥形状是否已覆盖。

---

## 12. 源码阅读路线

按这个顺序读，每一步都有前一步的铺垫：

1. `packages/braid-agent/src/braid_agent/types.py`：11 类 `AgentEvent` 的字段与顺序契约；
2. `packages/braid-coding-agent/src/braid_coding_agent/session/agent_session.py`：`_dispatch`、`prompt()` 的 `begin_run`、`_run()` 的 `finish_run`、`_install_tool_hooks` 的权限记录；
3. `observability/spans.py`：`SpanTreeBuilder.on_event` 如何把事件折成树；
4. `observability/collector.py`：`ObservabilityCollector` 的运行边界、事件分派、用量累加、旁路写盘；
5. `observability/audit.py`：`permission_audit` 与 `AuditLog`；
6. `observability/redaction.py`：三层过滤策略；
7. `observability/logging_setup.py`：统一字段与两种格式；
8. `observability/exporter.py` 与 `settings.py`：导出接口与配置；
9. `config.py` 的 `_merge_observability`、`cli.py` 的 `--log-format` / `--log-level`、`modes/repl.py` 的 `_show_observability`：产品面接线；
10. `tests/cli/test_observability_live.py`：真实端点怎么把四条验收场景串成一次实测。

学习文档 `docs/learning/056-observability-and-audit.md` 记录了本次改动的文件映射、取舍与验证结果；Agent Loop 的完整背景见 `docs/user_docs/braid-agent-loop.md`；权限判定本身见 `docs/user_docs/os-sandbox.md` 与 `docs/learning/043-permission-engine-and-run-modes.md`。
