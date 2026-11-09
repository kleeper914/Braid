# 033 — 自动重试进产品装配：让库层能力变成用户默认得到的行为

对应切片 **S28**。上游基线 commit `911fbab32f2b4f98214c9043e788ad8aeb81c96e`
（2026-11-06 核对，见 `docs/learning/source-baseline.md`），本地快照在 `./pi/packages/`。

修复的缺陷写在 `plan/2026-10-30-existing-defects.md` 的 S28 节：S14 交付的
`AgentSession` 要显式传 `RetryPolicy` 才会重试，CLI 的 `build_session()` 没有传，
README 却写着"可重试错误自动退避重试"。S28 把设置模型、命令行开关、四种模式的
共用装配补齐。

---

## 1. 原项目与成熟工具怎样做自动重试

### 1.1 Pi：设置管理器把数值送进会话层

Pi 的重试分成两层，住在不同包里。`braid-ai` 给的是原语，`coding-agent` 负责把
"用户设置的次数和延迟"接到一次具体的会话上：

| 上游文件 | 符号 | 职责 |
|---|---|---|
| `pi/packages/coding-agent/src/core/settings-defaults.ts:18-26` | `SETTINGS_DEFAULTS.retry` | `enabled: true`、`maxRetries: 3`、`baseDelayMs: 2000`、`maxAgentDelayMs: 60_000` |
| `pi/packages/coding-agent/src/core/settings-manager.ts:893-912` | `getRetryEnabled()` / `getRetrySettings()` | 逐字段回退到默认值，`setRetryEnabled()` 可在运行时改写全局设置 |
| `pi/packages/coding-agent/src/core/agent-session.ts:1198-1210` | `_willRetryAfterAgentEnd()` | 每次 `agent_end` 都回读设置，决定 `willRetry` |
| `pi/packages/coding-agent/src/core/agent-session.ts:3766-3805` | `_isRetryableError()` / 摘要重试回调 | 溢出不算可重试；摘要调用复用同一份预算与退避 |
| `pi/packages/coding-agent/src/modes/rpc/rpc-mode.ts:544-554` | `set_auto_retry` / `abort_retry` | RPC 客户端能在会话中途关掉重试或打断退避 |
| `pi/packages/coding-agent/src/modes/interactive/interactive-mode.ts:3701-3725` | `auto_retry_start` / `auto_retry_end` 分支 | `RetryStatusIndicator` 显示 `attempt x/y`，Esc 打断退避 |
| `pi/packages/ai/src/utils/retry.ts` | `isRetryableAssistantError()` / `retryAssistantCall()` | 错误文本分类、指数退避、取消归一化 |
| `pi/packages/ai/src/utils/provider-retry.ts:24-128` | `retryProviderRequest()` | Provider 层另一套：0.5 秒起、8 秒封顶、jitter、解析 `Retry-After` |

```mermaid
flowchart TD
    D["SETTINGS_DEFAULTS.retry<br/>3 次 / 2s 起 / 60s 封顶"] --> M["SettingsManager<br/>getRetrySettings&#40;&#41;"]
    G["settings.json<br/>用户改写"] --> M
    M --> A["AgentSession<br/>_willRetryAfterAgentEnd&#40;&#41;"]
    A -->|"agent_end.willRetry=true"| P["_prepareRetry&#40;&#41;<br/>省略失败尝试 + 可取消退避"]
    P --> C["agent.continue&#40;&#41;"]
    A --> E["auto_retry_start / auto_retry_end"]
    E --> J["docs/json.md 的协议事件"]
    E --> I["RetryStatusIndicator"]
    R["RPC set_auto_retry"] --> M
    R2["RPC abort_retry"] --> P
```

这里的关键点在"回读"。`getRetrySettings()` 每次收尾都调用，运行时改设置立刻影响下一个
`agent_end`。`settings.json` 与 `models.json` 是两份独立文件，重试设置不依赖模型目录。

