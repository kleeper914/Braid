# S46 可观测性与审计

让一次运行能回答四个问题：模型看到了什么、调用了什么工具、谁批准了什么、花了
多少 token 与钱。落地形态是统一字段的结构化日志、按 run 生成的 span 树、
权限决策审计记录，以及会话目录里的旁路汇总文件。OpenTelemetry 风格的导出接口
默认关闭，观测数据不外发。

## 1. 改动前的现状与流程

改动之前，Braid 只有两种"事后能看的东西"：

| 载体 | 内容 | 缺口 |
|---|---|---|
| JSON/RPC 事件流 | `AgentEvent` / `SessionEvent` 的顺序 | 只送给当前订阅者，进程退出就没了；没有统一字段与 trace id |
| 会话 JSONL | 消息、`model_change`、`usage` 条目 | 有 token 数，没有"哪条规则拒绝了哪个路径"；usage 分散在每条助手消息里 |

`codex` 用 OpenTelemetry 记录提示、审批、工具结果与网络决策，`claude code` 有会话
日志与 hooks 生命周期，`opencode` 有服务端事件与会话库。Braid 缺的具体是 roadmap
`2026-10-30-maturity-roadmap.md` 第 583-594 行列出的六项：结构化字段、trace/span、
工具耗时与失败率、权限决策审计、请求级 usage/费用汇总、OTel 导出接口。

关键约束：stdout 是 print/json/rpc 的协议通道，日志只能走 stderr；会话树的最后一条
必须是助手消息（恢复时据此判断"聊到哪一句"），审计条目不能追加到树尾。

## 2. 本次改动的 Python 文件映射

### 新包 `braid_coding_agent/observability/`

| 文件 | 作用 |
|---|---|
| `settings.py` | `ObservabilitySettings`：`enabled`、日志级别/格式、`otel_enabled`、`export_jsonl` |
| `redaction.py` | `Redactor`：已知秘密值、敏感键名、密钥形状三层过滤；`redact_mapping` |
| `spans.py` | `Span` / `SpanTree` / `SpanTreeBuilder`：把会话事件折成 run→turn→(model|tool) 的树 |
| `audit.py` | `AuditRecord` / `AuditLog` / `permission_audit`：权限决策的最小充分记录 |
| `exporter.py` | `SpanExporter` 协议与 noop / 内存 / JSONL 三种实现 |
| `logging_setup.py` | `ObservabilityLogger`：六个统一字段、text/JSON 双格式、stderr 出口 |
| `collector.py` | `ObservabilityCollector`：订阅会话事件、接权限判定、汇总用量、写旁路文件 |
| `__init__.py` | 汇总导出 |

### 接线

| 文件 | 改动 |
|---|---|
| `config.py` | 新增 `[observability]` 段、顶层键白名单、`_merge_observability`、`AgentConfig.observability` |
| `cli.py` | `--log-format` / `--log-level`，CLI 覆盖配置，装配导出器与秘密清单；USAGE 更新 |
| `assembly.py` | `AssemblyOptions` 增加观测设置/导出器/秘密值，`build()` 为每个会话造收集器 |
| `session/agent_session.py` | 新增 `observability` 构造参数与属性；`prompt()` 开头 `begin_run`，`_run()` 收尾 `finish_run`，`_dispatch` 转发事件，工具钩子回传权限判定 |
| `modes/repl.py` | `_cmd_status` 增加 `_show_observability`：trace id、run id、span 数、最近拒绝 |

### 取舍

**审计写旁路文件，不进会话树。** 会话树的叶子指针代表"当前对话末端"，追加一条
`custom` 汇总会让末条不再是助手消息，破坏恢复与多个既有契约（例如护栏测试断言
末条是带 `errorMessage` 的助手消息）。改为写
`<session_dir>/observability/<session_id>.audit`，每行一条 JSON，与会话同目录、
同 id、一起归档，又不进模型上下文。扩展名用 `.audit` 是为了避开测试与工具里
`*.jsonl` 的会话文件枚举。

**日志不走 stdlib logging 的全局配置。** 直接写 stderr 的一个轻量 logger，避免
`basicConfig` 影响第三方库，也避免与已经按 stderr 打印诊断的 CLI 契约打架。

