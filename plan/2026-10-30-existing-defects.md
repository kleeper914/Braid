# 已有功能缺陷与修复切片

> 检查日期：2026-10-30  
> 检查范围：S00–S20 已交付代码、测试、学习文档、PARITY 台账与 CLI 实际进程行为  
> 证据来源：当前仓库源码、离线测试、只读进程检查；本文不引用未完成的外部审查结果  
> 状态：S21–S34 已修复

## 检查基线

```bash
make -C /Users/roy/Workspace/ppi verify
```

实际结果：

```text
uv run ruff check .             All checks passed!
uv run ruff format --check .    190 files already formatted
uv run pyright                  0 errors, 0 warnings, 0 informations
uv run pytest -q                1002 passed, 17 deselected in 22.26s
```

REPL 状态命令检查：

```bash
printf '%s\n' '/models' '/status' '/context' '/quit' | \
uv run python -m braid_coding_agent.cli --repl \
  --model faux/faux-1 --script fixtures/scripts/repl.json --no-session
```

关键输出：

```text
模型目录：
· * faux/faux-1
· 用 /model <provider/id> 切换
· [错误] 未知命令：/status（输入 /help 查看可用命令）
· [错误] 未知命令：/context（输入 /help 查看可用命令）
```

静态检查与离线测试稳定。缺陷集中在产品装配、真实端点参数、状态呈现、长任务护栏、MCP 接线、文件边界与进程生命周期。测试目前大量验证库层契约，较少验证“用户从 CLI 得到的完整产品行为”。

## 切片清单

| 切片 | 优先级 | 缺陷 | 主要位置 |
|---|---|---|---|
| S21 | P0 | `EventStream.result()` 在已挂起后收到终态事件不唤醒 | `braid_ai/event_stream.py` |
| S22 | P0 | CLI 不加载 `AGENTS.md` / `CLAUDE.md`，项目规则没有进入模型 | `braid_coding_agent/cli.py` |
| S23 | P0 | 真实模型输出上限固定为 200 token | `braid_coding_agent/cli.py` |
| S24 | P0 | 回合循环没有步数上限、重复调用护栏与完成证据检查 | `braid_agent/loop.py` |
| S25 | P0 | MCP 客户端没有接入 CLI 与 AgentSession | `braid_mcp`、`cli.py` |
| S26 | P1 | CLI 只注册 faux 与 DeepSeek，模型目录不可配置 | `braid_coding_agent/cli.py` |
| S27 | P1 | 没有上下文占用、成本与会话状态命令 | REPL、RPC |
| S28 | P1 | 产品装配没有启用自动重试 | `cli.py`、`agent_session.py` |
| S29 | P1 | `edit` 会把非 UTF-8 文件改写成替换字符 | `tools/edit.py` |
| S30 | P1 | 会话文件没有跨进程锁，RPC 缺少 SIGTERM 收尾 | `session/manager.py`、`modes/rpc.py` |
| S31 | P2 | 终端输出存在并发状态行、多文本块、BrokenPipe 与多提示输出缺口 | `render/stream.py`、`print_mode.py` |
| S32 | P2 | bash 完整输出临时文件只关闭不清理 | `tools/output_accumulator.py` |
| S33 | P2 | 工程追溯信息落后：上游 SHA 缺失，graphify 索引比源码旧 | `docs/learning`、`graphify-out` |

优先级含义：P0 直接影响真实任务能否完成；P1 影响可用性与数据安全；P2 影响边缘场景、维护成本与长期运行整洁度。

## S21 EventStream 终值唤醒缺陷

### 现象与证据

`EventStream.result()` 先检查 `_has_result`，再在未关闭时等待 `_closed`：

- `packages/braid-ai/src/braid_ai/event_stream.py:142-153`
- `packages/braid-ai/src/braid_ai/event_stream.py:166-170`

生产者只 `push(终态事件)`、不调用 `end(result)` 时，`push()` 会执行 `_resolve_result()`，但不会置位 `_closed`。已经挂起的 `result()` 继续等待 `_closed`，永久不醒。

学习文档已经记录了可复现结果与建议修复：

- `docs/learning/004-event-stream-design.md:554-610`
- `docs/learning/README.md:38-40` 仍把它标为待修缺陷

当前生产者都成对执行“推终态事件 + `end(final)`”，所以现有测试没有暴露这条路径。库层契约允许“`done` 是语义终止、`end()` 是兜底”，缺陷真实存在。

### 影响

任何第三方 Provider 或扩展实现只推终态事件时，`await stream.result()` 会变成静默死锁。S19 的 MCP 适配层、后续子代理与外部 Provider 都可能成为新的调用方。

### 修复方案

1. 在 `_resolve_result()` 中同步置位 `_closed`，或将内部事件改名为 `_result_ready`，在 `end()` 与 `_resolve_result()` 两处置位。
2. 增加回归测试：先创建 `result()` 任务，再只 `push` 终态事件，断言 `asyncio.wait_for(..., 0.1)` 返回结果。
3. 保持 `StreamEndedWithoutResult` 行为不变：关闭且无结果时仍然抛错。
4. 更新 `docs/learning/004-event-stream-design.md` 与 `docs/learning/README.md`，移除“待修缺陷”表述。

### 验收

```bash
uv run pytest packages/braid-ai/tests/test_event_stream.py -q
uv run pytest -q
```

新增测试必须覆盖“result 已挂起后收到终态事件”的路径。

### 修复记录（2026-10-30 完成）

1. `_closed` 改名 `_settled`，语义为“终值已定稿”；`_resolve_result()` 与 `end()` 两处都置真。
2. `result()` 改为等待 `_settled`，不再看 `_done`；`StreamEndedWithoutResult` 行为不变。
3. `push()` 终态分支在投递之后调 `_wake_waiters()`：其余已挂起的消费者收到哨兵。
   这一条与第 1、2 条同属一个不变量：`_done` 为真后不再有事件，挂着的等待者必须被放行。
4. 新增 4 条离线回归用例与 1 个真实端点实测文件（2 次请求，硬上限 3）。
5. 学习文档 `docs/learning/023-event-stream-settlement.md`，并回填 `004` 的 §0/§1.4/§2/§3.3/§3.4/§3.6/§3.8–§3.10/§4.5/§6/§7/§8/§9 与 `README.md`。

验证结果：

```text
uv run pytest packages/braid-ai/tests/test_event_stream.py -q   21 passed
uv run pytest -q                                             1006 passed, 19 deselected
make verify                                                  ruff / format / pyright 全通过
uv run --env-file .env pytest packages/braid-ai/tests/test_event_stream_live.py -m network -q -s
                                                             2 passed（真实 DeepSeek，2 次请求）
```

## S22 CLI 不加载项目上下文文件

### 现象与证据

项目已经实现了完整的上下文文件发现与预算逻辑：

- `packages/braid-coding-agent/src/braid_coding_agent/prompt/context_files.py:43-53` 定义候选名
- `context_files.py:85-124` 实现全局、父目录、当前目录的收集顺序
- `system_prompt.py:139-145` 渲染 `project_context` 节

CLI 装配 `PromptBuilder` 时没有传 `context_files`：

- `packages/braid-coding-agent/src/braid_coding_agent/cli.py:653-661`

搜索结果显示，`load_project_context_files` 只在示例与测试中使用，没有任何 CLI 调用点。

### 影响

用户在仓库里维护的 `AGENTS.md` 与 `CLAUDE.md`，连同编码规范、测试命令和架构约束都不会进入模型。模型只能依赖极简系统提示词与工具说明理解项目，需求理解和约束遵守能力明显受损。当前仓库自身就有 `AGENTS.md`，CLI 实际没有读取它。

### 修复方案

1. 在 `run_cli()` 解析 `cwd` 后调用 `load_project_context_files(cwd, agent_dir=~/.braid/agent)`。
2. 把结果传入 `PromptBuilder(context_files=...)`，空会话基线自动带上 `project_context` 节。
3. 增加 `--no-project-context`，用于调试与最小上下文场景。
4. 增加 `--append-system-prompt`，复用 `PromptBuilder.append_system_prompt`。
5. 配置文件实现后，把禁用开关与额外指令文件并入同一配置模型，避免 CLI 参数与配置出现两套优先级。

### 验收

1. 在临时目录写入 `AGENTS.md`，用 faux 运行 CLI 并落盘会话。
2. 会话文件第一条系统消息的 `sections.project_context` 包含该文件路径与正文。
3. 父目录与当前目录同时存在规则时，渲染顺序为全局、外层、当前目录。
4. `--no-project-context` 时该节不存在。
5. CLI 端到端测试断言 faux 收到的请求文本包含规则内容。

### 修复记录（2026-10-30 完成）

1. `run_cli()` 解析 `cwd` 后调用 `load_project_context_files(cwd, agent_dir=~/.braid/agent)`，
   结果传入 `PromptBuilder(context_files=...)`。空会话的 `baseline()` 自动带上
   `project_context` 节，恢复会话时由 `patch_for` 补发只含该节的系统消息。
2. 新增 `--no-context-files`（别名 `-nc`、`--no-project-context`）。上游名为主，
   计划里的名字作为别名接受，三个写法指向同一个布尔值。
3. 新增可重复的 `--append-system-prompt`：取值是已存在的文件时读正文（去 BOM），
   否则当字面文本；多次给出按 `\n\n` 拼进 `addendum` 节，排在 `project_context` 之前。
   读文件失败直接报错退出（上游是警告后退回原字符串，差异记 PARITY P-86）。
4. `_agent_dir()` 抽出 `~/.braid/agent`，`_history_path()` 复用它；全局目录暂不可配置
   （PARITY P-84），运行中不重读文件（P-85），`--system-prompt` 未实现（P-87）。
5. 新增 `tests/cli/test_project_context.py`（12 条进程级用例，其中第一条把落盘分节用
   `system_message_text` 渲染回请求文本，覆盖验收第 5 条）与
   `tests/cli/test_project_context_live.py`（3 次真实请求，硬上限 5）。
6. 学习文档 `docs/learning/024-project-context-in-cli.md`，索引与 PARITY P-83–P-87 同步。