Provider 层那一套与会话层分开：SDK 自带的重试计时器不响应 `AbortSignal`，上游在
`provider-retry.ts` 里把 SDK 的 `maxRetries` 设成 0，自己实现可取消的等待，并优先采用
响应头里的 `retry-after-ms` / `retry-after`。两层各自有预算，不会把一次失败放大成
两串请求。

### 1.2 四份开源实现的对照

| 工具 | 默认次数与退避 | 分类边界 | 用户可见性 |
|---|---|---|---|
| OpenHands | `LLM_NUM_RETRIES=4`，`LLM_RETRY_MIN_WAIT=5s`、`MAX_WAIT=30s`、`MULTIPLIER=2`；`config.toml` 的 `[llm]` 有同款字段 | 交给 LiteLLM，重试 RateLimitError、APIConnectionError、ServiceUnavailableError、InternalServerError、Timeout、LLMNoResponseError | 配置项写在官方文档 |
| LiteLLM | `litellm_settings: num_retries: 3`，429 用指数退避，传输故障可快速重试 | `RetryPolicy` 按异常类型分设次数，AuthenticationErrorRetries=0；服务端的 `x-should-retry` 头可以否决 | Router 的 cooldown 与日志 |
| Codex CLI（Rust） | `request_max_retries` 默认 4、`stream_max_retries` 默认 5；退避 1/2/4/8/16/30 秒带 jitter，解析 `Retry-After` | `rate_limit_exceeded` 走重试，`insufficient_quota` 与 `UsageLimitReached` 直接终态 | 每次重试发 `Reconnecting... n/max` 事件 |
| OpenCode | `session/retry.ts` 最多 5 次、初始 2 秒、因子 2、25% jitter；响应头 `retry-after` 是权威延迟 | 上下文溢出永不重试，免费额度用尽转成带升级链接的界面动作 | 界面状态与错误动作 |

来源（2026-11-08 读取）：

- OpenHands 官方文档 <https://docs.openhands.org.cn/openhands/usage/llms/llms> 与
  SDK 结构说明 <https://deepwiki.com/openhands/software-agent-sdk/2-sdk-core-(openhands-sdk)>
- LiteLLM 可靠性文档 <https://docs.litellm.ai/docs/proxy/reliability> 与重试策略分析
  <https://blog.redlinesoft.net/posts/retry-strategies-model-rate-limits>
- Codex CLI 错误分类 <https://deepwiki.com/zed-industries/codex/10.2-api-and-network-errors>
  与限流行为 <https://codex.danielvaughan.com/2026/04/12/codex-cli-rate-limiting-backoff-retry-quota>
- OpenCode / Codex 的 Provider 重试整理
  <http://quidproquo.cc/posts/ai/2026-08-30-coding-agent-provider-retry-policy>

### 1.3 三条共同点

1. 产品默认开启，次数与等待都有上界。四个项目的默认次数落在 3 到 5，等待上限从
   8 秒到 64 秒。没有人把"是否重试"留给用户在失败之后手工决定。
2. 只把瞬时错误交给重试循环。配额和账单这类账户级错误直接终态，认证错误与上下文溢出也一样。服务端给了
   `Retry-After` 时按服务端的时间等。Codex 把请求阶段与流阶段分成两个计数器，
   因为失败发生在流开始之后，重发整轮有重复执行工具的风险。
3. 一层循环，且重试对用户可见。LiteLLM 明确把 SDK 内部的 `max_retries` 钉成 0，
   文档给的理由是避免一个 `num_retries: N` 被应用两次，把一次请求放大成
   `(1+N)**2` 次上游调用。四个项目都有状态行、事件或日志说明"正在等第几次重试"。

S28 的形状由这三条共同点决定：默认值取 Pi 的 3 次 / 2 秒 / 60 秒；错误分类沿用
S14 的文本模式表（配额、账单、溢出排除）；会话层是唯一一层重试循环；
`auto_retry_start` / `auto_retry_end` 已经进 JSON、RPC 与 REPL，不需要新增事件类型。

---

## 2. 本次做了什么

### 2.1 缺陷形状

