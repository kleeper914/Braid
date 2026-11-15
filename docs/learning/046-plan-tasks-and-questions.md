# 计划、任务清单与澄清工具

> 切片：S39（依赖 S22/S34 配置、S36 权限引擎）
> 日期：2026-11-15
> 验证基线：`make verify` 1838 passed / 4 skipped / 51 deselected（基线 1766 → 1838，+72）；DeepSeek 真实端点 1 次 run、5 次请求（预算硬上限 5）

## 1 现状与目标

### 1.1 前几刀留下的状态

S36 的权限引擎里已经有一行伏笔：`PLAN_TOOLS = frozenset({"update_plan", "question"})`，
`plan` 模式会放行它们、拒绝写工具。但这两个工具**并不存在**——权限表为两个幽灵工具
留了放行规则，模型却无处调用。roadmap 里 S39 要补的正是这个缺口：

- 系统提示词没有"先复述需求、再列步骤、等确认、最后验证"的规则，模型拿到多步骤
  任务直接开改；
- 计划没有落点：压缩、恢复之后"做到哪一步"无从谈起；
- 模型不能主动向用户提结构化问题，歧义只能靠用户重新组织一句话。

### 1.2 三家工具的形状

| 产品 | 计划 | 澄清 | 计划模式 |
|---|---|---|---|
| Claude Code | Task/TodoWrite 工具 + Plan 权限模式 | 权限批准回调 | 先探索后计划，不改源码 |
| Codex CLI | 内置 `update_plan` 工具 | 运行中引导消息（steer） | 沙箱+审批双轴 |
| OpenCode | `todowrite` + Build/Plan 双主代理 | `question` 工具与权限 | Plan 代理默认拒绝编辑 |
| Braid（本切片） | `update_plan` + 会话树 custom 条目 | `question` + 双通道应答 | S36 已有的 `plan` 运行模式 |

三家共同的两条结论：**计划必须跨回合存活**（不然一次压缩就丢），**提问必须同步等
回答**（异步通知会让模型拿着半截上下文继续跑）。

### 1.3 本次补齐的能力

- `session/plan.py`：`PlanStep` / `PlanState` / `PlanStore`，计划写会话树的
  ``custom`` 条目，按分支恢复，去重，wire 形状。
- `tools/plan.py`：``update_plan`` 工具（三档状态、整表覆盖）。
- `tools/question.py` + `questions.py`：``question`` 工具与提问数据形状，
  取消按 `is_error` 收尾。
- `AgentSession`：``plan`` 参数、`PlanUpdateEvent`、`context_status().plan`。
- REPL：`/plan` 从预留转可用、状态行计划进度、`plan_update` 渲染、
  `request_question` 交互通道。
- RPC：`plan_update` 事件、`question_request` / `question_response` 配对、
  `get_state.plan`；JSON 模式 `plan_update` 同形。
- CLI：两个工具并进默认白名单（内建九件套），提问通道与批准通道同一套晚绑定。
- 系统提示词：`update_plan` / `question` 自带三条任务执行规则（先读再计划、
  只有一个在进行、完成前验证并汇报）。

## 2 实现

### 2.1 文件地图

| 文件 | 改动 |
|---|---|
| `session/plan.py` | 新增：计划的数据形状、存储与恢复 |
| `questions.py` | 新增：`QuestionOption` / `QuestionRequest` / `QuestionAnswer` / `QuestionHandler` |
| `tools/plan.py` | 新增：``update_plan`` 工具与提示词贡献 |
| `tools/question.py` | 新增：``question`` 工具与提示词贡献 |
| `tools/__init__.py` | `PLAN_TOOL_NAMES` / `BUILTIN_TOOL_NAMES`、`create_session_tools`、片段与规则汇总 |
| `session/agent_session.py` | `plan` 参数、`PlanUpdateEvent`、`_maybe_notify_plan`、`context_status().plan` |
| `session/status.py` | `ContextStatus.plan`、`plan_wire` |
| `session/__init__.py` | 导出计划面 |
| `modes/json_mode.py` | `plan_update` 事件序列化 |
| `modes/rpc.py` | `question_request`/`question_response` 配对、挂起清理、`get_state.plan` |
| `modes/repl.py` | `request_question`、`/plan`、状态行计划进度 |
| `modes/repl_commands.py` | `/plan` 转可用 |
| `render/stream.py` | `PlanUpdateEvent` 渲染 |
| `cli.py` | 工具白名单扩到九件套、`build_session` 造 plan store、提问通道晚绑定、`bind_question` |