验证结果：

```text
uv run pytest tests/cli/test_project_context.py -q        12 passed
uv run pytest -q                                          1017 passed, 20 deselected
make verify                                               ruff / format / pyright 全通过
uv run --env-file .env pytest tests/cli/test_project_context_live.py -m network -q -s
                                                          1 passed（3 次请求）
```

反向实验：把装配改回 `context_files = []`，6 条正向用例全红、6 条负向用例保持绿色。

## S23 真实模型输出上限固定为 200 token

### 现象与证据

`MAX_OUTPUT_TOKENS = 200` 写在 CLI：

- `packages/braid-coding-agent/src/braid_coding_agent/cli.py:182-183`

所有真实端点的 Agent 都使用它：

- `cli.py:685-692`

DeepSeek 模型目录声明 `max_tokens=8192`：

- `cli.py:185-197`

请求构造规则是“调用方给了 `options.max_tokens` 就优先使用”：

- `packages/braid-ai/src/braid_ai/providers/openai_compat.py:688-692`

### 影响

真实模型超过 200 token 的回答会以 `stop_reason="length"` 结束：

- text 模式输出截断告警并返回退出码 1（`modes/print_mode.py:120-123`）
- REPL 显示“回答被输出长度上限截断”（`render/stream.py:449-450`）
- 工具调用批次会被整体拒绝执行（`braid_agent/loop.py:384-394`）

这个数值来自早期真实实测的费用保护，现在变成了产品默认上限。用户没有任何参数可以调整它。

### 修复方案

1. 删除产品默认值 200，真实模型默认使用 `model.max_tokens`。
2. 增加 `--max-tokens N`，显式参数覆盖模型目录。
3. 测试与演示需要压低输出时显式传入 `--max-tokens` 或使用专门的测试配置。
4. 保留摘要请求“不设 `max_tokens`”的行为，压缩摘要仍使用模型输出上限。
5. 请求构造测试增加两条断言：默认取 `model.max_tokens`，显式参数优先。

### 验收

```bash
uv run pytest packages/braid-ai/tests/providers/test_openai_compat.py \
  tests/cli/test_print_mode.py -q
```

用 faux 事件流验证 `--max-tokens 128` 会传进 `SimpleStreamOptions.max_tokens`，无参数时使用模型目录值。

### 修复记录（2026-10-30 完成）

1. 删除 `MAX_OUTPUT_TOKENS`。装配改为 `SimpleStreamOptions(max_tokens=args.max_tokens)`，
   `None` 表示不设上限，请求体取模型目录的 `max_tokens`（DeepSeek 8192、faux 16384）。
2. 新增 `--max-tokens N`：只接受正整数，缺值/0/负数/小数都在解析阶段失败退出；
   帮助文本与 README 参数速查同步。
3. 请求构造的默认值语义写进 PARITY P-88（上游不发该字段、由服务端定，本仓库发目录值）。
4. 截断判定补齐第二半：`Agent.stream_options` 只读访问器 +
   `AgentSession._is_output_truncation`。调用方显式给了预算时，`length` 停算预算命中，
   不再触发"压缩 + 续跑"（P-90）。没有这一条，压低预算的每次长回答都会多花一次
   摘要请求，最后报"截断恢复失败"。
5. faux 脚本通道新增 `{"echo_max_tokens": true}` 步骤（testing-only），
   配 `fixtures/scripts/echo_max_tokens.json`：把收到的预算写进回答，
   让"参数是否到达 Provider 选项"在进程边界上可见。
6. 测试：`tests/cli/test_max_tokens.py`（6 条进程级）、
   `tests/cli/test_max_tokens_live.py`（2 次请求，硬上限 3）、
   `test_openai_compat.py` 新增 2 条请求体断言、会话层新增 2 条预算判定用例
   （钩子路径与内建压缩路径各一条）。
7. 学习文档 `docs/learning/025-max-output-budget.md`；索引、PARITY P-88–P-90、
   `015` §2.2 与 `.env` 模板里的过时表述、`test_rpc_live.py` 的预算说明同步更新。

验证结果：

```text
uv run pytest tests/cli/test_max_tokens.py -q      6 passed
uv run pytest -q                                   1028 passed, 22 deselected
make verify                                        ruff / format / pyright 全通过
uv run --env-file .env pytest tests/cli/test_max_tokens_live.py -m network -q -s
                                                   2 passed（2 次请求）
```

真实端点：默认预算下同一提示产出 891 个输出 token（旧上限下只能是 200 与 `length`）；
`--max-tokens 120` 时 `usage.output` 精确为 120、`stopReason=length`、text 模式退出码 1。

反向实验：装配改回 `max_tokens=200` 时 3 条 CLI 用例变红；撤掉预算判定时 2 条会话用例变红
（其中内建路径直接报出多出来的 `CompactionStartEvent(reason='overflow')`）。

## S24 长任务没有护栏与完成证据检查

### 现象与证据

回合循环是无限 `while True`：

- `packages/braid-agent/src/braid_agent/loop.py:322-431`

循环退出只依赖四类语义事件：模型停止、错误或取消、钩子要求结束、整批工具要求终止。没有：

- 单次 run 的最大回合数
- 连续相同工具调用的检测
- 单次 run 的请求预算
- 死循环诊断事件

搜索 `max_turns`、`max_steps`、`loop_limit`、`doom_loop` 未发现内核实现。

### 影响

模型陷入“同一参数反复调用同一个工具”或“不断发起无效工具调用”时，进程会持续请求模型并消耗费用，直到用户手动取消。工具错误会变成 `is_error` 结果继续循环，无法在客户端侧自动止损。

### 完成证据缺口

系统提示词只要求回答简洁与显示文件路径：

- `packages/braid-coding-agent/src/braid_coding_agent/prompt/system_prompt.py:291-321`

它没有要求模型在声称“测试通过”前真的运行测试，也没有要求最终回答引用工具输出。回合循环在模型发出普通文本后直接结束，不检查本次 run 是否发生过文件修改、是否执行过验证命令。

模型可以在没有运行测试的情况下写出“全部测试通过”，用户无法从事件流区分真实执行与语言声明。长任务越接近尾声，这种风险越高。

### 修复方案

1. 在 `AgentLoopConfig` 增加 `max_turns`，默认 200；达到上限时发出带错误消息的 `agent_end`，错误文本写明“回合上限”。
2. 增加重复调用检测：同一 run 内连续 3 次相同 `tool_name + arguments` 且中间没有用户 steering，第 3 次前置检查直接返回 `is_error` 结果，并携带前两次调用的摘要。
3. 增加请求预算：`max_requests_per_run` 默认 200，覆盖重试、续跑与压缩摘要之外的模型请求。
4. 发出新的 `loop_guard_triggered` 会话事件，JSON/RPC/REPL 都能呈现。
5. 预算必须记录在转录中，恢复会话后不能重新获得同一 run 的预算。
6. 在 `AgentSession` 记录本次 run 的文件修改与验证命令：`write`、`edit`、`bash` 的调用参数与结果都可用于判定。
7. 发生文件修改且没有验证命令时，`finish_turn` 向模型注入一次提醒，要求运行项目验证命令或明确说明未验证；只提醒一次，不进入新的无限循环。
8. 系统提示词增加规则：不得声称未运行的测试通过；最终回答必须列出运行过的命令与关键结果；没有运行时必须写“未验证”。
9. faux 测试构造无限重复工具调用，断言第 3 次被拦截、run 正常收尾、错误信息可读。
10. faux 测试构造“修改文件后直接声称测试通过”，断言收到一次验证提醒；模型仍未验证时，最终消息被标记为“未验证”。

### 验收

```bash
uv run pytest packages/braid-agent/tests/test_agent_loop_tools.py \
  packages/braid-agent/tests/test_agent_loop_text.py -q
```

新增用例必须证明无限 faux 脚本会在有限时间内结束，并且转录中有可诊断的终止原因。

### 修复记录（2026-10-31 完成）

1. `AgentLoopConfig` 增加 `max_turns`（默认 200）、`max_requests_per_run`（默认 200）、
   `max_repeated_tool_calls`（默认 3），`None` 表示不设上界；三个默认值抽成
   `DEFAULT_MAX_*` 常量，CLI 与内核共用同一个数字。合法性由 `validate_loop_limits`
   统一校验（`Agent` 构造期与配置构造期各调一次），非正数直接抛 `ValueError`。
2. 三道闸门集中在 `_LoopGuards`：`admit_turn` / `admit_request` 在**放行时**递增，
   用尽时返回 `LoopGuardTriggeredEvent`；`reject_repeat` 按 `工具名 + 排序后参数`
   记录签名与连续次数，第 3 次返回拦截结论。
3. 两类触发共用同一个收尾：`loop_guard_triggered` → 一条 `stop_reason="error"`、
   `error_message` 写明上限的助手消息 → `turn_end` → `agent_end`。被拦的调用仍走
   `tool_execution_start` / `end` 并得到 `is_error` 结果，模型看得见"为什么被拦"。
4. 新增会话事件 `loop_guard_triggered`（`guard`/`limit`/`used`/`toolName`/`repeats`），
   JSON、RPC、REPL 都能呈现。预算记录在转录里：会话文件最后一条就是那条失败消息
   （`tests/cli/test_loop_guard.py::test_guard_failure_is_written_into_the_session_file`）。
5. 完成证据放在会话层（`session/evidence.py`）：`write`/`edit` 的成功结果记入改动，
   `bash` 的验证类命令记入验证（保守匹配，`grep pytest` 不算）；失败的工具调用两头都不算。
6. 有改动无验证时，`_handle_post_agent_run` 排一条 follow-up 追问，`reminder_sent`
   保证只问一次；追问走既有的注入通道，因此进转录也落盘。
7. `completion_evidence` 事件在 `agent_settled` 之前发出，带 `modifiedPaths` /
   `verificationCommands` / `reminderSent` / `unverified`；text 模式另在 stderr 写一行
   `Unverified:`，退出码保持 0。