`AgentSession.__init__` 的 `retry_policy` 缺省 `None`（`agent_session.py:681`），
`_prepare_retry()` 在策略为空时直接返回 `False`（`agent_session.py:1415-1417`）。
CLI 的 `build_session()` 构造会话时没有给这个参数，于是 README 承诺的自动退避在
三种模式下都拿不到。PARITY P-51 当时把"产品面要在装配点显式传一次策略"记成代价，
这次把它落实。

这类缺陷的排查方式在 `docs/learning/024-project-context-in-cli.md` §3.3 写过：
从进程入口反向追调用链。库层有完整能力、装配点少一个参数，症状是"功能安静地
不存在"，离线测试全绿，只有从 CLI 启动的进程才暴露。

### 2.2 文件映射

| 文件 | 改动 |
|---|---|
| `packages/braid-coding-agent/src/braid_coding_agent/config.py` | 新增 `RetrySettings` 与四个默认值常量；`ModelCatalog.retry`；`[retry]` 节读取、逐字段合并与校验 |
| `packages/braid-coding-agent/src/braid_coding_agent/cli.py` | `CliArgs` 增加 `no_retry` / `max_retries`；`--no-retry` 与 `--max-retries N` 解析；`_resolve_retry_policy()`；`build_session()` 传 `retry_policy` |
| `fixtures/scripts/retry_then_success.json` | 两次 503/502 错误后成功，供进程级测试驱动 faux |
| `fixtures/scripts/retry_twice.json` | 两轮各三次响应，供 RPC `new_session` 复用装配的验证 |
| `packages/braid-coding-agent/tests/test_retry_settings.py` | 默认值、两份配置合并、非法值报错、端点刷新保留、`_resolve_retry_policy` 优先级 |
| `tests/cli/test_auto_retry.py` | 14 条进程级用例：text / JSON / REPL / RPC 四种入口、开关、配置优先级 |
| `tests/cli/test_auto_retry_live.py` | 真实端点实测，2 次真实请求，硬上限 5 次 |
| `PARITY.md` | P-51 改写，新增 P-122 至 P-125 |
| `README.md` | 能力表、参数速查与 `[retry]` 配置示例 |
| `plan/2026-10-30-existing-defects.md` | S28 修复记录 |

### 2.3 配置模型与优先级

`[retry]` 与模型目录共用 `~/.braid/agent/config.toml` 与 `<cwd>/.braid/config.toml`。
后者按字段覆盖前者，与 `[defaults]`、`[providers.*]` 的合并规则一致；字段写错在
装配之前报错，消息带文件路径和 `retry.<字段>`。

```toml
[retry]
enabled = true
max_retries = 3
base_delay_ms = 2000
max_agent_delay_ms = 60000
```

```mermaid
flowchart LR
    B["内置默认<br/>true / 3 / 2000 / 60000"] --> G["全局 config.toml<br/>逐字段覆盖"]
    G --> P["项目 config.toml<br/>逐字段覆盖"]
    P --> C["命令行<br/>--no-retry / --max-retries N"]
    C --> R["RetryPolicy"]
    R --> S["AgentSession<br/>build_session&#40;&#41;"]
    S --> M["print / JSON / REPL / RPC"]
    S --> N["/clear 与 new_session"]
```

| 字段 | 校验 | 0 的含义 |
|---|---|---|
| `enabled` | 必须是布尔 | 无 0 取值；`false` 关闭 |
| `max_retries` | 非负整数 | 一次都不重试 |
| `base_delay_ms` | 非负整数 | 不退避，测试里用它把等待压到毫秒 |
| `max_agent_delay_ms` | 正整数 | 不允许；它是指数退避的封顶值 |

`--no-retry` 把 `enabled` 置假，`--max-retries N` 只改次数；配置里写了
`enabled = false` 之后，命令行没有重新开启的参数，`--max-retries` 不会顺手把它
打开。配置文件 READ 一次，`merge_cached()` 与 `refresh_catalog()` 用
`dataclasses.replace` 重建目录时保留 `retry` 字段，`test_endpoint_refresh_keeps_the_retry_settings`
把这条做成会失败的断言。

