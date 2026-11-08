# ppi — 用 Python 渐进式重建 Pi Agent Harness

以 [Pi](https://github.com/earendil-works/pi) 为唯一行为参照，用 Python 逐个切片重建一个
**编码 Agent Harness** 的完整主干。`./pi/` 是只读的 TypeScript 参考实现（1.4.0），不修改。

计划内的 20 个切片（S00–S20）已全部完成：5 个成员包、**1168 项离线测试**
（另有 27 项真实端点测试按约定默认跳过），`make verify` 全绿
（ruff + pyright strict + pytest）。

---

## 1. 项目介绍与基本功能

ppi 不是 Pi 的逐行翻译，而是把 Pi 的 Agent Harness 架构在 Python 生态里重建一遍：
uv workspace 上 5 个职责单一的包，自底向上是「模型边界 → Agent 内核 → 产品组装」，
外加两个独立能力包（MCP 客户端、终端差分渲染 UI）。每一层都带契约测试，事件顺序、
wire 格式、会话文件格式都有 golden fixture 钉住。

**目前已具备的功能**：

| 能力 | 说明 |
|---|---|
| 流式对话 | OpenAI 兼容端点（DeepSeek / OpenAI / Qwen / Moonshot / vLLM…）的 SSE 流式响应，text / thinking / toolCall 三类内容统一事件协议 |
| 工具闭环 | 助手发起工具调用 → 参数校验 → 执行（可并发）→ 结果消息回传 → 下一回合；失败一律变 `is_error` 结果，不抛穿循环 |
| 内建编码工具 | `read` / `write` / `edit`（diff/patch）/ `bash`（进程组）/ `grep` / `find` / `ls`，遵守 `.gitignore`，同路径修改串行；`edit` 严格按 UTF-8 解码、可传 `encoding` 改写 GBK 等文件，非 UTF-8 与含 NUL 的文件拒绝写入；大输出的完整内容按会话落盘（每会话留 20 个、7 天后清扫） |
| 有状态 Agent | 长期持有转录，支持 `steer`（运行中插入）、`follow_up`（停下接着跑）、`abort`、订阅事件 |
| 会话树 | 追加式 JSONL 树：分支、fork/clone、context_edit、跨版本迁移、按路径恢复；每个会话文件由 `<文件>.lock` 独占锁保护，第二个写入者直接报错 |
| 上下文压缩 | token 预算、安全切点（不落 toolResult）、LLM 摘要、压缩后重建转录 |
| 状态呈现 | `/status` 与 `/context` 给出上下文占用、压缩触发线与剩余空间、累计用量与费用；TTY 状态行、`get_state` 四组字段、`agent_settled.usage`、接近阈值时的 `context_warning` 事件 |
| 失败恢复 | CLI 默认对瞬时错误自动退避重试（3 次、2 秒起、60 秒封顶），`--no-retry` / `--max-retries N` 与 `[retry]` 配置可调整；配额、账单与认证错误快速失败，上下文溢出自动触发压缩 |
| 长任务护栏 | 回合上限（默认 200）、请求预算、连续相同工具调用拦截；三者都发 `loop_guard_triggered` 说明卡在哪一步 |
| 完成证据 | 改了文件却没跑验证命令时追问模型一次；最终回答随 `completion_evidence` 事件标记"未验证" |
| CLI 三模式 | `--print` 单发（每条提示各输出这一轮的回答）/ `--repl` 交互（slash 命令）/ `--mode json\|rpc` 协议通道；`SIGTERM` / `SIGHUP` 会取消在跑的 run、写完会话再退出（143 / 129）；管道读端关闭时安静退出（141） |
| 扩展机制 | 7 类钩子（提示词补丁、工具拦截、上下文注入等）+ Python 扩展文件装载 |
| MCP 客户端 | JSON-RPC 2.0、initialize 握手、tools/list + tools/call、超时/取消/进程组清理；配置驱动的 CLI 接入（`mcp__<服务器>__<工具>`、`/mcp`、`mcp_status`） |
| 终端差分渲染 | 最小 TUI 库：行 diff、宽字符测量、光标定位、CSI 2026 同步输出、resize 重排 |

---

## 2. Getting Started

环境要求：[`uv`](https://docs.astral.sh/uv/) ≥ 0.11，Python 3.12（`.python-version` 已指定，uv 会自动准备）。

```bash
uv sync          # 安装全部成员包（可编辑）+ 开发工具链
make verify      # lint + 格式 + 类型 + 全部离线测试
```

### 2.1 零 Key 离线跑通（30 秒）

faux Provider 是脚本化的假模型，整个栈不需要任何网络：

```bash
# 交互式 REPL（管道 stdin 时逐行驱动，真实终端里可直接对话）
uv run python -m pi_coding_agent.cli --repl --model faux/faux-1 \
    --script fixtures/scripts/repl.json --no-session

# RPC 模式：一行一条 JSON 命令
printf '%s\n' '{"id":"1","type":"get_state"}' '{"id":"2","type":"prompt","message":"你好"}' \
  | uv run python -m pi_coding_agent.cli --mode rpc --model faux/faux-1 \
      --script fixtures/scripts/hello.json --no-session
```

每个切片还有一条离线演示（共 20 条），例如：

```bash
uv run python examples/s06_tool_loop.py   # 工具闭环 + 三种失败路径
uv run python examples/s20_tui.py         # 差分渲染六幕演示
```

### 2.2 接真实模型

复制 `.env.example` 为 `.env` 填入 Key（DeepSeek / OpenAI 任一即可），凭证由
`uv run --env-file .env` 注入进程环境：

```bash
# 单发模式问一个问题（流式输出到终端）
uv run --env-file .env python -m pi_coding_agent.cli -p \
    --model deepseek/deepseek-flash "用一句话解释什么是差分渲染"

# 拉一次端点自己的模型清单，再进交互模式用 /models 看
uv run --env-file .env python -m pi_coding_agent.cli --repl --refresh-models
```

内置目录只有 DeepSeek 与 OpenAI 两组核对过官方文档的条目。接别的端点（Qwen、Moonshot、
本地 vLLM…）在 `~/.pi/agent/config.toml` 或 `<仓库>/.pi/config.toml` 里声明，不用改代码：

```toml
[providers.local]
base_url = "http://127.0.0.1:8000/v1"       # 免密端点省掉 env_key
env_key = "LOCAL_API_KEY"
discover = true                             # 允许 --refresh-models 拉它的 /models

[[providers.local.models]]
id = "qwen2.5-coder-32b"
context_window = 32768                       # 必填：压缩阈值按它算
max_tokens = 4096                            # 必填：请求体的输出上限
reasoning = true
thinking_levels = ["off", "low", "high"]     # 端点真正接受的档位
```

`/models` 会按"上下文窗口 · 输出上限 · 输入能力 · 思考档位"列出全部条目；`--model` 可以写
`provider/id`，也可以只写裸 id（在整份目录里找，命中多家就报错）。`--refresh-models` 拉到的
条目在 `/models` 里带 `· 端点刷新`，缓存落在 `~/.pi/agent/models-cache.json`，下次启动
离线复用。

同一份 `config.toml` 还管自动重试。CLI 默认对 503、429 这类瞬时错误以及断流故障
退避重试 3 次（2 秒起，逐次翻倍，封顶 60 秒）；配额和账单这类账户级错误直接交给用户，
认证错误与上下文溢出也一样。

```toml
[retry]
enabled = true
max_retries = 3
base_delay_ms = 2000
max_agent_delay_ms = 60000
```

全局文件先读，项目文件按字段覆盖，命令行 `--no-retry` 与 `--max-retries N` 最后生效。
编程调用方直接构造 `AgentSession` 时默认不重试，需要显式传 `RetryPolicy`。

### 2.3 Python API 三种深度

**① 直接用 Provider 流**（pi-ai 层，最薄）：

```python
import asyncio
from pi_ai import (
    Model, ModelCost, OpenAICompatConfig, OpenAICompatProvider,
    SimpleStreamOptions, TranscriptContext, UserMessage, TextDeltaEvent,
)

model = Model(id="deepseek-flash", name="DeepSeek V4.1 Flash", api="openai-completions",
              provider="deepseek", base_url="https://api.deepseek.com/v1",
              context_window=1_048_576, max_tokens=393_216,
              cost=ModelCost(input=0.15, output=0.6))
provider = OpenAICompatProvider(OpenAICompatConfig(base_url=model.base_url))

async def main() -> None:
    stream = provider.stream(
        model,
        TranscriptContext(messages=[UserMessage(timestamp=0, content="你好")]),
        SimpleStreamOptions(max_tokens=512),
    )
    async for event in stream:
        if isinstance(event, TextDeltaEvent):
            print(event.delta, end="", flush=True)
    message = await stream.result()   # 最终 AssistantMessage（含 usage/cost）

asyncio.run(main())
```

**② 有状态 Agent**（pi-agent 层，工具 + 队列 + 取消）：

```python
import asyncio

from pi_agent import Agent
from pi_ai import (
    Model, Models, OpenAICompatConfig, OpenAICompatProvider,
    SimpleStreamOptions, SystemMessage,
)

provider = OpenAICompatProvider(
    OpenAICompatConfig(base_url=model.base_url),
    provider_id=model.provider,
    env_keys=("DEEPSEEK_API_KEY",),
    models=(model,),
)
models = Models()
models.set_provider(provider)

agent = Agent(
    stream_fn=models.stream,
    model=model,
    messages=[SystemMessage(timestamp=0, content="你是一个编码助手。")],
    tools=[...],                                # AgentTool 列表（内建工具或 MCP 适配）
    stream_options=SimpleStreamOptions(max_tokens=8192),
)
agent.subscribe(lambda event: print(type(event).__name__))

async def main() -> None:
    await agent.prompt("把 README 里的错别字修掉")  # 运行中可 agent.steer(...) 插话
    await agent.wait_for_idle()

asyncio.run(main())
```

**③ AgentSession**（pi-coding-agent 层，产品级编排）：会话落盘、恢复、换模型、
压缩、扩展运行时。CLI 就是它的驱动器；编程接入见 `pi_coding_agent.session`，
用法示例见 `examples/s12_session.py`。

### 2.4 CLI 参数速查

```text
pi-py [options] [--] [@files...] [message...]
  -p, --print            单发模式：处理完提示就退出
  --repl                 交互模式（与 -p / --mode 互斥）
  --mode text|json|rpc   输出模式（text 默认；json=事件 JSONL；rpc=长驻协议）
  --model provider/id    模型（provider/id 或裸 id；目录见 ~/.pi/agent/config.toml）
  --provider NAME        提供商名（配合裸模型 id）
  --thinking LEVEL       off/minimal/low/medium/high/xhigh/max
  --max-tokens N         单次回答的输出 token 上限（默认取模型目录值；实测用它压成本）
  --max-turns N          单次 run 的回合上限（默认 200；超限以错误结束，写明用了几回合）
  --no-retry             关闭自动重试（默认开启，最多 3 次）
  --max-retries N        自动重试次数上限（默认 3，0 等于关闭）
  --session PATH         恢复指定会话文件（默认目录 ~/.pi/agent/sessions/）
  --no-session           不落盘
  --tools LIST           工具白名单（默认全部七个；可写 mcp__<服务器>__<工具>）
  --extension PATH       加载 Python 扩展文件（可重复）
  --mcp NAME             只启用指定的 MCP 服务器（配置文件里定义，可重复）
  --no-mcp               不连接任何 MCP 服务器
  --refresh-models       拉取 discover 端点的模型清单并写入缓存
  --script PATH          faux 响应脚本（testing-only）
```

REPL 内 slash 命令：`/help` `/model` `/mcp` `/status` `/context` `/compact` `/resume` `/clear`
`/quit`（别名 `?` `h` `q` `exit` `new` `models` `ctx`）。`/status` 显示全部状态，
`/context` 只显示上下文占用与压缩阈值。进程契约：stdout 永远是协议通道，
诊断走 stderr；SIGINT 取消当前 run（退出码 130）。

RPC `get_state` 在原有字段之外返回 `usage`、`context`、`cost`、`tools` 四组；
`--mode json` 的 `agent_settled` 带整段会话的累计 `usage`，客户端不必自己累加
`message_end`。

MCP 服务器写在 `~/.pi/agent/mcp.json`（全局）与 `<cwd>/.pi/mcp.json`（项目），
形状是其它 MCP 客户端共用的 `mcpServers` 对象：

```json
{
  "mcpServers": {
    "fake": { "command": "python", "args": ["fixtures/mcp/fake_server.py"], "timeout": 60 }
  }
}
```

服务器声明的工具以 `mcp__<服务器>__<工具>` 出现在模型面前，进程退出（`session_shutdown`）
时子进程一起关掉。远程（`url`）传输不在当前范围内，写进去会在读配置阶段报错。

模型目录写在 `~/.pi/agent/config.toml`（全局）与 `<cwd>/.pi/config.toml`（项目），
项目文件按字段覆盖全局文件与内置条目；`PI_CODING_AGENT_DIR` 可以把整个全局目录搬走。
写法见 §2.2。

---

## 3. 架构与关键设计

### 3.1 分层与依赖方向

```text
┌────────────────────────────────────────────────────────────────────┐
│ 接口层   print | json | rpc | repl（CLI 三模式两两互斥）            │
├────────────────────────────────────────────────────────────────────┤
│ 会话编排 AgentSession —— 生命周期、持久化、压缩、扩展运行时          │
├────────────────────────────────────────────────────────────────────┤
│ Agent 有状态封装 —— 转录、steering/follow-up 队列、订阅、abort       │
├────────────────────────────────────────────────────────────────────┤
│ Agent Loop 回合状态机 —— 请求准备 → 流式响应 → 工具 → 下一回合       │
├────────────────────────────────────────────────────────────────────┤
│ 模型边界 Models / Provider —— 注册、凭证、请求归一化、事件协议       │
├────────────────────────────────────────────────────────────────────┤
│ 持久化与能力 —— SessionManager | Tools | Compaction | Extensions | MCP │
└────────────────────────────────────────────────────────────────────┘
```

依赖是严格单向的：`pi_ai ← pi_agent ← pi_coding_agent ← CLI`，
`pi_mcp`、`pi_tui` 独立于内核（有子进程导入边界测试钉住）。每层只知道下一层，
工具依赖 `Operations` 协议而非真实文件系统，因此 SSH/容器实现可以替换进入。

### 3.2 一次请求的完整生命周期

```text
用户输入 → AgentSession.prompt（user 消息先落盘）
→ Agent.run → transform_context（裁剪/注入）→ convert_to_llm（过滤编码层消息）
→ StreamFn 发起 Provider 请求 → 流式返回 text / thinking / toolCall
→ assistant 消息完成，写入转录
→ 工具预检：查找 → 参数 JSON Schema 校验 → before_tool_call 钩子
→ 执行（并发），期间发 tool_execution_update
→ after_tool_call → 结果按 assistant 源顺序写成 toolResult 消息
→ finish_turn：还有工具结果 / steering / follow-up → 下一回合；否则 agent_end
→ AgentSession 持久化 → agent_settled
```

### 3.3 Event Stream 设计

事件流是整个 Harness 的中枢神经，核心决策有五条：

1. **失败是数据。** Provider 的 HTTP 错误、SSE 中断、缺 finish_reason、工具异常、
   参数校验失败——全部编码成 `ErrorEvent` / `is_error` 结果进流，**不抛异常**。
   调用方永远面对"流会正常结束"这个不变量；唯一的异常是"没有运行中的事件循环"。
2. **事件顺序是契约。** 每个切片的事件序列用 golden fixture（`fixtures/events/`、
   `fixtures/traces/`）锁住：UI、JSON 模式、RPC、测试消费的是同一套顺序，
   内部实现可以换，顺序不能变。
3. **取消是数据。** `CancelToken` 是一个只读标志位，顺着调用链传下去；取消后
   消息以 `stop_reason="aborted"` 收尾，已产生的部分内容保留在转录里。
4. **两层协议、一次归一。**
   - Provider 层（`AssistantMessageEvent`）：`start` → 每个内容块的
     `text_start/delta/end`、`thinking_start/delta/end`、`toolcall_start/delta/end`
     → `done | error`。不同 Provider 的线上格式在适配器里就地归一化
     （增量工具参数由流式 JSON 解析器边收边拼）。
   - Agent 层（`AgentEvent`）：`agent_start → turn_start → message_start →
     message_update* → message_end → tool_execution_start → tool_execution_update* →
     tool_execution_end → turn_end → … → agent_end`。UI 与 RPC 只消费这一层。
5. **事件流可等待。** `stream.result()` 返回最终 `AssistantMessage`（含 usage 与
   成本），不必自己从事件里拼装。

### 3.4 其他值得知道的设计

- **转录是事实来源。** 模型看到什么完全由 active 分支上的消息 + 系统消息重放决定，
  不维护"额外的历史摘要状态"；压缩产物也是转录里的普通消息。
- **工具执行并发、结果按源顺序。** 一批工具调用预检串行（可整批拦截/终止）、
  执行并发，事件按完成顺序发，但 toolResult 消息按 assistant 声明顺序生成——
  上下文顺序确定，重放才稳定。
- **会话是树，不是列表。** 追加式 JSONL：每条 entry 带父指针，分支/fork 零拷贝；
  恢复 = 从投影重建转录。
- **凭证链。** 显式传入 > 进程环境 > 配置文件 > 未配置（报 `ModelsError` 带错误码）；
  Key 在每次请求前解析，不是启动时读一次。
- **能力从边缘接入。** 扩展钩子（S18）让第三方代码介入内核、MCP 适配（S19）让外部
  进程变成工具，两者都不修改内核——内核对它们一无所知。
- **终端也是流。** `pi_tui` 的差分渲染把"重绘"变成帧间 diff：同状态二次渲染零字节，
  变更行滚出屏幕才退化为全量重绘（见 `examples/s20_tui.py`）。

---

## 4. Packages 一览

| 包 | 切片 | 职责 | 依赖 |
|---|---|---|---|
| `pi-ai` | S01–S04, S14 | 模型边界：消息协议与 wire 映射、事件流、faux/OpenAI 兼容 Provider、模型注册与凭证解析链、重试与溢出分类、工具参数校验 | 无 pi 依赖 |
| `pi-agent` | S05–S08 | Agent 内核：回合状态机、工具闭环（预检/并发/钩子）、有状态 Agent（订阅、steer/follow_up/abort/wait_for_idle） | pi-ai |
| `pi-coding-agent` | S09–S13, S15–S18, S25 | 产品组装：JSONL 会话树、七个编码工具、系统提示词分节、AgentSession、CLI 四模式、上下文压缩、扩展运行时、MCP 接入（配置/连接/工具适配） | pi-ai, pi-agent, pi-mcp |
| `pi-mcp` | S19 | MCP 客户端：JSON-RPC 2.0、握手、工具发现与调用、stdio 传输（stderr 截留、进程组清理）、结果到 LLM 内容块的映射 | pi-ai |
| `pi-tui` | S20 | 最小差分渲染终端 UI：宽度/换行/截断（ANSI 感知）、行 diff 渲染器、Text/Input/Loader/ScrollView/Container | 无（纯标准库） |

各包内部结构（源码在 `packages/<name>/src/<module>/`）：

- **pi_ai**：`types`（消息/内容块）· `wire`（JSON 往返）· `event_stream`（事件协议）
  · `providers/faux` + `providers/openai_compat` · `models` + `auth`（注册表/凭证链）
  · `retry` + `overflow` · `streaming_json`（增量工具参数）· `validation` · `transcript`
- **pi_agent**：`loop`（回合状态机）· `agent`（有状态封装）· `queues`（steering/follow-up）
  · `tools`（AgentTool 协议与执行器）
- **pi_coding_agent**：`session`（manager/projection/agent_session）· `tools`（七个工具
  + `operations` 协议）· `prompt`（系统提示词装载）· `compaction` · `messages`（编码层转换）
  · `modes`（print/json/repl/rpc）· `extensions`（api/runner）· `render`（行式流渲染）
- **pi_mcp**：`protocol`（JSON-RPC）· `types` · `content` · `transports`（stdio）· `client`
- **pi_tui**：`layout`（宽度/换行）· `renderer`（差分渲染）· `components`

---

## 5. 测试与验证

```bash
make verify      # ruff check / ruff format --check / pyright (strict) / pytest，当前 1208 passed
uv run pytest -q # 只跑测试（默认离线）
```

- 测试金字塔：单元（解析/截断/diff）→ 契约（golden fixture）→ 集成（faux 驱动
  AgentSession）→ 端到端（子进程跑 CLI/RPC）。
- 真实端点测试带 `@pytest.mark.network`，默认跳过；显式运行：

```bash
uv run --env-file .env pytest tests/test_mcp_live.py -m network -q -s
uv run --env-file .env python examples/s20_tui.py --model deepseek/deepseek-chat --prompt "你好"
```

⚠️ `bash` 等工具一旦执行，以当前用户权限直接运行命令；本项目不内置沙箱，
需要隔离请用容器或受限 `Operations` 实现。

---

## 6. 仓库结构

```text
pyproject.toml            uv workspace 根 + 全部工具配置（ruff/pyright/pytest）
packages/                 五个成员包（见上表）
examples/                 s01–s20：每个切片一条可离线运行的演示命令
tests/                    跨包契约：导入边界、CLI 端到端、MCP live
fixtures/                 golden：消息 wire、事件序列、SSE 录制、会话脚本、MCP 假服务端
docs/learning/            000–022：每个切片的学习文档（含与 Pi 的差异记录）
PARITY.md                 与 Pi 的行为差异台账（P-01…P-82）
PLAN.md                   重构路线图（切片划分、契约、十二个关键机制）
pi/                       Pi 1.4.0 只读快照（参考实现，不修改）
Makefile                  verify / test / lint / fmt
```

深入学习建议：先读 `PLAN.md` §1（架构地图）建立全景，再按 `docs/learning/README.md`
的索引读各切片文档——每份都有"与 Pi 的差异"和"如何验证"两节，写的是真实跑过的
命令与输出。