8. 系统提示词增加一条规则：未运行不得声称通过，报告要列命令与关键输出，没验证要说明。
9. 新增 `--max-turns N`（正整数，缺值与非法值都在解析阶段失败）。
10. 计划里"finish_turn 注入提醒"改为 follow-up 队列：`finish_turn` 只能改"继续/结束"，
    在其中塞消息不会经过 `message_start`/`message_end`，既不落盘也不进 Agent 状态。
11. 学习文档 `docs/learning/026-loop-guards.md`，PARITY P-91–P-95 与 README 参数表同步。

验证结果：

```text
uv run pytest packages/braid-agent/tests/test_agent_loop_guards.py -q      19 passed
uv run pytest packages/braid-coding-agent/tests/session/test_completion_evidence.py \
  packages/braid-coding-agent/tests/repl/test_render.py -q                 56 passed
uv run pytest tests/cli/test_loop_guard.py -q                           12 passed
uv run pytest -q                                                        1098 passed, 24 deselected
make verify                                                             ruff / format / pyright 全通过
uv run --env-file .env pytest tests/cli/test_loop_guard_live.py -m network -q -s
                                                                        2 passed（4 次请求）
```

真实端点：`--max-turns 1` 下 DeepSeek 完成一次 `bash` 往返后第二次请求被拦，进程退出码 1；
写文件后声称完成时收到一次追问，第二次回答明确写出"改动未经验证"。

反向实验：撤掉 `admit_turn`/`admit_request` 让 5 条用例变红（无限脚本那条以超时告负）；
`_reject_repeated_calls` 恒返回空让 6 条用例变红；`_should_remind_verification` 恒为假
让 4 条用例变红（2 条会话级、2 条进程级，`unverified` 标记仍然为真）。

## S25 MCP 客户端没有接入产品装配

### 现象与证据

`braid_mcp` 实现了从握手与工具列表到调用、超时和取消，再到 stdio 传输与进程清理的完整链路：

- `packages/braid-mcp/src/braid_mcp/client.py:147-354`

跨包测试验证了 MCP 工具可以进入 Agent 循环：

- `tests/test_mcp_agent.py:58-89`
- `examples/s19_mcp.py:82-102`

CLI 参数表没有 `--mcp`，`run_cli()` 没有任何 `McpClient` 构造、连接、关闭或工具注册逻辑：

- `packages/braid-coding-agent/src/braid_coding_agent/cli.py:126-178`
- `cli.py:616-727`

测试与示例中的适配层直接丢弃取消令牌：

- `tests/test_mcp_agent.py:70-79`
- `examples/s19_mcp.py:85-93`

### 影响

用户无法通过配置或命令导入 MCP 服务器。README 中“MCP 工具可接进 Agent 循环”只对编程调用方成立，CLI、REPL、RPC 都没有入口。示例适配层忽略 `signal`，后续照抄会让 Ctrl+C 只能等待默认 30 秒超时。

### 修复方案

1. 在 `braid-coding-agent` 新增 `mcp/runtime.py`：
   - 读取 MCP 配置
   - 创建 `StdioTransport` 与 `McpClient`
   - 执行 `connect()` 与 `list_tools()`
   - 生成 `AgentTool`
   - 绑定会话生命周期
2. 工具名使用 `mcp__<server>__<tool>`，避免与内建工具、扩展工具冲突。
3. 适配层必须把 Agent 的 `CancelToken` 传给 `McpRequestOptions.cancel`，并为每个服务器应用可配置超时。
4. `AgentSession.dispose()` 触发 `session_shutdown` 时关闭全部 MCP 客户端。
5. CLI 增加 `--mcp name` 与配置文件加载；先支持本地 stdio，远程传输进入成熟能力路线。
6. REPL/RPC 增加 `/mcp` 与 `mcp_status`，显示服务器状态、工具数量与最近错误。
7. 处理 `notifications/tools/list_changed`：收到通知后刷新工具表，并用工具声明差异机制通知模型。
8. 对工具描述设置长度上限，防止外部服务器通过超长描述占满上下文。

### 验收

```bash
uv run pytest tests/test_mcp_agent.py packages/braid-mcp/tests -q
uv run python examples/s19_mcp.py
```

新增 CLI 端到端测试使用 `fixtures/mcp/fake_server.py`：

1. 配置一个本地 MCP 服务器。
2. faux 模型调用 `add` 工具。
3. 转录出现 `mcp__fake__add` 的工具结果。
4. Ctrl+C 后 MCP 请求在 100ms 内返回 aborted 结果。
5. 进程退出后 fake server 子进程不存在。

### 修复记录（2026-11-01 完成）

1. 新增 `mcp/config.py`：读 `~/.braid/agent/mcp.json` 与 `<cwd>/.braid/mcp.json`，形状是
   `mcpServers`；项目同名条目整体替换全局条目。条目级校验失败只丢那一条并进
   `errors`，由 CLI 写 stderr。支持 `command` / `args` / `env` / `cwd` / `timeout` /
   `description` / `enabled`，`env` 与 `args` 里的 `${NAME}` 从进程环境展开；
   `url` 在读配置阶段直接报错（本仓库只有 stdio 传输，P-96）。
2. 新增 `mcp/runtime.py`：
   - `McpServerConnection`：`idle → connecting → connected / failed` 状态机，
     `close()` 回 `idle`，下一次调用惰性重连（REPL 的 `/clear` 会触发释放）；
   - `McpRuntime`：一个扩展（`name="mcp"`），`activate(api)` 注册工具并订阅
     `session_shutdown`；
   - 工具名 `mcp__<server>__<tool>`，规范化 + 64 字符上限 + 冲突哈希后缀；描述截到
     1024 字符；`inputSchema` 补齐 `type` / `properties`；
   - 适配层把 `CancelToken` 放进 `McpRequestOptions.cancel`，超时按服务器配置；
   - `notifications/tools/list_changed` 触发重读工具表并重新注册，撤下的工具用新增的
     `ExtensionAPI.unregister_tool` 移除（P-97）。
3. CLI 增加 `--mcp NAME`（可重复）与 `--no-mcp`。连接发生在 `--tools` 校验之前：
   白名单要能认出 `mcp__…` 就必须先知道服务端声明了什么。装配后的所有路径都在
   `try/finally` 里，配置错误也不会留下子进程。
4. REPL 增加 `/mcp`（状态、工具数、最近错误），RPC 增加 `mcp_status`
   （`name` / `state` / `toolCount` / `tools` / 可选 `error`）。
5. `tests/test_mcp_agent.py` 与 `examples/s19_mcp.py` 的适配层补上取消令牌传递。
6. 测试：`packages/braid-coding-agent/tests/mcp/`（配置 15 条 + 运行时 19 条）、
   `tests/cli/test_mcp_cli.py`（14 条进程级）、`tests/cli/test_mcp_cli_live.py`
   （1 次进程 / 2 次请求，硬上限 3）。`fixtures/mcp/fake_server.py` 增加
   `FAKE_MCP_PID_FILE`、`FAKE_MCP_DYNAMIC_TOOLS`（`set_tools` 发
   `list_changed`、`long_desc` 供描述截断断言）。
7. 学习文档 `docs/learning/027-mcp-runtime.md`，索引与 PARITY P-96–P-100 同步。

验证结果：

```text
uv run pytest packages/braid-coding-agent/tests/mcp -q          34 passed
uv run pytest tests/cli/test_mcp_cli.py -q                   14 passed
uv run pytest -q                                             1147 passed, 25 deselected
make verify                                                  ruff / format / pyright 全通过
uv run --env-file .env pytest tests/cli/test_mcp_cli_live.py -m network -q -s
                                                             1 passed（2 次请求）
```

真实端点：DeepSeek 在只看到工具声明的情况下自己调用 `mcp__fake__add`，工具结果 "7"
进转录，第二回合答"3 加 4 的结果是 7。"；首次请求 6446 输入 token（含四个 MCP 工具
声明），第二回合命中前缀缓存。取消耗时三次取样均为 21ms。

反向实验：`cancel=signal` 换成 `cancel=None` 让取消用例得到 `McpTimeoutError`、
进程级 SIGINT 用例卡满 60 秒；删掉 `session_shutdown` 订阅后 `dispose()` 不再结束
子进程；删掉 `list_changed` 订阅后工具表停在连接时的那份。

## S26 模型目录不可配置

### 现象与证据

CLI 真实端点只硬编码 DeepSeek：

- `cli.py:396-406`
- `cli.py:630-637`

未知 provider 直接报错：

- `cli.py:631-633`

README 声称支持 DeepSeek、OpenAI、Qwen 等多家厂商，但 `/models` 实测只显示 `faux/faux-1`；真实目录只有 `deepseek/deepseek-chat`。

### 影响

`/models` 无法展示可用模型，用户不能接入 OpenAI、Qwen 等厂商，也不能接入本地端点或自定义兼容服务。模型切换、上下文窗口、费用与思考能力都受硬编码目录限制。

### 修复方案

1. 新增 `braid_coding_agent/config.py`，支持 `~/.braid/agent/config.toml` 与 `<cwd>/.braid/config.toml`。
2. 配置结构包含：
   - provider：`id`、`base_url`、`env_key`、`max_tokens_field`
   - model：`id`、`name`、`context_window`、`max_tokens`、`input`、`cost`、`reasoning`
   - 默认模型与默认思考级别
3. 使用标准库 `tomllib` 读取 TOML，写路径后续再实现。
4. 内置一份常见 OpenAI 兼容端点目录，配置文件可覆盖与扩展。
5. `/models` 列出 provider、模型、上下文窗口、输入能力与当前选中项。
6. 增加 `--model provider/id` 的目录校验错误，错误文本列出全部可用项。
7. 模型目录变化要写 session entry，恢复会话时能解析当时使用的模型。

### 验收

1. 配置文件新增一个 `openai/gpt-4o` 条目后，`/models` 显示它。
2. 用 faux provider 与配置目录运行 CLI，不发起真实请求。
3. 上下文窗口与 max tokens 从配置进入压缩阈值计算。
4. 未知模型错误包含可用模型清单。

### 修复记录（2026-11-07 完成）