### 2.4 一次装配覆盖四种模式

`retry_policy` 在 `run_cli()` 里算好一次，`build_session()` 闭包捕获它。
print 和 JSON、REPL 和 RPC 四种入口都走这个闭包；REPL 的 `/clear`、RPC 的
`new_session` 换的是 `SessionManager`，策略对象同一个。库层保持
`retry_policy=None` 的缺省，编程调用方要显式传 `RetryPolicy` 才会退避。

```mermaid
sequenceDiagram
    participant U as 用户 / CLI
    participant S as AgentSession
    participant P as Provider
    participant W as JSON / RPC / REPL

    U->>S: prompt&#40;"在吗"&#41;
    S->>P: 第 1 次请求
    P-->>S: stop_reason=error "503 Service Unavailable"
    S-->>W: agent_end&#40;willRetry=true&#41;
    S-->>W: auto_retry_start&#40;1/3, 2000ms, 错误文本&#41;
    S->>S: context_edit&#40;null&#41; 省略失败尝试
    S->>S: 可取消退避
    S->>P: 第 2 次请求
    P-->>S: stop_reason=error "502 Bad Gateway"
    S-->>W: agent_end&#40;willRetry=true&#41; / auto_retry_start&#40;2/3, 4000ms&#41;
    S->>P: 第 3 次请求
    P-->>S: stop_reason=stop "第三次终于好了。"
    S-->>W: auto_retry_end&#40;success=true, attempt=2&#41;
    S-->>W: agent_end&#40;willRetry=false&#41; / agent_settled
    U->>U: text 模式退出码 0，stdout 是完整回答
```

`auto_retry_start` / `auto_retry_end` 的 wire 形状在
`modes/json_mode.py:146-162`，REPL 的行式提示在 `render/stream.py:352-363`。
这两处都是 S14 已经交付的能力，S28 没有改事件协议；新的是"用户从 CLI 启动时
这些事件真的会出现"。

---

## 3. 提炼出的 Agent 知识

### 3.1 库默认与产品默认可以不同

`AgentSession` 缺省不重试，CLI 缺省重试。两个默认值服务两类调用方：编程调用方
拿到的是可预测的同步行为，单元测试与示例不会因为一次 503 白等 6 秒；命令行用户
拿到的是网络故障时能自己恢复的产品。PARITY P-51 把这条差异写成了台账，
`test_default_session_does_not_retry` 与 `test_default_wiring_retries_twice_and_succeeds`
分别钉住两端。

把"库该怎么表现"和"产品该怎么表现"分开，是 Agent Harness 里反复出现的分层。
上游用 `SETTINGS_DEFAULTS` 给产品面默认值，SDK 的 `AgentSession` 本身没有默认值；
本仓库没有设置管理器，分层落在装配点。

### 3.2 设置要在装配点一次定稿

配置文件的四个字段先合出一个 `RetrySettings`，命令行覆盖之后合成一个不可变的
`RetryPolicy`，再交给会话。会话层不需要知道"全局文件"和"项目文件"的区别，
也不在每次 `agent_end` 重读磁盘。上游每次回读设置，是因为它有运行时可写的
`SettingsManager`；本仓库把设置定稿在启动时，行为差异记在 PARITY P-122。

会话中途读文件会带来两个问题。配置改了之后，同一个 run 里的几次重试可能用不同
预算；`new_session` 造出来的会话与旧会话的策略可能不一致。装配点定稿让
`/clear` 与 `new_session` 天然复用同一个对象。

### 3.3 一层重试循环

`braid_ai` 的 `OpenAICompatProvider` 对一次 HTTP 请求只发一次，`AgentSession` 的
收尾循环是唯一会重新调用模型的地方。LiteLLM 把 SDK 的 `max_retries` 钉成 0，
理由与本仓库一致，两层各按 3 次重试，最坏会把一次失败变成 16 次上游调用。
S24 的 `max_requests_per_run`（默认 200）在 Agent 循环里计数，重试产生的
`agent.continue()` 同样消耗这份预算，长任务不会借着重试绕过护栏。