**导出接口是协议，不是依赖。** `SpanExporter` 的方法形状对齐 OTel SDK，调用方可以
在应用启动时注入自己的实现；默认 `NoopSpanExporter`，`otel_enabled=true` 但没注入
实现时仍然是 noop，观测绝不静默外发。

**过滤在观测层，不在执行层。** 工具参数要照原样交给执行层；`Redactor` 只作用于
写向 stderr 的日志与审计记录。已知秘密值来自 `config.providers` 的 `env_key` 环境
变量与静态 `api_key`，加上 `sk-` / `ghp_` / PEM 等形状规则。

## 3. 提炼出的 Agent 知识

- **可观测性是事件流的只读投影。** 内核已经发出完整的 `AgentEvent`，会话层再发
  `SessionEvent`；观测器订阅后者即可建 span 树，无需改动循环，也不会漏掉重试与
  压缩续跑（它们都体现在事件里）。把观测做成"再发一遍事件"会导致顺序漂移。
- **run 边界要显式。** 事件本身没有 run_id；一次用户输入到 `agent_settled` 才算一
  个 run。在 `prompt()` 与 `_run()` 的收尾各放一个边界，比给每个事件补 id 简单，
  且与用户心智（一次提问 = 一条 trace）一致。
- **usage 只有一个事实来源。** 汇总从 `message_end` 的助手消息累加，旁路文件写同一
  份数据，日志里的 `run_summary` 打印同一份数据。三处一致是测试能断言的前提；
  复制三份独立计算迟早会漂移。
- **审计要最小充分。** 记规则、路径、范围、原因、批准来源就够了；完整工具参数与
  环境变量既不必要又危险。`PermissionDecision` 负责判定，`permission_audit` 负责
  抽取，两者解耦，权限引擎不需要知道观测层的存在。
- **安全默认值失败关闭。** 导出默认 noop；没有 exporter 实现时不外发；过滤器命中
  敏感键名时整体替换值。可观测性本身不能成为新的泄漏面。

## 4. 验证命令与真实结果

最小相关测试：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/obs-XXXXXX)" \
  uv run pytest packages/braid-coding-agent/tests/observability -q
# 26 passed in 0.33s
```

CLI 端到端（faux，验证 stdout 干净、stderr 是结构化日志）：

```bash
BRAID_AGENT_DIR=<tmp>/agent uv run python -m braid_coding_agent.cli -p \
  --model faux/faux-1 --script fixtures/scripts/hello.json \
  --no-session --no-context-files --log-format json --log-level INFO "你好"
# stdout: 你好！我是 Braid 的 faux 模型。
# stderr: run_start / model_usage / run_summary 三行 JSON，各带六个统一字段
```

真实端点（预算 2 次，硬上限 5）：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/live-XXXXXX)" \
  uv run --env-file .env pytest tests/cli/test_observability_live.py -m network -q -s
# [live] 请求数 2/5，观测字段、span 汇总与 usage 一致，API Key 未泄漏
# 1 passed in 1.66s
```

全量验证：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/verify-XXXXXX)" make verify
# 2315 passed, 4 skipped, 64 deselected in 272.13s
# ruff check / ruff format --check / pyright 全部通过
```

## 5. 尚未覆盖的场景与已知限制

- span 树目前是进程内对象，只在 `finish_run` 时整体交给 exporter；没有实时流式
  导出，也没有跨会话关联（父会话与子代理各有自己的 trace id）。
- `AuditLog` 是有界环形缓冲（默认 200 条），只服务于 `/status` 的最近错误展示；
  完整历史要看旁路 `.audit` 文件。
- OTel 导出只定义了接口，没有内置 OTLP 传输；真正对接需要调用方注入 exporter。
- 敏感过滤是"已知值 + 形状"的启发式，无法覆盖任意未知的凭证格式；新增 provider
  时应确认其密钥形状是否需要补进 `_SECRET_PATTERNS`。
- 旁路汇总文件目前只在会话落盘（`--session` 且非 `--no-session`）时写入；内存
  会话只在内存里保留 span 树与用量，供 `/status` 读取。