1. 新增 `config.py`：内置 DeepSeek 与 OpenAI 的条目（出处写进注释），叠加
   `~/.braid/agent/config.toml` 与 `<cwd>/.braid/config.toml`，后者**按字段**覆盖前者与内置条目
   （模型按 `id` 对齐）。provider 名是表键，没有单独的 `id` 字段：计划里的 `provider.id`
   因此没有对应的配置项。内置条目的具体模型在 S34 换成了端点当前列出的那一批。
2. `context_window` 与 `max_tokens` 改为必填。上游给 128000 / 16384 默认值
   （`model-config.ts:59-64`），那是因为它另有界面引导填写；手写文件上的默认值会让
   8K 输出的模型按 16K 发请求、压缩阈值按 128K 算账（PARITY P-107）。
3. 校验是严格的：未知字段、未知配置节、类型不符、负价格、TOML 日期、`faux` 同名
   provider 全部在读配置阶段报错，消息带文件路径与 `providers.<id>.models.<模型 id>.<字段>`
   路径。上游的策略是"空目录 + 警告继续跑"（P-110），这里换成退出码 1。
4. CLI 装配改为"目录 → `Models` → 选中项 → 会话"。`--model` 支持三种写法：
   `provider/id`、裸 id 配 `--provider`、裸 id 单独给出（整份目录里找，命中多家报歧义）；
   三种失败消息都列出可用项。`--thinking` 与 `--model` 缺省时依次取 `[defaults]` 与
   `faux/faux-1`。目录里的两个数字直接进会话层持有的模型对象：压缩阈值按
   `should_compact(tokens, model.context_window, …)` 算，请求体的输出预算在
   `--max-tokens` 缺省时取 `model.max_tokens`。
5. `BRAID_AGENT_DIR` 生效（关闭 S22 留下的一半缺口，PARITY P-84 同步改写）。
6. 会话的模型来源按 `--model` → 会话记录 → `[defaults] model` → faux 排序：会话记录压过
   配置默认，否则改一次配置会把所有旧会话迁移到另一个模型（P-108）。`--session` 的打开
   因此提前到模型解析之前。显式 `--model` 与恢复出的旧模型不同时写 `model_change` 条目，
   之后不带参数的恢复沿用它。
7. `/models` 每行给出 `provider/id · 名称 · 上下文 · 输出上限 · 输入能力 · 推理`，
   对齐上游 `list-models.ts` 的六列（P-105 至 P-109 记录其余差异）。
8. 测试：`packages/braid-coding-agent/tests/test_model_config.py`（25 条）、
   `tests/cli/test_model_catalog.py`（11 条进程级）、
   `tests/cli/test_model_catalog_live.py`（2 次请求，硬上限 3）。
9. 学习文档 `docs/learning/030-configurable-model-catalog.md`，索引、PARITY P-105–P-110、
   `README.md`（§2.2 配置示例、参数速查）与 `.env.example` 的 Provider 说明同步。

验证结果：

```text
uv run pytest packages/braid-coding-agent/tests/test_model_config.py -q      25 passed
uv run pytest tests/cli/test_model_catalog.py -q                          11 passed
uv run pytest -q                                                          1208 passed, 30 deselected
make verify                                                               ruff / format / pyright 全通过
uv run --env-file .env pytest tests/cli/test_model_catalog_live.py -m network -q -s
                                                                          2 passed（2 次请求）
```

真实端点：内置条目 `deepseek/deepseek-chat` 回答正常（`stopReason=stop`，
`input=1656 output=37`）；只存在于项目 `config.toml` 的 `ds-alt` 拿到真实回答
（`input=1652 output=29`），修复前这里是 `未知 provider: ds-alt`。顺带观察到 DeepSeek 的
`GET /models` 现在只列 `deepseek-flash` 与 `deepseek-v4-pro`，`deepseek-chat` 仍作为别名
受理（回答里的 `model` 字段回 `deepseek-flash`），所以内置条目继续保留这个名字。

反向实验：把模型条目的合并改成整条替换，2 条用例变红（其中进程级那条打出
`models.coder-32b.max_tokens: 必填`）；只读全局配置文件时 31 条变红、5 条保持绿；
删掉 `await session.set_model(...)` 让恢复会话那条变红（`'local' != 'openai'`）。

## S34 目录里的模型会过期，拉不到供应商的最新清单

### 现象与证据

S26 交付后的内置目录只有两条手写条目。两天后核对端点：

```bash
curl -s https://api.deepseek.com/v1/models -H "Authorization: Bearer $DEEPSEEK_API_KEY"
```

```text
{"data": [{"id": "deepseek-flash", "name": "DeepSeek-V4.1-Flash",
           "context_window": 1048576, "max_output_tokens": 393216, ...},
          {"id": "deepseek-v4-pro", "name": "DeepSeek-V4-Pro", ...}]}
```

目录里写的 `deepseek-chat` 已经不在清单上（服务端仍把它当别名受理，回答的 `model` 字段回
`deepseek-flash`）；上下文与输出上限也与实际差了一个数量级。OpenAI 那一侧同样过时：
`gpt-4o` 已被 gpt-6 家族取代。

手工抄这些数字有三个问题：抄错一个就是压缩阈值算错；供应商换代后没有任何提示；每家端点的
元数据丰富程度不同（DeepSeek 给上下文与档位，OpenAI 只给 id），手抄等于替所有人做最保守的假设。

### 影响

- 新用户按文档连上 DeepSeek 之后，`/models` 里第一个条目是一个服务端已经下线的名字；
- `deepseek/deepseek-flash` 这类真实 id 只能靠改代码或手写配置才能用上；
- 目录里的上下文长度偏小（128K vs 实际 1M），会话被过早压缩；
- 没有任何入口能回答"这个端点现在提供哪些模型"。

### 修复方案

1. `Model` 增加 `thinking_levels`：逐模型声明真实接受的思考档位，`clamp_thinking_level`
   只在声明的档位里挑。`off` 无条件加入（它表示"请求里不带思考参数"）。
2. 模型条目新增 `thinking_levels` 字段；provider 条目新增 `discover` /
   `discover_context_window` / `discover_max_tokens`。
3. 新增 `discovery.py`：对 `discover = true` 的端点请求 `GET {base_url}/models`，
   解析 `id` / `name` / `context_window` / `max_output_tokens` / `input_modalities` /
   `effort.supported_levels`，把清单写进 `<agent dir>/models-cache.json`，与手写目录合并。
   端点没给上下文与输出上限时，先看 provider 的兜底值，两者都没有就跳过该条并写明原因。
4. CLI 新增 `--refresh-models`；启动路径只读缓存、不联网。`/models` 给刷出来的条目加
   `· 端点刷新`，RPC 的 `get_state` 多一个 `thinkingLevels`。
5. 内置目录换成端点当前列出的模型：DeepSeek `deepseek-flash` 与 `deepseek-v4-pro`
   （1M / 384K，思考档位 low/high/max）；OpenAI `gpt-6.1-sol`、`gpt-6.1-terra`、
   `gpt-6-astra`、`gpt-6-sol`、`gpt-6-luna`（1.05M / 128K），并把
   `max_tokens_field` 改成 `max_completion_tokens`。

### 验收

1. `--refresh-models` 之后，只在配置文件里声明的 provider 会列出端点自己的模型。
2. 不带该参数时，第二次启动仍能从缓存里看到这些模型，且不发起任何网络请求。
3. 端点只回 id 清单时，没声明兜底值的模型被跳过，摘要里写明原因。
4. 手写条目的数值不会被刷新改掉。
5. 刷出来的模型能真实发出一次请求；`/models` 标出来源。

### 修复记录（2026-11-08 完成）

1. `braid_ai.types.Model` 增加 `thinking_levels`，`get_supported_thinking_levels` 优先用它；
   没声明时保持旧规则（`off` 加 `minimal`…`high`）。RPC `get_state` 同步暴露该字段。
2. `config.py`：模型条目支持 `thinking_levels`（校验取值、去重、与 `reasoning` 的一致性）；
   provider 支持 `discover` 三个字段；内置目录按端点与 models.dev 的当前数据重写。
3. 新增 `discovery.py`：`GET /models`、三级补齐、缓存读写、合并与来源标记，错误只进摘要。
4. `cli.py`：`--refresh-models`、启动时 `merge_cached`、摘要写 stderr（stdout 是协议通道）。
5. 测试：`packages/braid-coding-agent/tests/test_model_discovery.py`（9 条，MockTransport）、
   `tests/cli/test_refresh_models.py`（6 条，本地 HTTP 服务）、
   `tests/cli/test_model_discovery_live.py`（真实 DeepSeek，2 次对话上限）。
6. 文档 `docs/learning/031-endpoint-model-discovery.md`，PARITY P-109 改写 + P-111 至 P-115，
   `README.md` 与索引同步。

验证结果：

```text
uv run pyright                                                            0 errors
uv run ruff check --no-cache .                                             All checks passed!
BRAID_AGENT_DIR=.scratch/s34/agent … --refresh-models
  模型目录已刷新：新增 2 个模型（缓存 …/models-cache.json）
    deepseek：新增 0 个
    ds-alt：新增 2 个（deepseek-flash、deepseek-v4-pro）
… --model ds-alt/deepseek-v4-pro -p "…"
  模型目录是一种以条目化方式管理人工智能模型相关信息的索引或注册表…
JSON 模式：provider=ds-alt model=deepseek-v4-pro stopReason=stop
  usage input=29 output=30 reasoning=28
```

真实端点：刷出来的 `ds-alt/deepseek-v4-pro` 两次请求都成功，`max_tokens=393216` 没有被端点
拒绝；`thinkingLevel=off` 时回答里仍有 `thinking` 块，说明 DeepSeek 的思考模式默认开启
（`off` 只表示"不发 `reasoning_effort`"）。

反向实验：`added` 改回"端点返回的全部条目"让"手写条目优先"那条在 `assert added == ()` 变红；
`_levels_from_effort` 去掉无条件加入的 `off` 让采纳用例的档位断言变红；`_read_cache` 去掉
`JSONDecodeError` 捕获让坏缓存用例直接抛出解析异常。