### 3.4 重试必须可观测

`agent_end.willRetry` 让程序化客户端不要把一次失败当终态。`auto_retry_start`
带 `attempt` / `maxAttempts` / `delayMs` / `errorMessage`，`auto_retry_end` 则带
`success` 与 `finalError`。text 模式在耗尽预算时把最后一次错误写 stderr 并返回
退出码 1，JSON 模式把错误留在事件流里、退出码仍为 0。三种呈现对应三种消费者，
缺一个就会有人认为进程卡住或数据丢了。

### 3.5 常见陷阱

- **把配额错误当限流**：`insufficient_quota` 常伪装成 429，重试一次多扣一次调用。
  `braid_ai/retry.py` 先跑不可重试模式表，再跑瞬时模式表。
- **状态码撞上请求 id**：正则两侧要加字母数字断言，`...429...` 这种 id 不该触发
  重试（上游注释记为 #11057）。
- **失败尝试进入下一次请求**：`_prepare_retry()` 用 `context_edit(null)` 把失败的
  助手消息从模型投影里省略，原始历史仍保留，进程崩溃后恢复也不会把半截话发给模型。
- **退避不可取消**：`backoff_sleep()` 按 50 毫秒轮询 `CancelToken`，用户取消时
  收尾事件写 `finalError="Retry cancelled"`。
- **测试自己被默认值拖慢**：进程级测试用项目配置的 `base_delay_ms = 1` 把等待压到
  毫秒，只留一条用例真的等一次 2000 毫秒，用来证明默认基数没有被人改掉。

---

## 4. 与 Pi 的差异及取舍

| 编号 | 差异 | 取舍 |
|---|---|---|
| P-51 | 库层默认关闭，产品装配默认开启 | 两种调用方各有可预测的默认值 |
| P-122 | `[retry]` 写在 TOML 里，启动时读一次；上游用 `settings.json` 且运行时可改 | 本仓库没有设置管理器，与模型目录共用一份配置；运行中改文件不生效 |
| P-123 | 没有 RPC `set_auto_retry` / `abort_retry` 命令 | S28 只做装配；长驻客户端暂时不能按任务临时关掉重试 |
| P-124 | Provider 层不重试，没有 jitter 与 `Retry-After` 解析 | 分类器只看助手消息的错误文本，拿不到响应头；随机 jitter 会让离线断言不确定 |
| P-125 | REPL 用普通提示行，没有 Esc 打断退避的绑定 | 事件形状与上游协议一致；退避期间只能靠两次 Ctrl+C 退出 |

尚未做的部分包括按错误类型分别计数（Codex 的请求阶段与流阶段两个预算）、服务端
`Retry-After`，以及运行时开关与 Provider 级连接重试。这些都需要先给
`AssistantMessage` 或事件流补响应头信息，属于另一个切片的输入。

## 5. 如何验证

每条 pytest 命令都用 `TMPDIR` 指向工作区同级的新建目录。沙箱会拦截系统临时目录里
`pytest-of-root` 的创建，同一个临时根跑第二次也会得到 `FileExistsError`，原因写在
`docs/learning/032-session-context-status.md` §5。下面的命令都在仓库根执行。

### 5.1 本阶段测试

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s28-XXXXXX)" uv run pytest \
  packages/braid-coding-agent/tests/session/test_agent_session_retry.py \
  tests/cli/test_print_mode.py \
  packages/braid-coding-agent/tests/test_retry_settings.py \
  tests/cli/test_auto_retry.py -q
```

```text
59 passed in 11.55s
```

新增的两份测试单独跑：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s28-XXXXXX)" uv run pytest \
  packages/braid-coding-agent/tests/test_retry_settings.py tests/cli/test_auto_retry.py -q
```

```text
31 passed in 6.73s
```