新增测试：`tests/session/test_plan_store.py`、`tests/session/test_plan_events.py`、
`tests/tools/test_plan_tools.py`、`tests/tools/test_question_tool.py`、
`tests/repl/test_plan_question.py`、`tests/modes/test_rpc_plan_question.py`、
`tests/cli/test_plan_mode.py`、`tests/cli/test_plan_live.py`。
夹具：`fixtures/scripts/s39_plan.json`、`s39_question.json`、`s39_plan_mode.json`。

### 2.2 计划的存储链路

```mermaid
flowchart TD
    M[模型调用 update_plan<br/>steps: 整张步骤表] --> V["工具收窄参数<br/>空文本/未知状态就地失败"]
    V --> S["PlanStore.update<br/>与当前状态比较"]
    S -->|相同| N[不写条目<br/>返回 changed=false]
    S -->|不同| W["session.append_custom('plan', {steps})"]
    W --> L["_load()：扫分支上最后一条合法 plan 条目"]
    L --> E["ToolExecutionEndEvent"]
    E --> P["_maybe_notify_plan<br/>revision 前进才发 PlanUpdateEvent"]
    P --> R[渲染器打印计划]
    P --> J["json/RPC：plan_update 事件"]
    P -.->|get_state| Q[plan_wire]
```

三个刻意的决定：

1. **custom 条目，不进上下文。** 投影对它返回零条消息。写进上下文的计划每改一次
   状态就多一条消息，还要为它挑压缩切点；模型的"当前视图"由工具结果承担，
   每次都给完整表。
2. **整表覆盖 + 相同跳过。** 模型每个回合都可能重复同一份表；`revision` 只在真的
   变化时前进，事件层据此去重（`_plan_notified_revision`）。
3. **恢复走分支不走进上下文。** 压缩摘掉的是上下文投影，`get_branch()` 的
   `parent_id` 链还挂着全部条目；`/plan` 与 `context_status` 因此活过压缩、
   活过 `/resume`、活过进程重启。坏条目跳过并留 warning，不让历史数据卡死会话。

### 2.3 question 的两条通道

```mermaid
flowchart LR
    subgraph 工具["question 工具执行"]
        A[构造 QuestionRequest] --> B{通道}
    end
    B -->|REPL| C["request_question<br/>渲染选项 → read_line"]
    B -->|RPC| D["question_request 记录<br/>等 question_response 命令"]
    B -->|print/json| E["无通道 → 立即取消"]
    C --> F["QuestionAnswer<br/>序号=选择 / 文本=补充 / 空行=取消"]
    D --> F
    E --> F
    F --> G["取消或空回答 → is_error 结果<br/>提示采用默认假设"]
    F --> H["有回答 → 工具结果回到模型上下文"]
```

与权限通道（`PermissionPrompt` / `ApprovalAnswer`）刻意同构，但类型分开：
权限问"能不能做"，提问问"你要哪一个"，共用类型会让两边长出对方不需要的字段。

四个收尾规则都在工具层落定，运行模式只管"把用户的话带回来"：

- 客户端离线、`abort`、`new_session` → 挂起提问全部收成取消（与
  `_deny_pending_permissions` 同一套三处调用点）；
- 空行与 `n` 等价于取消（REPL）；`selected`/`custom` 双缺省等价于取消（RPC）；
- 取消与空回答的 `is_error` 文本都给出"采用默认假设并写明"的出路；
- 全序号但越界（`999`）按用户的原话处理（custom 文本），不猜。