未完成项：本次会话后段沙箱的删除操作被安全策略整体拒绝，`tempfile` 找不到可用临时目录，
pytest（`tmp_path`）与 ruff 的磁盘缓存都无法运行。改用两条替代路径取证：静态检查走
`ruff check --no-cache` 与 `pyright`（均通过）；测试用 `.scratch/` 下的临时脚本逐个直接调用
测试函数（每个用例一个真实目录），47 条断言全通过——其中包含 6 条真子进程 + 本地 HTTP 服务的
进程级用例。环境恢复后仍需跑一次 `make verify`，把这些断言纳入常规回归。

## S27 缺少上下文占用与会话状态呈现

### 现象与证据

REPL 命令表只有 help、model、compact、resume、clear、quit：

- `packages/braid-coding-agent/src/braid_coding_agent/modes/repl_commands.py:60-80`

实测 `/status` 与 `/context` 都是未知命令。

RPC `get_state` 只有模型、思考级别、运行状态、队列数量、消息数量与会话文件：

- `packages/braid-coding-agent/src/braid_coding_agent/modes/rpc.py:467-491`

`AgentSession` 有 `usage` 属性：

- `packages/braid-coding-agent/src/braid_coding_agent/session/agent_session.py:707-710`

压缩模块已经能计算上下文 token：

- `compaction/tokens.py:171-194`

### 影响

用户看不到当前上下文占用了多少 token、距离自动压缩还有多少、本次会话花费多少、当前工具与权限状态是什么。长任务中无法判断“模型为什么变慢”或“是否即将压缩”。

### 修复方案

1. 在 `AgentSession` 增加 `context_status()`：
   - 当前模型与上下文窗口
   - `usage_tokens`、估算尾部、总估算
   - 自动压缩阈值与剩余空间
   - 会话累计 input/output/cache/cost
   - 当前工具数量与队列长度
2. REPL 增加 `/status` 与 `/context`，前者显示全量状态，后者只显示上下文与压缩状态。
3. RPC `get_state` 增加 `usage`、`context`、`cost`、`tools` 字段，保持既有字段不变。
4. JSON 模式在 `message_end` 后保留现有 usage 字段，新增 `agent_settled` 中的累计 usage，客户端不必自己累计。
5. REPL 状态行在 TTY 下显示 `model · context/window · cost`，并随 `message_end` 更新。
6. 压缩阈值剩余不足 20% 时发出提示事件，不自动改变压缩策略。

### 验收

1. faux 会话跑两次请求后，`/status` 显示累计 usage 与估算上下文。
2. 构造 60k token 上下文，`/context` 显示阈值与剩余空间。
3. RPC `get_state` 返回字段有类型稳定的 golden 测试。
4. 非 TTY 输出不含 ANSI 控制字符。

### 修复记录（2026-11-08 完成）

1. 新增 `session/status.py`：`SessionTotals`（遍历全部会话条目累计用量与费用）、
   `ContextStatus`（窗口、usage/估算/总估算、触发线与剩余空间、累计、工具与队列）、
   五个 wire 函数。取数集中在 `AgentSession.context_status()`，数据源是模型目录、
   会话投影、压缩设置、工具表与待注入队列。
2. `SessionTotals` 与既有的 `SessionRecorder.usage` 口径分开：前者覆盖恢复进来的历史，
   后者只覆盖本进程。工具结果内联的 usage 不计入主对话。
3. REPL 命令表增加 `/status`（全量）与 `/context`（只上下文与压缩），别名 `ctx`；
   `StreamRenderer.status_line()` 在 `message_end` 后写一行 `model · tokens/window · cost`，
   只在 TTY 出现，写成已收尾的普通行以避免与工具状态行争屏幕最后一行。
4. RPC `get_state` 在既有字段之后追加 `usage` / `context` / `cost` / `tools` 四组；
   JSON 与 RPC 的 `agent_settled` 带 `usage`，客户端不必自己累加 `message_end`。
5. 新增 `ContextWarningEvent`：剩余空间占触发线不足 20% 时按状态边沿发一次，
   压缩后剩余恢复会自动复位。事件进 REPL 渲染、JSON 与 RPC 事件流，压缩策略不变。
6. 阈值口径与 `should_compact()` 共用 `window - reserve_tokens`；上下文体积与压缩触发
   共用 `estimate_projected_context_tokens()`，压缩后没有新的助手 usage 时退回纯字符估算。
7. 测试：`packages/braid-coding-agent/tests/session/test_context_status.py`（15 条）、
   `tests/repl/test_commands.py` 与 `test_render.py`（命令解析 + 4 条渲染）、
   `tests/cli/test_session_status.py`（6 条进程级）、
   `tests/cli/test_session_status_protocol.py`（2 条 RPC/JSON 进程级）、
   `tests/cli/test_session_status_live.py`（2 条真实端点，3 次请求，硬上限 5）。
8. 文档 `docs/learning/032-session-context-status.md`，索引与 PARITY P-116 至 P-121、
   `README.md` 的能力表与命令速查同步；`graphify extract . --code-only` 后图谱
   `fresh: yes`（6362 节点 / 19283 边）。

验证结果：

```text
TMPDIR=/Users/roy/Workspace/ppi-tmp/sandbox uv run pytest -q \
  packages/braid-coding-agent/tests/session/test_context_status.py \
  packages/braid-coding-agent/tests/repl/test_commands.py \
  packages/braid-coding-agent/tests/repl/test_render.py \
  tests/cli/test_session_status.py tests/cli/test_session_status_protocol.py
                                                              80 passed
TMPDIR=/Users/roy/Workspace/ppi-tmp/sandbox uv run pytest -q  1263 passed, 34 deselected
TMPDIR=/Users/roy/Workspace/ppi-tmp/sandbox make verify        ruff / format / pyright 全通过
uv run --env-file .env pytest tests/cli/test_session_status_live.py -m network -q -s
                                                              2 passed（3 次请求）
```

真实端点：`deepseek/deepseek-flash` 两轮对话 `input=2025 output=120 cacheRead=1792
total=3937`，`agent_settled.usage` 与两条 `message_end` 逐项相等；RPC 一轮
`input=221 output=63 cacheRead=1664 cost=$0.000076`，`context=1948/1048576`、
`threshold=1032192` 正好是窗口减去 16384 预留。

反向实验：`near_limit` 恒为假让 3 条用例变红（含终端上的上下文告警）；
撤掉 `get_state` 的四组字段让 RPC golden 变红；`agent_settled` 不带 usage 让 2 条
累计断言变红（`KeyError: 'usage'`）。三处改动均已手动恢复，恢复后 22 条相关用例全绿。

环境说明：`TMPDIR` 指向工作区同级的临时根。沙箱拦截系统临时目录里 `pytest-of-root`
的创建；临时目录落在项目内部时，`load_project_context_files` 会沿父目录读到工作区的
`AGENTS.md`，让 7 条上下文文件用例拿到多余输入。同一个临时根只能跑一次，pytest
再次创建已存在的 `pytest-of-unknown` 时沙箱会回 `FileExistsError`，因此全量测试与
`make verify` 各用一个新建目录。

## S28 产品装配没有启用自动重试

### 现象与证据

`AgentSession` 的自动重试需要显式传入 `RetryPolicy`：

- `agent_session.py:597-610`
- `agent_session.py:643-649`

CLI 构造 `AgentSession` 时没有传 `retry_policy`：

- `cli.py:678-703`

README 的“失败恢复”写着“可重试错误自动退避重试”，但 CLI 用户实际得到的是默认关闭。

### 影响

网络中断、503、429 这类瞬时错误会直接结束当前 run。用户必须重新输入任务，长任务的连续性被打断。

### 修复方案

1. CLI 默认启用 `RetryPolicy(max_retries=3, base_delay_ms=2000)`。
2. 增加 `--no-retry` 与 `--max-retries`。
3. 配置文件实现后把重试策略放进配置模型。
4. RPC 与 REPL 复用同一装配，避免两种模式行为不同。
5. 保留库层默认关闭，让编程调用方显式选择。
6. 离线测试用 faux 构造两次可重试错误与一次成功，断言 CLI 事件序列包含 `auto_retry_start` 与 `auto_retry_end`。

### 验收

```bash
uv run pytest packages/braid-coding-agent/tests/session/test_agent_session_retry.py \
  tests/cli/test_print_mode.py -q
```

CLI 端到端测试证明第三次请求成功时用户收到完整回答，进程退出码为 0。

### 修复记录（2026-11-08 完成）

1. `config.py` 新增 `RetrySettings` 与四个默认值常量，数值逐项取自上游
   `SETTINGS_DEFAULTS.retry`；`[retry]` 与模型目录共用 `~/.braid/agent/config.toml` 和
   `<cwd>/.braid/config.toml`，全局 → 项目按字段覆盖。类型、取值、未知字段都在读配置
   阶段报错。`ModelCatalog.retry` 由 `merge_cached` / `refresh_catalog` 的
   `dataclasses.replace` 保留。
2. `cli.py` 新增 `--no-retry` 与 `--max-retries N`（非负整数，0 等于关闭），
   `_resolve_retry_policy()` 合成 `RetryPolicy`，`build_session()` 传给
   `AgentSession`。库层 `retry_policy=None` 的缺省不变。
3. print、JSON、REPL、RPC 共用同一个 `build_session` 闭包，RPC 的 `new_session`
   与 REPL 的 `/clear` 换会话树时复用同一个策略对象。
4. 测试：`packages/braid-coding-agent/tests/test_retry_settings.py`（17 条）、
   `tests/cli/test_auto_retry.py`（14 条进程级）、
   `tests/cli/test_auto_retry_live.py`（2 条真实端点，2 次请求，硬上限 5）；
   新增 `fixtures/scripts/retry_then_success.json` 与 `retry_twice.json`。
   JSON / REPL / RPC 都断言 `auto_retry_start`、`auto_retry_end` 与
   `agent_end.willRetry`，配置优先级覆盖全局禁用、项目逐字段覆盖与命令行覆盖这三种组合。