31 条里有 17 条配置模型用例、14 条进程级用例。进程级用例把等待压到 1 毫秒，
只有 `test_default_base_delay_is_two_seconds` 真的等一次 2000 毫秒。

### 5.2 真实端点实测

`.env` 里的 `DEEPSEEK_API_KEY` 由 `uv run --env-file .env` 注入进程环境。
一次运行发 2 次真实请求，硬上限 5 次由 `MAX_REAL_REQUESTS` 在代理和用例里共同执行，
`--max-tokens 256` 压住输出成本。

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s28-XXXXXX)" \
  uv run --env-file .env pytest tests/cli/test_auto_retry_live.py -m network -q -s
```

```text
[live] 成功路径：真实请求 1 次，stopReason=stop，input=1662 output=31 回答='失败后自动再次尝试。'
.
[live] 重试路径：代理收到 2 次请求（首跳 503），真实转发 1 次，真实端点累计 2 次，stopReason=stop，input=1663 output=26 回答='失败后自动再次尝试。'
.
2 passed in 3.11s
```

第一条用例直接问 DeepSeek，断言事件流里没有 `auto_retry_*`，
`agent_end.willRetry` 为假，回答以 `stop` 结束。第二条用例让本地代理先回一次
503，第二次把同一份请求转发到 `https://api.deepseek.com/v1/chat/completions`，
请求头带 `.env` 注入的密钥，响应体按 SSE 逐块回写。断言包括
`auto_retry_start(attempt=1, maxAttempts=2, delayMs=1, errorMessage 含 503)` 与
`auto_retry_end(success=true)`，`willRetry` 序列 `[true, false]`，代理只转发 1 次、
转发时 `Authorization` 头与密钥一致，以及最终回答非空。真实端点不会稳定产出
503，第一跳由代理制造；第二次转发用的是 `.env` 的密钥与 CLI 的原始请求体，SSE
响应由真实端点返回。

### 5.3 反向实验

把 `build_session()` 里的 `retry_policy=retry_policy` 撤掉，装配回到 S28 之前的状态：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s28-XXXXXX)" \
  uv run pytest tests/cli/test_auto_retry.py -q
```

```text
9 failed, 5 passed in 4.44s
```

9 条正向用例全部变红，其中包括 JSON、REPL、RPC 三种入口与配置覆盖；
保持绿色的 5 条是 `--no-retry`、`--max-retries 0`、参数校验、`--help` 与
全局配置禁用这些负向用例。装配恢复后 14 条全绿。

### 5.4 全量测试与静态检查

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s28-XXXXXX)" uv run pytest -q
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s28-XXXXXX)" make verify
python3 ~/.workbuddy/skills/graphify-codebase/scripts/graph_status.py "$PWD"
```

```text
uv run pytest -q        1294 passed, 36 deselected in 58.87s
make verify             ruff check: All checks passed!
                        ruff format --check: 230 files already formatted
                        pyright: 0 errors, 0 warnings, 0 informations
                        pytest: 1294 passed, 36 deselected in 59.84s
graph_status.py         fresh: yes（6431 节点 / 19549 边）
```

图谱更新前是 6362 节点 / 19283 边、19 个源码文件比图谱新；`graphify update .`
复现 `[Errno 17] EEXIST`，按 `docs/learning/README.md` 的约定改用
`graphify extract . --code-only` 重建，之后 `tests/test_provenance.py` 的新鲜度断言通过。

### 尚未覆盖与已知限制

- 真实 503 / 429 无法在端点上确定性制造，恢复成功路径由本地代理首跳 503 加真实密钥转发覆盖。
- 没有 jitter、`Retry-After` 解析、请求阶段与流阶段分开的预算、运行时 RPC 开关，见 PARITY P-122 至 P-125。
- REPL 退避期间没有 Esc 打断的绑定，用户只能靠两次 Ctrl+C 退出。
- `max_retries` 与 S24 的 `max_requests_per_run` 是两份独立预算，前者没有折算进后者。
- 配置文件在启动时读一次，进程运行中改动不生效。