### 2.4 plan 模式与两个新工具的接缝

`plan` 运行模式在 S36 已经实现，本切片只验证接缝：`--permission-mode plan` 下
`update_plan` / `question` / 四个只读工具放行，`write`/`edit`/`bash` 拒绝，
`plan.md` 的写入放行。`question` 工具本身不改任何文件，所以它在
`READ_ONLY_TOOLS` 之外单独住在 `PLAN_TOOLS` 里。

### 2.5 提示词规则放工具里，不放 preamble

`update_plan` 的三条 guideline（先读再计划、只有一个 in_progress、完成前验证并
汇报）挂在工具自己的 `PROMPT_GUIDELINES` 上：`--tools` 白名单里没有这个工具的
会话（只读子代理、S40 的 explore 代理）不会被要求"先给计划"。
`_build_rules` 的去重保证同一句话不会因为工具列表重复而出现两次。

## 3 设计取舍与 Agent 知识

### 3.1 为什么状态只有三档

`pending` / `in_progress` / `completed` 之外没有 `blocked` / `failed`：这两种情况
在对话里由模型用一句话说清（"第三步被缺凭证挡住了"），塞进枚举只会诱导模型把
解释也写成枚举值，界面反而少了上下文。

### 3.2 为什么工具结果是模型唯一能看到计划的地方

工具结果每次都给**完整**计划（含每步状态），而不是一句"已更新"。模型不持会话对象，
它对计划的全部认知来自上下文；让它凭记忆复述步骤，下一步就会记错序号。反过来，
历史版本不需要进上下文——"第 2 版和第 3 版的差别"对完成任务没有帮助。

### 3.3 事件在 `tool_execution_end` 之后发

`_maybe_notify_plan` 排在 Agent 事件转发之后：订阅者先看到"工具执行完了"，
再看到"计划变成了什么"。第一次实现顺序反了，界面会先画新计划再收工具摘要，
视觉上"计划在工具结束前就变了"。事件顺序即渲染顺序，顺序是契约。

### 3.4 取消必须是数据，而且必须指出路

把取消伪装成空回答，模型会以为用户说了什么，然后按一个不存在的选择继续做下去。
`is_error` + "请采用最合理的默认假设继续，并在最终回答里写明你采用了什么假设"
给了模型明确的下一步；真实端点验证了这条出路有效（choice.txt 写出了带理由的
默认选择）。

### 3.5 通道晚绑定：与批准通道同一个模式

`build_session` 在 REPL / RPC 对象构造**之前**跑，而提问通道属于交互方。
CLI 用一个可变闭包单元（`question_handler`）+ `dispatch_question` 延迟读取，
`bind_question(server.request_question)` / `question_handler = repl.request_question`
在模式对象构造后回填。print/json 不回填，每次提问按取消收尾——
没有交互方时"立刻取消"比"挂在一个永远不会到的答案上"正确。

### 3.6 工具与会话必须共享同一个 PlanStore 实例

`build_session` 里 `PlanStore(session=target)` 只造一次，同时交给
`create_update_plan_tool` 与 `AgentSession(plan=...)`。测试里踩过把两份 store
分别给两边的情况：工具写了计划，`/plan` 与事件层永远看不到。计划是会话状态，
不是工具私有状态——这与"检查点跟着会话走"是同一条规则。

### 3.7 cwd 不存在时 git 的报错会撒谎

实测中发现：`--cwd` 指向不存在的目录时，检查点的 `git init` 抛
`FileNotFoundError`，被映射成"找不到 git 可执行文件"。子进程的 cwd 与可执行文件
缺失抛同一个异常类型，`Git` 运行器无法区分。这是 S38 的已知边界，S39 的实测
脚本通过"先建目录"绕开；正确修法（区分两种 errno）留给缺陷修复切片。

## 4 验证