5. 学习文档 `docs/learning/033-auto-retry-product-wiring.md`，索引、PARITY P-51
   改写与 P-122 至 P-125、README 能力表 / 参数速查 / `[retry]` 配置示例同步。

验证结果（每条 pytest 命令都用工作区同级的新建 `TMPDIR`，原因见 S27 记录）：

```text
uv run pytest packages/braid-coding-agent/tests/session/test_agent_session_retry.py \
  tests/cli/test_print_mode.py packages/braid-coding-agent/tests/test_retry_settings.py \
  tests/cli/test_auto_retry.py -q                          59 passed
uv run pytest packages/braid-coding-agent/tests/test_retry_settings.py \
  tests/cli/test_auto_retry.py -q                           31 passed
uv run pytest -q                                          1294 passed, 36 deselected
make verify                                               ruff / format / pyright 全通过
uv run --env-file .env pytest tests/cli/test_auto_retry_live.py -m network -q -s
                                                          2 passed（2 次真实请求，硬上限 5）
graph_status.py                                           fresh: yes（6431 节点 / 19549 边）
```

真实端点：`.env` 的 `DEEPSEEK_API_KEY` 由 `uv run --env-file .env` 注入，
`--max-tokens 256` 压住成本。直接请求那次 `stopReason=stop`、
`input=1662 output=31`、回答"失败后自动再次尝试。"，事件流没有
`auto_retry_*`。本地代理首跳回 503、第二次带真实密钥转发到
`https://api.deepseek.com/v1/chat/completions` 那次 `stopReason=stop`、
`input=1663 output=26`、回答"失败后自动再次尝试。"；CLI 发出
`auto_retry_start(1/2, 1ms, 503)` 与 `auto_retry_end(success=true)`，
`willRetry` 序列为 `[true, false]`，代理转发次数为 1。

反向实验：撤掉 `build_session()` 里的 `retry_policy=retry_policy`，
`tests/cli/test_auto_retry.py` 变成 9 failed, 5 passed，9 条正向用例涵盖
JSON / REPL / RPC 与配置覆盖，5 条保持绿的是负向用例；恢复装配后 14 条全绿。

## S29 `edit` 会破坏非 UTF-8 文件

### 现象与证据

`edit` 读取文件时使用：

```python
raw = (await ops.read_bytes(absolute_path)).decode("utf-8", errors="replace")
```

位置：

- `packages/braid-coding-agent/src/braid_coding_agent/tools/edit.py:124-132`

写回使用 UTF-8：

- `packages/braid-coding-agent/src/braid_coding_agent/tools/operations.py:119-123`

### 影响

GBK、Shift-JIS、Latin-1 或含有非法 UTF-8 字节的文件会被解码成 `U+FFFD`，再整体写回。文件中所有无法解码的字节都被破坏，且没有任何错误提示。`read` 使用替换字符只影响展示，`edit` 是持久写入，风险等级不同。

### 修复方案

1. `edit` 先用 `raw.decode("utf-8")` 严格解码，失败时返回 `is_error` 结果，错误文本包含路径、失败字节位置与建议（确认编码或转换为 UTF-8）。
2. 增加 `encoding` 参数，默认只支持 UTF-8；显式传入 GBK 等编码时按该编码解码与写回。
3. 检查 BOM 与换行策略保持现有行为。
4. 增加二进制文件保护：文件包含 NUL 字节时直接拒绝编辑。
5. 测试覆盖 UTF-8、BOM、CRLF、GBK、非法字节与二进制文件。

### 验收

```bash
uv run pytest packages/braid-coding-agent/tests/tools/test_edit.py -q
```

用一份 GBK 编码文件执行编辑，默认路径必须失败且原文件字节完全不变。

### 修复记录（2026-11-08 完成）

1. `edit.py`：`DEFAULT_EDIT_ENCODING`（`utf-8`）；`encoding` 进 `EDIT_PARAMETERS` 与工具描述；
   新增 `decode_edit_source()`（NUL 拒绝 + 严格解码 + 字节偏移/编码建议）与
   `encode_edit_content()`（写回编码 + 不可编码字符位置）；`execute` 改用
   `read_bytes` → 严格解码 → 精确替换 → 同编码编码 → `write_bytes`；`details.encoding`
   记录本次使用的编码。
2. `operations.py`：`FileOperations` 增加 `write_bytes`，`LocalFileOperations` 用
   `open(path, "wb")` 覆盖写。`write_text` 仍留给 `write` 工具，语义不变。
3. 严格解码与写回编码都发生在打开写句柄之前；四类失败统一抛出 `EditError`，由 Agent 循环
   转成 `is_error=True` 工具结果，文件字节保持原样。
4. 测试：`test_edit.py` 新增 15 条（共 33 条）、`test_operations.py` 新增 1 条（共 5 条），
   覆盖 UTF-8/BOM/CRLF/GBK/Shift-JIS/Latin-1/非法字节/NUL/未知编码/不可编码替换文本；
   `tests/cli/test_edit_utf8_live.py` 真实端点 2 条用例。
5. 学习文档 `docs/learning/034-edit-non-utf8-safety.md`，索引、PARITY P-126 至 P-129、
   `README.md` 能力表与 `012` 的用例数同步；`graphify extract . --code-only` 后
   6478 节点 / 19699 边、`fresh: yes`。

验证结果：

```text
uv run pytest -q packages/braid-coding-agent/tests/tools/test_edit.py \
  packages/braid-coding-agent/tests/tools/test_operations.py        38 passed
uv run pytest -q                                                 1310 passed, 38 deselected
make verify                                                       ruff / format / pyright 全通过
uv run --env-file .env pytest tests/cli/test_edit_utf8_live.py -m network -q -s
                                                                  2 passed（4 次真实请求，硬上限 5）
```

真实端点：`deepseek/deepseek-flash` 编辑 GBK 文件时拿到 `isError=true` 与
`byte 0xa3 at offset 4 (invalid start byte)`，20 字节原文件完全不变；显式传
`encoding="gbk"` 后编辑成功，`details.encoding=gbk`，写回按 GBK 解码为
`状态：完成 / 编号：A1`。

反向实验：`decode_edit_source` 改回 `errors="replace"` 让 3 条用例变红；撤掉 NUL 检查
让 1 条变红。两处改动均已手动恢复。

## S30 会话跨进程并发与 RPC 信号收尾缺失

### 现象与证据

会话加载与追加没有文件锁：

- `packages/braid-coding-agent/src/braid_coding_agent/session/manager.py:125-171`
- `manager.py:337-371`

两个进程都可以用 `--session` 打开同一文件，各自维护内存叶节点并追加，父子关系会交错。

RPC 只在 stdin EOF 时执行清理：

- `packages/braid-coding-agent/src/braid_coding_agent/modes/rpc.py:246-275`

没有 SIGTERM/SIGHUP 处理。PARITY P-66 已记录该差异。

### 影响

并发写同一会话会产生无法解释的树，恢复后的上下文顺序不可预测。服务化使用时，进程管理器发送 SIGTERM 会直接杀死进程，在跑的 run 没有收尾，客户端收不到 `agent_settled`。

### 修复方案

1. `SessionManager.open()` 与首次追加时获取同目录锁文件：
   - macOS/Linux 使用 `fcntl.flock`
   - Windows 使用 `msvcrt.locking`
   - 锁不可用时明确报错，禁止静默并发写
2. 锁文件命名为 `<session>.lock`，进程退出或 `dispose()` 时释放。
3. RPC 注册 SIGTERM 与 SIGHUP：
   - 取消当前 run
   - 等待后台任务
   - `dispose()` 会话
   - 刷新 stdout
   - 分别返回 143 与 129
4. REPL 与 print 模式复用同一信号收尾函数，避免三种模式各自实现。
5. 增加子进程测试：两个进程同时打开同一会话，第二个必须收到明确错误；RPC 收到 SIGTERM 后会话文件最后一行是合法 JSON。

### 验收

```bash
uv run pytest tests/cli/test_rpc_mode.py packages/braid-coding-agent/tests/session/test_manager.py -q
```

并发锁测试需要真实子进程，不能用进程内任务替代。

### 修复记录（2026-11-08 完成）

1. 新增 `session/lock.py`：`SessionFileLock` 在 `<会话文件>.lock` 上取非阻塞独占锁
   （POSIX `fcntl.flock`，Windows `msvcrt.locking`），失败抛 `SessionLockedError`，
   消息里带占用者 pid。锁文件不删：`flock` 锁在打开文件描述上，删文件会让后来者
   锁住另一个 inode；也不用 `O_EXCL` + 退出删除，那种写法被 `SIGKILL` 之后会永久
   锁死会话。描述符包在 `io.FileIO` 里，对象被回收即释放。
2. `SessionManager` 新增 `_ensure_lock()` / `release_lock()` / `is_locked`。取锁点三处：
   `open()` 读文件之前、`create()` 第一次真正落盘之前（懒落盘，一句话没说的会话
   不留下锁文件）、`_rewrite_file()` 整份重写之前。`AgentSession.dispose()` 末尾
   释放锁——会话文件的交接点是 `dispose`。
3. 新增 `modes/lifecycle.py`：`TerminationHandler`（SIGTERM/SIGHUP → 一次可等待的
   退出请求）、`shutdown_session()`（三种模式共用：dispose → drain → unsubscribe →
   flush）、`exit_process()`、`exit_code_for()`（`128 + signum`）。
4. RPC `run()` 返回退出码，读循环抽成 `_read_loop()`，与 `handler.wait()` 赛跑；
   print 模式把提示序列放进任务与 `wait()` 赛跑；REPL 装处理器（banner 之前装），
   `_on_termination` 走共用收尾（`dispose` 会取消在跑的 run）。三条路径的退出码
   分别是 0 / 143 / 129。
5. 计划里"REPL 与 print 复用同一信号收尾函数"落在 `shutdown_session()`。RPC 与
   REPL 在信号路径上不返回退出码，收尾后直接 `exit_process()`：两者的输入都阻塞在
   没有取消句柄的读上，且 RPC 的守护读线程会让解释器收尾以 `SIGABRT` 结束（实测 `-6`）。
