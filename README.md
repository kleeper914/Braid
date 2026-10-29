# ppi — 用 Python 渐进式重构 Pi（Agent Harness）

以 [Pi](https://github.com/earendil-works/pi) 为唯一行为参照，用 Python 逐个切片重建 Agent Harness 主干。
`./pi/` 是只读的 TypeScript 参考实现（1.4.0），**不修改、不提交**。

## 快速开始

```bash
uv sync          # 按 uv.lock 安装：三个成员包（可编辑）+ 开发工具链
make verify      # ruff check / ruff format --check / pyright / pytest
make test        # 只跑测试（默认离线，排除 network 标记）
```

要求：`uv` ≥ 0.11，Python 3.12（`.python-version` 已指定，uv 会自动使用或下载）。

## 工作区布局

```text
pyproject.toml            uv workspace 根（非包）+ 全部工具配置
packages/pi-ai/           模型边界：消息协议、事件流、Provider
packages/pi-agent/        Agent 内核：回合状态机、工具执行、有状态 Agent
packages/pi-coding-agent/ 产品组装：会话、编码工具、提示词、CLI
packages/pi-mcp/          MCP 客户端：JSON-RPC、握手、tools/call
packages/pi-tui/          最小差分渲染终端 UI（S20 方案 A）
tests/                    跨包契约（冒烟、导入边界、CLI 端到端）
fixtures/                 离线 golden：消息 wire 样本、事件序列、SSE 录制
examples/                 每个切片一条可离线运行的演示命令
docs/learning/            每个切片的学习文档（从 000 基线读到当前）
```

依赖方向是单向的，不允许反向引用：

```text
pi_ai  ←  pi_agent  ←  pi_coding_agent
```

## 怎么读这个项目

1. `PLAN.md` —— 重构路线图（切片划分、契约、里程碑）。
2. `docs/plan-review.md` —— 对路线图的对账与已知问题。
3. `docs/learning/` —— 每完成一个切片就多一份文档，先读索引。

## 注意

进度（PLAN §10.3）：

- [x] S00 工程骨架
- [x] S01 协议类型
- [x] S02 事件流 + Faux
- [x] S03 OpenAI-compatible
- [x] S04 模型/凭证
- [x] S05 最小 Loop
- [x] S06 工具闭环
- [x] S07 并行/钩子
- [x] S08 有状态 Agent
- [x] S09 会话树
- [x] S10 编码工具
- [x] S11 提示词/装载
- [x] S12 AgentSession
- [x] S13 CLI
- [x] S14 重试/溢出
- [x] S15 压缩
- [x] S16 REPL
- [x] S17 RPC
- [x] S18 扩展
- [x] S19 MCP
- [x] S20 TUI（可选）

现在已经可用的是 `pi_ai.types` / `pi_ai.wire`（消息读写与提示词重放）、
`pi_ai.event_stream`（异步事件流）、`pi_ai.providers.faux`（脚本化 Provider）、
`pi_ai.providers.openai_compat`（真实 SSE 端点：DeepSeek/Qwen/Moonshot/vLLM）、
`pi_ai.models` + `pi_ai.auth`（模型注册、凭证解析、两种流入口）、
`pi_ai.validation`（工具参数校验）与 `pi_agent`（Agent Loop：一次 prompt 的完整事件序列，
失败与取消都以消息收尾；工具批次预检串行、执行并发，结果按源顺序作为 `toolResult` 消息
送回模型，`before_tool_call` / `after_tool_call` 可以拦截与改写，整批 `terminate` 时提前结束；
`pi_agent.Agent` 是长期存在的有状态封装：持有转录、可被订阅、`steer` / `follow_up` 排队注入、
`abort` 取消、`wait_for_idle` 等到 `agent_end` 的订阅者全部完成）；
`pi_coding_agent.session`（追加式 JSONL 会话树：分支、压缩、context_edit、fork/clone、v1→v3 迁移）；
`pi_coding_agent.tools`（七个编码工具：`read` / `write` / `edit` / `bash` / `grep` / `find` / `ls`，
依赖 `FileOperations` / `ShellOperations` 协议，遵守 `.gitignore`，同一路径的修改串行执行）；
`pi_coding_agent.messages`（编码层 `convert_to_llm`：custom / 两类摘要 → user 消息）；
`pi_coding_agent.session.AgentSession`（会话编排：用户消息先落盘、助手消息在 `message_end` 落盘、
恢复时从投影重建转录、模型与思考级别写成可重放的条目、`agent_settled` 等会话级事件）；
`pi_coding_agent.render`（行式渲染：按显示宽度折行、流式追加、思考折叠、工具状态行与摘要、
`message_end` 权威校正）；
`pi_coding_agent.modes.repl`（交互式 REPL：`prompt_toolkit` 行编辑/历史/补全、slash 命令、
两级 Ctrl+C、`/resume` / `/clear` 换会话）；
`pi_coding_agent.modes.rpc`（RPC 模式：stdin/stdout 的 JSONL 命令-响应-事件协议，
10 个命令覆盖提示、排队、取消、状态、模型、思考级别、压缩与换会话）；
`pi_tui`（最小差分渲染终端 UI：ANSI 感知的宽度/换行/截断、行 diff + 光标定位 +
CSI 2026 同步输出 + resize 重排，Text/Input/Loader/ScrollView/Container 五个组件，
零第三方依赖）。

```bash
uv run python examples/s01_wire.py      # 13 份消息 fixture 的往返演示（离线）
uv run python examples/s02_stream.py    # 脚本化流式响应：事件序列 + 取消 + golden 对拍（离线）
uv run python examples/s03_stream.py --fixture fixtures/sse/tool_single.sse
                                        # 用录制的 SSE 驱动真实 Provider：请求体 + 事件 + golden 对拍（离线）
uv run python examples/s04_models.py    # 注册表、凭证优先级、能力钳制（离线）
uv run python examples/s05_text.py      # 最小 Agent Loop：事件序列 + golden 对拍 + 失败/取消（离线）
uv run python examples/s06_tool_loop.py # 工具闭环：调用 → 结果消息 → 第二回合 + 三种失败 + 截断（离线）
uv run python examples/s07_parallel.py  # 并发执行、两个钩子、terminate 早停（离线）
uv run python examples/s08_steering.py  # 有状态 Agent：steering / follow-up 的注入时机、空闲点、取消（离线）
uv run python examples/s09_session.py   # 会话树：懒落盘、分支、压缩投影、fork/clone、重载（离线）
uv run python examples/s10_tools.py     # 七个编码工具：截断提示、diff/patch、进程组、忽略规则（离线）
uv run python examples/s12_session.py   # AgentSession：落盘、恢复、换模型、提示词补丁 + golden 对拍（离线）
uv run python -m pi_coding_agent.cli --repl --model faux/faux-1 \
    --script fixtures/scripts/repl.json --no-session
                                        # 交互式 REPL：stdin 是管道时逐行驱动；真实终端里可直接对话

printf '%s\n' '{"id":"1","type":"get_state"}' '{"id":"2","type":"prompt","message":"你好"}' \
  | uv run python -m pi_coding_agent.cli --mode rpc --model faux/faux-1 \
      --script fixtures/scripts/hello.json --no-session
                                        # RPC：一行一条 JSON 命令；关掉 stdin 即退出

uv run python examples/s20_tui.py       # 差分渲染六幕：流式差分/幂等/resize/宽字符/光标/滚动（离线）
```

真实端点的冒烟测试需要显式开启（默认离线，见 `pyproject.toml` 的 `addopts`）：

```bash
uv run --env-file .env pytest packages/pi-agent/tests/test_agent_loop_live.py -m network -q
uv run --env-file .env pytest packages/pi-agent/tests/test_agent_loop_tools_live.py -m network -q -s
uv run --env-file .env pytest packages/pi-agent/tests/test_agent_loop_parallel_live.py -m network -q -s
uv run --env-file .env pytest packages/pi-agent/tests/test_agent_state_live.py -m network -q -s
uv run --env-file .env pytest packages/pi-coding-agent/tests/session/test_session_live.py -m network -q -s
uv run --env-file .env pytest packages/pi-coding-agent/tests/tools/test_tools_live.py -m network -q -s
uv run --env-file .env pytest tests/cli/test_rpc_live.py -m network -q -s
```

`bash` 类工具一旦实现，将以当前用户权限直接执行命令；本项目不内置沙箱。