### 4.1 本阶段测试

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s39-XXXXXX)" uv run pytest \
  packages/braid-coding-agent/tests/session/test_plan_store.py \
  packages/braid-coding-agent/tests/session/test_plan_events.py \
  packages/braid-coding-agent/tests/tools/test_plan_tools.py \
  packages/braid-coding-agent/tests/tools/test_question_tool.py \
  packages/braid-coding-agent/tests/repl/test_plan_question.py \
  packages/braid-coding-agent/tests/modes/test_rpc_plan_question.py \
  tests/cli/test_plan_mode.py -q
```

```
73 passed in 9.89s
```

### 4.2 全量

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s39-verify-XXXXXX)" make verify
```

```
uv run ruff check .            → All checks passed!
uv run ruff format --check .   → 314 files already formatted
uv run pyright                 → 0 errors, 0 warnings, 0 informations
uv run pytest -q               → 1838 passed, 4 skipped, 51 deselected
                                 （基线 1766 → 1838，+72 项；deselect 多 1 项是 network 实测用例）
```

4 个 skip 是沙箱强制测试（本机 `sandbox-exec` 探测失败，S37 已知限制），
51 个 deselected 是默认排除的 network 标记用例（含本切片新增的
`tests/cli/test_plan_live.py`）。

### 4.3 真实端点实测

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s39-live-XXXXXX)" \
uv run --env-file .env pytest tests/cli/test_plan_live.py -m network -q -s
```

```
[live] runs=5 requests=5 tools=['update_plan', 'question', 'write', 'read']
[live] plan_versions=[1] completed=0/4
[live] choice='你取消了命名风格的选择，因此我默认采用 camelCase，因为它在 JavaScript/TypeScript 生态中最通用，也最省字符。'
[live] final=''
1 passed in 6.68s
```

- **请求预算 5/5**：`spend()` 按 `turn_start` 计数，触及上限立即中止；
  `--max-tokens 300` 控制单次输出体积。
- 验收 1（先计划后动手）：事件流顺序为 `update_plan → question → write`，
  计划调用早于一切实际动作；
- 验收 4（取消后改用默认假设）：json 模式没有交互通道，`question` 收到
  `is_error` 结果，模型随后写出 `choice.txt`，内容明确写出
  "用户未作答，故选默认"与理由；
- 模型没有再调一次 `update_plan` 标记完成（`plan_versions=[1]`）——"执行中更新"
  的确定性由离线用例 `test_changed_update_dispatches_again` 固定，真实模型行为
  不稳定属预期，不是本切片的缺陷。

开发过程中同一测试共真实执行了 3 轮（5 + 5 + 5 = 15 次请求）：第一轮验证双用例
预算、第二轮单独验证计划用例、第三轮为最终合并用例；每轮都 ≤5 次。

## 5 尚未覆盖的场景与已知限制

1. **`/plan` 不能切换运行模式。** 进入 plan 模式仍要 `--permission-mode plan`
   （S36 的设计：模式在启动时定稿）。运行中切换模式需要解冻 `PermissionSettings`，
   属于权限切片的后续工作。
2. **计划没有多选/依赖关系。** 三档线性步骤表覆盖 Codex 的 `update_plan` 形状；
   步骤依赖图属于更上层的产品能力。
3. **坏计划条目只跳过不修复。** `plan_from_data` 拒绝坏形状时 `_load` 退回更早
   条目并留 warning；没有提供"编辑历史计划条目"的工具。
4. **`question` 没有超时。** 权限批准有 `approval_timeout_seconds`，提问挂起
   只靠"客户端离线 / abort / 换会话"三个事件收尾。一个挂着 stdin 但不回答的
   RPC 客户端会让 run 一直等下去（与权限通道同样的行为）。
5. **REPL 提问占用同一个输入通道。** 提问期间用户不能 steer——与权限批准相同
   的限制，`braid_agent` 的串行预检保证了不会出现两次询问抢输入。
6. **真实模型不总是重复更新计划。** prompt 规则只是引导；行为评测（S47）才能
   把"执行中更新"变成可度量的指标。