6. 收尾顺序由"退订 → dispose"改成"dispose → drain → 退订"：先退订会把
   `message_end` / `turn_end` / `agent_settled` 全部丢掉，客户端看不到收尾。
7. 撞锁的可读错误接进 CLI（`--session` 退出码 1）、REPL `/resume`（提示后留在原会话）。
   `examples/s09_session.py` 与 `examples/s12_session.py` 的重开改成先交接锁。
8. 测试：`packages/braid-coding-agent/tests/session/test_lock.py`（9 条）、
   `tests/modes/test_lifecycle.py`（5 条）、`tests/cli/test_session_lock.py`（4 条，
   真子进程）、`tests/cli/test_signal_shutdown.py`（6 条，真信号）、
   REPL 与 AgentSession 各 +1 条；`tests/cli/test_signal_shutdown_live.py`（3 次请求）。
9. 学习文档 `docs/learning/035-session-lock-and-signal-shutdown.md`，索引、
   `011` 与 `019` 的对应小节、PARITY P-66 改写 + P-130/P-131 同步。

验证结果：

```text
uv run pytest packages/braid-coding-agent/tests/session/test_lock.py -q      9 passed
uv run pytest packages/braid-coding-agent/tests/modes/test_lifecycle.py -q   5 passed
uv run pytest tests/cli/test_session_lock.py -q                           4 passed
uv run pytest tests/cli/test_signal_shutdown.py -q                        6 passed
uv run pytest -q                                                          1336 passed, 39 deselected
make verify                                                               ruff / format / pyright 全通过
uv run --env-file .env pytest tests/cli/test_signal_shutdown_live.py -m network -q -s
                                                                          1 passed（3 次请求）
```

真实端点：`deepseek/deepseek-flash` 三次请求。第一轮完整问答
`stop input=213 output=45`；第二轮流到第一条增量时收到 `SIGTERM`，退出码 143、
客户端收到 `agent_settled(aborted=true)`，会话文件里那条助手消息
`stopReason=aborted` 且 `usage` 为 `0/0`；第三个进程用 `--session` 恢复同一份文件
并追问成功（`stop input=243 output=796`），文件 6 行 → 8 行。

反向实验：撤掉 `open()` 里的 `lock.acquire()` 让 5 条锁用例变红（失败信息一律
`DID NOT RAISE SessionLockedError`）；`shutdown_session` 改回"先退订"让 2 条变红
（事件序列停在 `message_update`）；撤掉 `_run_rpc` 的 `exit_process` 让 3 条 RPC 用例
的退出码从 143/129 变成 `-6`。三处均已恢复。

实测中顺带发现（不在本切片范围）：`tests/cli/test_rpc_live.py`、`test_max_tokens_live.py`、
`test_tool_outputs_live.py`、`test_project_context_live.py` 仍写 `deepseek/deepseek-chat`，
而 S34 换过内置目录后这个名字不在目录里，四个文件现在会在装配阶段退出。

## S31 终端输出边界缺陷

### 现象与证据

并发工具状态行只有一个 `_status_open`：

- `packages/braid-coding-agent/src/braid_coding_agent/render/stream.py:456-494`

第一个工具运行中时第二个工具开始，两个状态片段会追加在同一行；第一个工具结束时 `\r\x1b[K` 清掉整行，第二个工具的运行中状态消失。

多条文本内容块共用一个 `_LineWriter`：

- `render/stream.py:396-423`
- `render/stream.py:426-443`

块边界没有强制换行，两个 `TextContent` 会在 REPL 中拼成连续文本。

text 模式多条提示只输出最后一条助手消息：

- `packages/braid-coding-agent/src/braid_coding_agent/modes/print_mode.py:86-99`
- `print_mode.py:102-123`

print 写 stdout 没有 BrokenPipe 处理：

- `print_mode.py:117-123`

CLI 主入口只捕获 `CliError` 与 `KeyboardInterrupt`：

- `cli.py:806-822`

### 影响

并发工具时终端状态不稳定；协议支持多个文本块时显示边界丢失；管道消费者提前关闭时可能出现 Python 的 BrokenPipe 追加输出与非零退出码；多条提示的中间回答在 text 模式丢失。

### 修复方案

1. 并发工具状态改为聚合状态行：显示运行中工具数量、最近两个工具名与 spinner；每个工具结束追加一行摘要。
2. `TextStartEvent` 到达时如果已有前一个文本块，先结束当前行；`TextEndEvent` 保证行边界。
3. text 模式改为每条 prompt 结束后立即输出该轮最终文本，最后统一返回退出码；JSON 模式保持事件流语义不变。
4. 捕获 `BrokenPipeError`：关闭 stdout 或重定向到 `os.devnull`，返回 141，不再打印 Python 追踪。
5. 增加多文本块 faux fixture 与并发工具渲染测试。
6. 管道测试用 `head -c 0` 提前关闭读端，断言 stderr 无 traceback、退出码为 141。

### 验收

```bash
uv run pytest packages/braid-coding-agent/tests/repl/test_render.py \
  tests/cli/test_print_mode.py -q
```

渲染测试必须同时覆盖 TTY 与非 TTY 两种 `live` 值。

### 修复记录（2026-11-08 完成）

1. `render/stream.py`：状态行改为聚合。`_running_tools`（`toolCallId` → 标签，插入有序）
   取代原来的 `_tool_labels`，`_render_status()` 用 `\r\x1b[K` 原地重画
   `· N 个工具运行中：最近两个标签 ⠋`，`_on_tool_end` 的顺序是"擦状态行 → 写摘要 →
   为余下的重画"。标签截到 28 列，只列最近启动的两个。
2. `tick()` 推进 spinner 帧。渲染器继续不读时钟；节拍由 `Repl._turn` 起的任务给
   （`STATUS_TICK_SECONDS = 0.08`，与上游 `Loader` 的 `DEFAULT_INTERVAL_MS` 同值），
   非 TTY 不起任务。
3. `TextStartEvent` / `TextEndEvent` 各调一次 `_finish_text()`，块边界落在行边界上；
   不加空行，与 text 模式的输出形状一致（PARITY P-134）。
4. text 模式改为每轮输出：`_run_one` 先记 `len(messages)`，`prompt` 之后只在这一段里
   找最后一条助手消息，`print(..., flush=True)` 让管道断开当场暴露。退出码取第一条
   非零（P-135）。
5. `modes/lifecycle.py` 新增 `silence_broken_pipe()` 与 `BROKEN_PIPE_EXIT_CODE = 141`
   （`128 + SIGPIPE`）。捕获点三处：`run_print_mode`（含 JSON 会话头那次写）、
   `Repl._turn`（否则被 `except Exception` 收成一行错误）、`cli.main`（P-136）。
6. faux 脚本的 `text` 支持列表，用来构造同一条消息里的多个文本块；新增
   `fixtures/scripts/text_blocks.json`、`parallel_tools.json`、`two_prompts_truncated.json`。
7. 测试：`tests/repl/test_render.py` +8（共 34）、`tests/repl/test_repl_loop.py` +1（共 17）、
   `tests/cli/test_print_mode.py` +5（共 19）、`tests/cli/test_repl.py` +2（共 8）、
   `tests/cli/test_print_mode_live.py`（2 次真实请求，硬上限 5）。
8. 学习文档 `docs/learning/036-terminal-output-boundaries.md`，索引、PARITY P-132–P-136、
   P-59 改写、`015` §2.2 与 `018` §2.3 同步。

验证结果：

```text
uv run pytest packages/braid-coding-agent/tests/repl/test_render.py \
  tests/cli/test_print_mode.py -q                          53 passed
uv run pytest packages/braid-coding-agent/tests/repl/ tests/cli/test_repl.py -q
                                                           96 passed
uv run pytest -q                                           1351 passed, 40 deselected
make verify                                                ruff / format / pyright 全通过
uv run --env-file .env pytest tests/cli/test_print_mode_live.py -m network -q -s
                                                           1 passed（2 次请求）
```

真实端点：`deepseek/deepseek-flash` 两条提示各要一个词的回答，stdout 依次是
`苹果` 与 `香蕉`，退出码 0；同一台机器上四条提示的命令行实测也两行齐全。
管道实测：`... | head -c 0` 的退出码为 141、stderr 为空。

反向实验：`TextStart`/`TextEnd` 不调 `_finish_text()` 让块边界用例打出
`['第一段。第二段。'] != ['第一段。', '第二段。']`；状态行改回"追加 + 结束不重画"
让 2 条并发电平用例变红（屏幕上两个状态片段挤在一行后被一刀擦掉）；输出挪回
"全部跑完只打印一次"让 2 条用例变红（stdout 只剩 `第二条回答。`、退出码 0）；
撤掉两处 `except BrokenPipeError` 让退出码从 141 变成 120 并打出追踪；
`_start_status_ticker` 恒返回 `None` 让节拍用例在 `assert 1 >= 2` 变红。

未纳入本切片：`tests/cli/test_rpc_live.py` 等 7 个实测文件仍写
`deepseek/deepseek-chat`（S30 记录里已标注），S34 换过内置目录后这个名字在装配阶段
就会退出。它们属于实测基线维护，与本切片的输出边界无关。

## S32 bash 完整输出临时文件没有清理策略

### 现象与证据

`OutputAccumulator.close()` 只关闭文件句柄：

- `packages/braid-coding-agent/src/braid_coding_agent/tools/output_accumulator.py:198-203`

bash 工具把 `full_output_path` 写进工具结果与 `details`：

- `packages/braid-coding-agent/src/braid_coding_agent/tools/bash.py:127-141`

没有任何删除或生命周期管理逻辑。

### 影响

长会话中每次超过 50KB 的命令输出都会留下一个 `braid-bash-*.log`。文件路径还会进入模型上下文，模型可能在后续回合继续读取。会话结束后这些文件成为孤儿，磁盘占用持续增长。

### 修复方案

1. 为会话建立输出存储目录：`<session_dir>/<session_id>/outputs/`，内存会话使用可配置临时目录。
2. `SessionManager` 记录输出文件条目，`dispose()` 时按策略清理。
3. 保留策略：
   - 默认保留最近 20 个完整输出文件
   - 会话退出时删除未被引用的文件
   - `--keep-tool-output` 保留全部
4. 工具结果中的路径始终是绝对路径，会话恢复后仍能找到存在的文件。
5. 增加测试：连续执行三次超限 bash 命令，清理后只保留策略允许的文件；进程退出后目录为空。

### 验收

```bash
uv run pytest packages/braid-coding-agent/tests/tools/test_bash.py -q
```

测试需要断言文件系统状态，不能只断言返回文本中的路径。

### 修复记录（2026-11-05 完成）

1. 新增 `tools/output_store.py`：`ToolOutputStore` 管一个会话的输出目录，三条动作分别是
   数量裁剪（`prune`，默认留 20 个）、启动清扫（`sweep_expired_outputs`，默认 7 天）、
   退出释放（`release`，只对内存会话生效）。`for_session()` 按会话落盘与否选目录：
   落盘会话 `<会话目录>/<会话 id>/outputs/`，内存会话
   `<系统临时目录>/braid-session-outputs/<会话 id>/outputs/`。
2. `OutputAccumulator` 不再自己 `mkstemp`，改为向仓库要路径与描述符；`create_bash_tool`
   与 `create_encoding_tools` 的 `output_store` 是必填参数，漏接线在类型检查阶段就失败。
3. `AgentSession` 新增 `tool_outputs` 参数，`dispose()` 末尾调用 `release()`。位置在
   `wait_for_idle()` 之后：还在收尾的 `bash` 不能撞上一个刚被删掉的目录。
4. CLI 装配顺序倒过来：先建 `SessionManager`，再在 `build_session()` 里按目标会话造工具与
   `PromptBuilder`。`/clear`、`/resume`、RPC `new_session` 因此各自拿到属于自己的输出目录。
   `--tools` 的白名单校验改为对着 `ENCODING_TOOL_NAMES` 常量做。
5. 新增 `--keep-tool-output`，同时关掉数量裁剪、启动清扫与退出释放。
6. 计划里"`SessionManager` 记录输出文件条目"没有采用：路径已经在工具结果与 `details` 里，
   再加一种 entry 类型要升会话格式版本并为旧文件写迁移，收益不足（PARITY P-101）。
   计划里"会话退出时删除未被引用的文件"没有采用：它与同一条验收里的"会话恢复后仍能找到
   存在的文件"冲突，按时间清是两处成熟实现的共同选择（PARITY P-102）。
7. 测试：`packages/braid-coding-agent/tests/tools/test_output_store.py`（13 条）、
   `test_bash.py` 新增 2 条（落盘目录归属、绝对路径与 `0o600`）、
   `tests/cli/test_tool_outputs.py`（7 条进程级）、
   `tests/cli/test_tool_outputs_live.py`（2 个进程 / 4 次请求，进程上限 3）。
   `fixtures/scripts/large_output.json` 是一次两万行的 `bash` 调用。
8. 学习文档 `docs/learning/028-tool-output-retention.md`，PARITY P-101–P-104 同步。

验证结果：

```text
uv run pytest packages/braid-coding-agent/tests/tools/test_output_store.py -q   13 passed
uv run pytest packages/braid-coding-agent/tests/tools/test_bash.py -q           15 passed
uv run pytest tests/cli/test_tool_outputs.py -q                              7 passed
uv run pytest -q                                                             1168 passed, 27 deselected
make verify                                                                  ruff / format / pyright 全通过
uv run --env-file .env pytest tests/cli/test_tool_outputs_live.py -m network -q -s
                                                                             2 passed（4 次请求）
```

真实端点：DeepSeek 执行 `seq 1 20000`，完整输出落在
`.scratch/s32-live/sessions/<会话 id>/outputs/braid-bash-d5nc3gqj.log`，108894 字节、20000 行、
权限 `-rw-------`；第二次请求 `input=6097 output=2`，模型答出最后一行 `20000`。
把该目录的修改时间改成 30 天前再启动一次进程，目录与空掉的会话目录一起消失，两份 `.jsonl`
原样保留。

反向实验：`prune` 恒返回空让 4 条用例变红（进程级那条打出"上限是 20，实际 25"）；
撤掉 `sweep_expired_outputs` 调用让 2 条变红；`release` 恒返回让 2 条变红（打出残留在
`braid-session-outputs/<uuid>/outputs` 下的路径）。

## S33 工程追溯信息落后

### 现象与证据

上游参考 commit SHA 缺失：

- `docs/learning/source-baseline.md:12-14`
- `source-baseline.md:51-59`

graphify 状态检查显示：

```text
nodes: 5218
edges: 16069
code_files_newer_than_graph: 32
fresh: no
```

学习文档 016 也记录过一次 graphify 索引未同步的历史问题。

### 影响

AGENTS.md 要求每次代码更新后同步 graphify，当前索引比源码旧，后续用图谱定位会得到过期符号。上游没有 commit SHA，后续源码引用无法精确复核。

### 修复方案

1. 下一个代码切片合入前执行 `graphify update .`；若遇到目录已存在错误，按 skill 的回退命令执行 `graphify extract . --code-only`。
2. 更新后比较节点数与边数，确认新增代码进入索引。
3. 获取完整上游仓库或固定发布 commit，补写 `source-baseline.md` 的 SHA 与获取日期。
4. 在 `docs/learning/README.md` 的约定中增加一条：交付前运行 graphify 状态检查，`fresh: no` 时不能声称图谱已更新。

### 验收

```bash
python3 ~/.workbuddy/skills/graphify-codebase/scripts/graph_status.py /Users/roy/Workspace/ppi
```

结果必须为 `fresh: yes`，`source-baseline.md` 的 SHA 字段非空。

### 修复记录（2026-11-06 完成）

1. 基线定位到 commit `911fbab32f2b4f98214c9043e788ad8aeb81c96e`（2026-10-25，
   `v1.5.0~245`）。做法：先用 `v1.4.0` 标签（`4a08025`）逐文件比对，发现本地快照有
   195 个文件内容不同、30 个缺失、55 个多出，说明它不是标签那一份；再拿 `packages`
   子树哈希在 `v1.4.0..v1.5.0` 的 308 个提交里查找，命中两个提交
   （`911fbab`、`38ff991`），两者之间只改了仓库根部的 `pi-test.sh`，取较新的那个。
   基线文件同时记录 SHA、commit 时间、`packages` 树哈希 `4317f80…` 与复核命令。
2. 指纹表按当前快照重算：`codemode` 从 17 个文件 / 3,037 行改为 19 / 3,094，合计从
   691 / 181,704 改为 693 / 181,761。旧表量的是 `v1.4.0` 标签那一份（17 与标签里的文件数
   相等），本地快照落在标签之后 63 个提交。基线文件里"与重构计划的版本声明对照"一节改为
   只对照版本字段（那是 `package.json` 的真实取值），代码规模以指纹表为准。
3. 新增 `tests/test_provenance.py`（4 条）：参考 commit 是 40 位十六进制、`packages`
   树哈希格式同上、指纹表逐包与本地快照一致且合计等于各包相加、没有任何源码比
   `graph.json` 新。后两条在 `pi/` 或 `graphify-out/` 缺失时跳过（两者都不在版本控制里）。
4. 新增 `tests/cli/test_provenance_live.py`（1 个进程 / 2 次请求，硬上限 2）：真实模型
   用工具读到基线段落，把 40 位 SHA 原样答出。断言只看"工具结果里有 SHA、回答里有 SHA"，
   不绑定具体工具名——实测中模型既用过 `read` 也用过 `grep`。
5. `docs/learning/README.md` 的"约定"增加图谱状态检查与 `fresh: no` 的用法；
   `docs/learning/001-workspace-skeleton.md` 与 `plan/refactor_plan.md` 里"无法记录 commit SHA"
   的旧表述同步改为三件套（SHA + 树哈希 + 指纹）。
6. 图谱更新：`graphify update .` 复现 `[Errno 17] EEXIST`，按 skill 的回退命令
   `graphify extract . --code-only` 重建。更新前 6027 节点 / 18168 边，新增两个测试文件后
   6047 / 18221。更新前那 16 个"更新"的文件内容未变（AST 缓存全部命中），说明当时是时间戳
   滞后；抽查 S32 的 `ToolOutputStore`、`output_store.py` 均在图谱内。
7. 学习文档 `docs/learning/029-source-provenance.md`，索引同步。

验证结果：

```text
uv run pytest tests/test_provenance.py -q                      4 passed
uv run pytest -q                                               1172 passed, 28 deselected
make verify                                                    ruff / format / pyright 全通过
uv run --env-file .env pytest tests/cli/test_provenance_live.py -m network -q -s
                                                               1 passed（2 次请求）
graph_status.py /Users/roy/Workspace/ppi                       fresh: yes（6047 节点 / 18221 边）
```

真实端点：两次请求，第一次 `input=214 cacheRead=1664 output=78` 并调用 `grep` 定位，第二次
`input=270 cacheRead=1920 output=24`，回答为 `911fbab32f2b4f98214c9043e788ad8aeb81c96e`。

反向实验：把 `codemode` 改回 `17 / 3,037` 让指纹断言变红并打出两个字典的差异；
`touch packages/braid-ai/src/braid_ai/types.py` 让新鲜度断言变红并指名那个文件；把 `graph.json`
临时改名，该断言走跳过分支。

## 实施顺序

1. S21、S23、S24：先消除死锁、输出截断与无限循环这三类直接阻断。
2. S22、S25：把已有上下文加载与 MCP 客户端接入产品装配。
3. S26、S27、S28：补齐配置、状态与重试，让 CLI 具备持续使用条件。
4. S29、S30、S31、S32：处理数据安全、并发、终端边界与文件生命周期。
5. S33 随第一个代码切片一起完成，避免工程索引继续落后。

每个切片保持 AGENTS.md 的交付规则：先读 Pi 对应实现，写学习文档，补测试，跑最小相关测试，再跑 `make verify`，最后更新 graphify。
