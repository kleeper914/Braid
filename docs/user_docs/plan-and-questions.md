# Braid 的计划、规划模式与澄清工具（update_plan / submit_plan / question）

本文讲清楚三件事：**模型怎么把一个多步骤任务变成一份可审阅、可恢复的步骤表**、
**怎么进入规划模式、产出一份实施计划并等用户批准**，以及**模型在歧义处怎么向用户
提问、用户取消之后会发生什么**。内容来自本仓库的实现（`session/plan.py`、
`session/plan_mode.py`、`tools/plan.py`、`tools/submit_plan.py`、`tools/question.py`、
`questions.py`），文中给出的文件与类名都能在源码里找到。

这也是 Agent 面试的高频考点：**Plan-and-Execute、上下文管理（计划为什么不进上下文）、
Human-in-the-loop 的交互协议、只读模式为什么必须在工具层拦**。第 10 节把这些考点
单独列出来。

阅读前不需要了解任何一家产品的实现；第 3 节把用到的名词单独解释，后文遇到
`revision`、`custom` 条目、`question_request`、`restore_mode` 时回头看那一节即可。

---

## 1 问题：模型缺一张"做到哪一步"的表，也缺一个"先别动手"的挡板

一个没有计划机制的编码 Agent，接到"为认证模块补测试并运行"这样的多步骤任务时，行为由模型自由发挥：

| 现象 | 根因 |
|---|---|
| 直接开始改文件，漏掉探索与验证 | 上下文里没有任何东西要求"先计划" |
| 用户无法在执行前审阅 | 没有一个结构化的中间产物可供确认 |
| 压缩或恢复之后"做到哪一步"丢失 | 进度只存在于模型的"记忆"（上下文）里 |
| 遇到歧义只能瞎猜或停机 | 模型没有向用户发起结构化提问的能力 |
| 只想让 Agent 看看代码，它却开始改 | 没有"只读"这个会话级的工作方式 |

Braid 用三个机制覆盖这三种需求，它们互相独立、可以同时存在：

- **`update_plan`：模型 → 用户与未来回合**。把步骤表写进会话树，让用户看得到进度、让恢复后的会话看得到历史、让模型自己看得到当前状态。
- **`submit_plan` + 规划模式：模型 → 用户，停下来等批准**。把一份完整实施计划交给用户审阅，批准之后才动手。
- **`question`：模型 → 用户，同步等待**。把"你想用 MySQL 还是 SQLite？"变成一次结构化的往返。

---

## 2 全景：一次带计划的任务流

```mermaid
flowchart TB
    U["用户：为认证模块补测试并运行"] --> S["AgentSession.prompt"]
    S --> L["Agent 循环"]
    L --> T1["update_plan<br/>步骤表 → 会话树 custom 条目"]
    T1 --> E1["PlanUpdateEvent<br/>渲染器打印计划 · 状态行出现进度"]
    L --> T2["read auth 模块"]
    L --> T3["edit 测试文件"]
    T3 --> T4["update_plan（标记完成）"]
    T4 --> E2["plan_update 第二版"]
    L --> T5["bash pytest"]
    T5 --> A["最终回答<br/>报告验证结果"]
    A -.->|压缩只影响上下文| TREE["custom 条目仍在树上<br/>/resume 后 /plan 原样显示"]
```

两条数据流并行：

1. **模型上下文流**：`update_plan` 的工具结果（完整计划摘要）作为 `toolResult` 进转录——这是模型每次更新计划时的"当前视图"。
2. **会话树流**：计划本体存成 `custom` 条目，**不进上下文**——这是跨压缩、跨恢复的持久层。

理解这两条流的分工，是理解整个设计的钥匙。

---

## 3 名词

### 3.1 custom 条目

会话 JSONL 树上的一种条目（`session/entries.py` 的 `CustomEntry`），带 `customType` 命名空间。投影函数 `session_entry_to_context_messages` 对它返回**零条消息**——它是"树上的事实"，不是"模型看到的内容"。Braid 用它存计划（`customType == "plan"`）；扩展也用同一机制存自己的状态。

### 3.2 revision

计划被真实改写的次数（树上第几条 `plan` 条目，从 1 开始；0 表示从来没有过计划）。三个用途：

- 界面判断"这次和上次是不是同一版"（重复提交不重画）；
- 会话层判断"要不要发 `PlanUpdateEvent`"（`_plan_notified_revision`）；
- 用户在 `/plan` 里看到"第 3 版"，知道计划改过几次。

### 3.3 三档状态

`pending` / `in_progress` / `completed`。没有 `blocked`、`failed`——这两种情况应该由模型用一句话解释，而不是塞进枚举让界面丢上下文。

### 3.4 提问通道（QuestionHandler）

一个异步回调 `(QuestionRequest, CancelToken) -> QuestionAnswer`，由运行模式实现：REPL 读一行输入，RPC 配对一条命令，print/json 干脆没有。**取消用 `cancelled=True` 表达，不用 `None`**——两种通道返回同一种类型，工具侧不需要写两套分支。

### 3.5 plan 权限模式与规划模式

名字里都有 plan，是两个层次的东西：

- **`plan` 权限模式**（`PERMISSION_MODES` 之一，与 `read-only` / `accept-edits` /
  `full` 并列）是工具层的硬边界：拒绝写操作、只放行只读工具与计划工具。
- **规划模式**（`session/plan_mode.py` 的 `PlanMode`）是会话的工作方式：只读探索 →
  澄清 → 产出计划 → 等用户批准。它进入时把权限引擎切到 `plan`，退出时切回进入前的
  那个模式。

进入规划模式只有一条路：`/plan`（或 RPC/HTTP 的 `plan` 命令）。`--permission-mode plan`
只是把权限模式定成 `plan`，没有规划指引、没有 `submit_plan`、没有审批——它回答
"能不能写"，不回答"这一段会话在做什么"。

状态写在会话树上的 `custom` 条目（`customType == "plan_mode"`），含 `active`、`goal`、
`plan`、`revision`、`approved`、`restore_mode`。恢复会话时按最后一条条目重建状态，
并把权限引擎对账到 `plan`——只读承诺不能只存在于内存里。

---

## 4 update_plan：写表、存表、报表

### 4.1 工具的参数与结果

参数（`tools/plan.py` 的 `UPDATE_PLAN_PARAMETERS`）：

```json
{
  "steps": [
    {"step": "读认证模块", "status": "completed"},
    {"step": "补单元测试", "status": "in_progress"},
    {"step": "运行 pytest", "status": "pending"}
  ]
}
```

三条硬规则：

- **整表覆盖**。每次调用都要把完整列表发过来（包括已完成的步骤，标 `completed`）。不做增量补丁，因为"漏发一步"在增量语义下无法与"删除一步"区分。
- **至少一个 in_progress**。提示词规则要求"只保持一个步骤在进行"——多个 in_progress 会让界面的"正在做"失去指向。
- **schema 校验失败就地报错**。空 `step` 文本、未知状态都抛 `ValueError`，循环把它折成 `is_error` 结果，模型看到的是可修改的错误。

结果（模型看到的那份文本）：

```
计划（1/3 完成，第 2 版）：
[x] 1. 读认证模块
[>] 2. 补单元测试
[ ] 3. 运行 pytest
```

**为什么结果必须是完整计划而不是一句"已更新"**：模型不持会话对象，它对计划的全部认知来自上下文。让它凭记忆复述步骤，下一步就会记错序号。而历史版本不进上下文——"第 2 版和第 3 版的差别"对完成任务没有帮助。

### 4.2 存储：PlanStore

`session/plan.py` 的 `PlanStore` 是一个会话一份的状态对象（与 `PermissionEngine` 同构，`/clear` 与 RPC `new_session` 换会话时一起换掉）：

```mermaid
flowchart LR
    A["update(steps)"] --> B{"与当前状态相同？"}
    B -->|是| C["不写条目<br/>返回 changed=false"]
    B -->|否| D["append_custom('plan', {steps})"]
    D --> E["_load()：扫分支<br/>最后一条合法条目胜出"]
    E --> F["state: PlanState<br/>steps · revision · updatedAt"]
```

三个值得记住的细节：

1. **相同跳过**。模型每个回合重复同一份表是常态；为它追加一条一模一样的条目既浪费磁盘，也让 `revision` 失去"计划改过几次"的含义。
2. **恢复按分支**。`PlanStore.__init__` 调 `_load()`，遍历 `SessionManager.get_branch()`（走 `parent_id` 链），取最后一条合法的 `plan` 条目。坏条目跳过并留 warning，退回更早那条——一条写坏的历史数据不应该让会话起不来。
3. **压缩不影响它**。压缩（S15）摘掉的是**上下文投影**里压缩点之前的条目；`get_branch()` 走的是树链，全部条目都还在。所以 `/resume`、压缩、进程重启之后 `/plan` 立即给出同一份表（验收 3）。

### 4.3 事件：PlanUpdateEvent

`AgentSession._on_agent_event` 在收到 `ToolExecutionEndEvent` 且满足三个条件时发 `PlanUpdateEvent`：

- `tool_name == "update_plan"`；
- 执行成功（`is_error=False`）；
- `plan.state.revision` 比上次通知过的版本新。

```python
# session/agent_session.py（节选）
async def _maybe_notify_plan(self, event: ToolExecutionEndEvent) -> None:
    plan = self._plan
    if plan is None or event.tool_name != "update_plan" or event.is_error:
        return
    state = plan.state
    if state.revision == self._plan_notified_revision:
        return
    self._plan_notified_revision = state.revision
    await self._dispatch(PlanUpdateEvent(state=state))
```

**事件顺序是契约**：`plan_update` 在 `tool_execution_end` **之后**发出。第一次实现顺序反了——界面先画新计划、再收工具摘要，视觉上"计划在工具结束前就变了"。事件顺序即渲染顺序。

消费方拿到什么（`session/plan.py` 的 `plan_to_wire`）：

```json
{
  "type": "plan_update",
  "plan": {
    "steps": [{"step": "读 notes.txt", "status": "in_progress"}],
    "revision": 1,
    "total": 2,
    "completed": 0,
    "updatedAt": "2025-10-09T08:53:20.000Z"
  }
}
```

`completed`/`total` 冗余给出，客户端不必自己数。

---

## 5 question：模型主动问，用户同步答

### 5.1 为什么需要工具，而不是让模型在文本里问

模型**已经**可以在回答里写"你想用 MySQL 还是 SQLite？"然后结束回合。这条路有两个真实问题：

1. 用户要重新组织一句话，模型要重新理解一遍，两边都在猜；
2. 用户的回答会作为普通 user 消息进转录，与"任务要求"混在一起——一个已经被回答过的疑问，三次压缩之后会重新变成一段没有上下文的对话。

工具化的提问把这件事变成**一次同步往返**：问题有结构（选项、是否多选），答案有结构（选了哪几个、补充了什么），并以 `toolResult` 形式回到模型——明确挂在这次调用上。

### 5.2 数据形状（questions.py）

```python
@dataclass(slots=True, frozen=True)
class QuestionOption:
    label: str
    description: str = ""

@dataclass(slots=True, frozen=True)
class QuestionRequest:
    question: str
    options: tuple[QuestionOption, ...] = ()   # 空列表 = 自由文本提问
    multiple: bool = False
    header: str = ""                            # UI 的分组行

@dataclass(slots=True, frozen=True)
class QuestionAnswer:
    selected: tuple[str, ...] = ()
    custom: str = ""
    cancelled: bool = False

    @property
    def is_empty(self) -> bool: ...
```

`selected` 与 `custom` 可以同时存在（选了 A 又补充一句）。两者都空按取消处理——"用户回答了空字符串"不是真实存在的输入。

### 5.3 两条通道

**REPL**（`modes/repl.py` 的 `request_question`）：

```
── 提问 ──────────────────
用哪个数据库？
  1. MySQL（已有实例）
  2. SQLite
· 输入序号（单选）、直接输入文字回答；回车或 n 取消
```

解析规则刻意保守：

| 输入 | 语义 |
|---|---|
| `2` | 选择选项 2 |
| `1, 2` | 多选（单选模式只取第一个） |
| `用 Postgres` | 补充文本（custom） |
| 空行 / `n` / `取消` | 取消 |
| `999`（越界序号） | 原样作为 custom 文本——不猜 |

**RPC**（`modes/rpc.py`）：服务端写一条 `question_request` 记录并挂起工具调用：

```json
{
  "type": "question_request",
  "requestId": "question-1",
  "question": "用哪个数据库？",
  "header": "",
  "options": [{"label": "MySQL", "description": "已有实例"}, {"label": "SQLite"}],
  "multiple": false
}
```

客户端用同名命令配对回答（`requestId` 关联**一次提问**，命令 `id` 关联**一条命令**，两者分开——与权限请求同一个约定）：

```json
{"id": "q1", "type": "question_response", "requestId": "question-1", "selected": ["SQLite"]}
```

服务端收到后写一条 `question_response` 作为审计确认，工具调用恢复，答案变成工具结果回到模型。

### 5.4 取消语义：is_error + 出路

三种情况都折成 `is_error` 结果（`tools/question.py`）：

| 情况 | 结果文本（给模型） |
|---|---|
| 通道为 None（print/json 模式） | 用户没有回答这个问题（已取消）。请采用最合理的默认假设继续，并在最终回答里写明你采用了什么假设、为什么。 |
| 用户取消 | 同上 |
| 空回答 | 用户没有给出有效回答（……按取消处理）。请按默认假设继续，并说明你的假设。 |

**为什么必须是 `is_error` 而不是空回答**：把取消伪装成空回答，模型会以为用户说了什么，然后按一个不存在的选择继续做下去。`is_error` + 明确的出路给了模型清晰的下一步。

三个收尾时机保证"提问永远不会吊死"：

- 客户端离线（stdin 关闭）；
- `abort`（运行被取消）；
- `new_session`（会话切换）。

三个事件点上，`_deny_pending_questions()` 把所有挂起提问收成 `cancelled=True`——与 `_deny_pending_permissions` 同一套调用点。

### 5.5 通道的晚绑定

`build_session` 在 REPL/RPC 对象构造**之前**运行，而提问通道属于交互方。CLI 的做法与批准通道（S36）完全一致：

```python
# cli.py（节选）
question_handler: QuestionHandler | None = None

async def dispatch_question(request, signal):
    handler = question_handler
    if handler is None:
        return QuestionAnswer(cancelled=True)
    return await handler(request, signal)

# build_session 里：
tools.append(create_question_tool(dispatch_question))

# REPL 分支：
question_handler = repl.request_question
# RPC 分支：
bind_question(server.request_question)
```

print/json 模式不回填 → 每次提问按取消收尾。**没有交互方时，立刻取消比挂在一个永远不会到的答案上正确。**

---

## 6 只读边界：模式先判，规则后判

`plan` 模式（`permissions/policy.py` 的 `mode_block_reason`）：

| 工具 | plan 模式下 |
|---|---|
| `read` `grep` `find` `ls` `lsp` | 放行 |
| `update_plan` `question` `submit_plan` | 放行（`PLAN_TOOLS`） |
| `skill` `task` | 放行（技能正文只读；子代理继承同一个只读模式） |
| `webfetch` `websearch` | 按 `default` 与域名规则，不放宽出网 |
| `write` `edit` `format`（目标是 plan.md/PLAN.md） | 放行 |
| `write` `edit` `format`（其他路径）、`verify` | 拒绝，理由写进工具结果 |
| `bash` | 只有**结构判定确认只读**时放行（见 §6.1） |
| MCP 工具、扩展工具 | 拒绝：副作用未知，失败关闭 |

拒绝是一条数据（`is_error` 结果 + 中文理由），不是异常：模型看到"plan 模式拒绝调用
write"后可以继续探索，用户在界面上看到拒绝原因。

模式级拒绝发生在规则判定**之前**，所以批准提示里的"允许"不能把它翻过来：
`PermissionEngine.authorize` 先拿到 `deny`，就不会走批准通道。批准计划与批准某次
工具调用是两件事。

### 6.1 命令行为什么按 argv 判

"命令里没有 `rm` 就安全"会被两条路绕开：`git commit` 里没有危险词，
`python -c "open('f','w')"` 里也没有。`permissions/readonly.py` 因此按段检查
程序名与参数：

1. 含动态求值（`$(...)`、反引号、heredoc、`bash -c`）→ 拒绝；
2. 含重定向（`>`、`>>`、`<`）→ 拒绝；`2>&1` 这类文件描述符复制与 `>/dev/null`
   除外，它们只改变输出去处；
3. 程序必须在只读白名单里（`ls` `cat` `head` `git` `find` `rg` 等）；
4. 逐程序拒绝写文件或执行外部程序的参数（`find -delete`、`sort -o`、`git --output`、
   `git --ext-diff`）；
5. `git` 的子命令必须在只读表里（`status` `diff` `log` `show` `rev-parse` 等），
   `git -c` 这类能改配置的全局选项不在表里；
6. 命令行里出现的凭证文件名（`.env`、`*.pem`、`id_rsa*`）→ 拒绝。

未列出的程序与参数一律拒绝：漏掉一种写法等于规划模式被绕开，多拒绝一条命令只是
模型换用 `read`。

### 6.2 子代理不能绕过

`task` 在规划模式放行，前提是子代理也受同样约束。派生时 `SubagentRuntime` 把
**父会话当前**的权限模式写进 `SpawnRequest.permission_mode`，装配层按
`clamp_permission_mode(parent_mode, spec.permission_mode)` 取更严的一个。只看启动
配置会让"运行中切到只读或规划模式"对子代理失效。

---

## 7 用户看到什么

### 7.1 运行中：计划实时打印

每次计划真实变化，渲染器（`render/stream.py` 的 `_on_plan_update`）打印：

```
✓ update_plan · 0ms · 78B
· 计划（第 1 版 · 0/2 完成 · 正在做：读 notes.txt）：
  [>] 1. 读 notes.txt
  [ ] 2. 总结内容
```

- `[x]` 完成、`[>]` 进行中、`[ ]` 待办；
- 同一版重复提交**不**重画（revision 去重）；
- 清空计划只打一句"计划已清空"（一份空列表印出来等于噪音）；
- 非交互终端（管道）同样输出纯文本，事件顺序不变。

### 7.2 状态行：始终可见的进度

```
faux/faux-1 · 上下文 2.0% · $0.0000 · 工具 10 个 · 计划 1/2 · 正在做：补单元测试 · /help 帮助 · Ctrl+C 取消
```

计划为空时这一段整个消失，不给状态行加噪音。

### 7.3 `/plan`：进入规划模式、查看、批准、退出

`/plan` 有五种用法，按第一个词区分：

| 输入 | 行为 |
|---|---|
| `/plan` | 进入规划模式（已在模式内则显示当前状态） |
| `/plan <目标>` | 带目标进入，并立即发起一轮只读规划 |
| `/plan show` | 显示模式、计划正文与执行步骤表，不切换模式 |
| `/plan approve` | 批准当前待批计划并开始实施 |
| `/plan off` | 退出规划模式（不执行计划） |

**带目标进入**是主路径：

```text
braid> /plan 给项目加 MCP Server 支持
· 已进入规划模式（只读）：给项目加 MCP Server 支持。只读探索之后用 submit_plan 提交计划。
· 实施计划（第 1 版 · 给项目加 MCP Server 支持）：
# 实施计划
## 目标 ...
## 实现方案 ...
· 计划已提交，等待批准；批准之前不会产生任何文件改动
提问
· 实施计划（第 1 版）
以上计划是否批准？
  1. 批准并开始执行（退出规划模式，按这份计划实施）
  2. 继续修改计划（保持规划模式，说明要改什么）
  3. 退出规划模式（不执行这份计划）
```

选 `1` 之后：权限模式恢复成进入前的那个，下一轮的输入是"计划已获批准，按计划开始
实施"，系统提示词里带上完整计划（`<approved_plan>`）。选 `2` 时会再问一句"要改
什么"，把意见作为下一轮输入发回模型；选 `3` 只退出模式，不执行。

**只读是硬约束。** 规划期间模型想调用 `write` / `edit` / `bash` 修改文件，会在工具
执行前被拒绝，磁盘上没有副作用；用户在批准提示里点"允许"也翻不过来。

**模式会一直生效。** 进入之后每一条普通消息都在规划模式里处理（只读、带规划指引），
直到用户批准或 `/plan off`。进程重启、`/resume`、上下文压缩之后状态仍在。

**审批只在回合边界发生。** 计划提交后，REPL / TUI 在那一轮结束时问一次；非交互入口
（`print`、`json`）不会问，计划停在待批状态，需要 `plan approve`（RPC / HTTP）或
在有交互的入口里 `/plan approve`。批准会切权限模式，而系统提示词按回合计算——在
一次 run 中间切会让两者对不上，所以审批被放在两次 run 之间。

`/plan show` 的完整视图：

```text
braid> /plan show
规划模式
· 状态：规划中（只读）· 目标 加 MCP 支持 · 第 1 版 · 等待批准
实施计划（第 1 版）
# 实施计划
...
执行步骤
· 第 1 版 · 0/2 完成 · 更新于 2025-11-23T06:30:00.000Z
  [>] 1. 读 mcp 模块
  [ ] 2. 加客户端
```

「实施计划」是规划模式产出的文档，「执行步骤」是 `update_plan` 记的步骤表，两者
可以同时存在，也可以只有其中一个。

### 7.4 状态行与 `/status` 的模式指示

规划模式生效时，状态行多一段：

```text
faux/faux-1 · 上下文 2.0% · $0.0000 · 工具 10 个 · 规划模式（只读） · 计划 1/2 · 正在做：读代码 · /help 帮助 · Ctrl+C 取消
```

`/status` 的模式一行给出更完整的状态：

```text
· 模式：规划中（只读）· 目标 加 MCP 支持 · 第 1 版计划待批
· 模式：正常执行 · 第 1 版计划已批准
· 模式：正常执行
```

### 7.5 提问的交互

```
── 提问 ──────────────────
用哪个数据库？
  1. MySQL（已有实例）
  2. SQLite
· 输入序号（单选）、直接输入文字回答；回车或 n 取消
2
✓ question question=用哪个数据库？ · 0ms · 21B
好的，按你选的数据库继续。
```

取消时：

```
✗ question question=用哪个数据库？ · 0ms · 54B
（模型收到 is_error 结果，改用默认假设继续，并在最终回答里写明假设）
```

### 7.6 RPC / JSON 客户端

- `get_state.data.plan`：当前计划（没装配或没提交过步骤时无此键）；
- `get_state.data.planMode`：规划模式状态（`active` / `goal` / `plan` / `revision` /
  `approved` / `restoreMode`）；
- `plan_update` 事件：与 `--mode json` 完全同形；
- `plan_mode` 事件：`reason` 说明是进入、提交、批准、要求修改还是退出；
- `{"type":"plan","action":"enter|approve|leave"}`：进入、批准、退出；
- `question_request` / `question_response`：提问配对与审计；
- 客户端不回答就关 stdin：挂起提问按取消收尾，run 正常落盘结束。

---

## 8 一次 run 里发生了什么（源码路径）

```mermaid
flowchart TD
    A["模型输出 toolcall: update_plan"] --> B["loop：schema 校验<br/>braid_ai/validation.py"]
    B --> C["权限引擎：plan 模式放行 PLAN_TOOLS<br/>permissions/engine.py"]
    C --> D["工具执行 tools/plan.py<br/>PlanStore.update"]
    D --> E["树：session.append_custom('plan', ...)"]
    E --> F["ToolExecutionEndEvent"]
    F --> G["AgentSession._maybe_notify_plan<br/>revision 前进才发 PlanUpdateEvent"]
    G --> H["渲染器 / json / RPC"]
    A2["模型输出 toolcall: question"] --> B2["权限引擎放行"] --> D2["工具执行 tools/question.py"]
    D2 -->|REPL| E2["repl.request_question<br/>读一行 stdin"]
    D2 -->|RPC| F2["question_request ↔ question_response"]
    D2 -->|无通道| G2["QuestionAnswer(cancelled=True)"]
    E2 --> H2["工具结果 → 模型上下文"]
    F2 --> H2
    G2 --> I2["is_error 结果 → 模型改用默认假设"]
```

装配清单（`assembly.py` 的 `SessionAssembler.build`）：

- 默认工具白名单：`BUILTIN_TOOL_NAMES`（十六个内建工具）；
- `PlanStore(session=target)` 造一次，**同一个实例**交给工具与 `AgentSession(plan=...)`；
- `PlanMode(session=target, engine=permission_engine)` 造一次，`submit_plan` 工具挂在它上面；
  `submit_plan` 不占白名单位置——它只在规划模式生效期间进入可执行集合；
- `--tools read,bash` 可以把两个计划工具排除（排除后脚本硬点 `update_plan` 会得到"未知工具"的 `is_error` 结果）。

规划模式的一次提交与批准：

```mermaid
flowchart TD
    A["模型输出 toolcall: submit_plan"] --> B["权限引擎：plan 模式放行 PLAN_TOOLS"]
    B --> C["tools/submit_plan.py<br/>PlanMode.submit"]
    C --> D["树：session.append_custom('plan_mode', ...)"]
    D --> E["PlanModeEvent(reason='submitted')"]
    E --> F["渲染器完整打印计划"]
    F --> G["ToolExecutionEndEvent"]
    G --> H["回合结束"]
    H --> I["REPL/TUI：question 三选一"]
    I -->|批准| J["AgentSession.approve_plan<br/>引擎切回 restore_mode"]
    J --> K["PlanModeEvent(reason='approved')"]
    K --> L["下一轮：提示词带 <approved_plan>"]
    I -->|修改| M["保持规划模式，意见作为下一轮输入"]
    I -->|退出| N["leave()，不执行"]
```

---

## 9 三家产品的做法

| 维度 | Claude Code | Codex CLI | OpenCode | Braid |
|---|---|---|---|---|
| 计划工具 | Task/TodoWrite | 内置 `update_plan` | `todowrite` | `update_plan` |
| 计划存储 | 会话内任务列表 | 会话内 | 会话内 + todo API | **会话树 custom 条目**（跨压缩/恢复） |
| 规划模式 | Plan 权限模式（`/plan <目标>` 进入，Shift+Tab 切换） | 只读沙箱 + 审批 | Build/Plan 双主代理（Tab 切换） | `/plan` 进入会话级规划模式，状态写会话树 |
| 计划审批 | 计划完成后的确认动作 | 依赖审批策略 | 工具权限 | `submit_plan` + 回合边界的 `question` 三选一 |
| 只读约束 | 工具白名单 + 权限模式 | 只读沙箱 | plan 代理默认拒绝编辑 | 模式硬限制 + 只读命令结构判定 + 子代理继承 |
| 澄清 | SDK 批准回调 | 运行中引导消息 | `question` 工具 | `question` 工具 |
| 提问协议 | 进程内回调 | 流内引导 | 工具权限 | `question_request`/`question_response` 配对 |

四家的 `/plan` 都是进入 Plan 模式的入口，可带任务种子。差别在于"模式活多久"：Braid
把模式做成会话状态（写会话树、跨压缩与恢复），因此进入之后每一条消息都在模式内，
直到用户批准或显式退出。

Braid 的差异点集中在**持久层**：多数工具把计划放在会话内存里，压缩后靠摘要续命；
Braid 把步骤表与规划模式都放树上的 `custom` 条目，投影返回零条消息，恢复即得。

---

## 10 面试考点

### 10.1 为什么计划不进模型上下文？

这是本题最高频的追问。三个理由：

1. **上下文成本**。一个五步任务至少五次状态变更；写进上下文就是五条消息，还要为它挑压缩切点（toolResult 中间不能切，见压缩模块的安全切点规则）。
2. **语义污染**。历史版本（"第 2 版改了什么"）对完成任务没有帮助，混进上下文只会稀释注意力。
3. **可恢复性**。存树上的条目在压缩、分支、进程重启后都在；存上下文的计划会被压缩摘要改写。

代价与补偿：模型看不到计划本体，所以 `update_plan` 的工具结果每次都给**完整**当前表——模型需要的"当前状态"由工具结果承担，持久层与上下文各管一半。

### 10.2 为什么状态只有三档？

`blocked`/`failed` 应该由模型用一句话解释。塞进枚举会诱导模型把解释写成枚举值（`status: "blocked_by_missing_credentials"`），界面反而丢失上下文。枚举的每一档都必须有**无歧义的界面呈现**。

### 10.3 为什么整表覆盖而不是增量更新？

增量补丁需要区分"漏发"与"删除"——模型漏发一步时，增量语义会把它当成删除。整表覆盖没有歧义，代价只是每点多发几个 token；schema 的 `required: ["step", "status"]` 让漏字段在入口就被挡住。

### 10.4 为什么取消是 is_error 而不是空回答？

把取消伪装成空回答，模型会以为用户说了什么，然后按一个不存在的选择继续做。`is_error` 结果在转录里明确标记"这次调用失败"，配合结果文本里"请采用默认假设并写明"的出路，模型有清晰的下一步。真实端点实测验证了这条路：模型写出 `choice.txt` 并说明"用户未作答，故选 camelCase，理由是……"。

### 10.5 为什么事件在 tool_execution_end 之后发？

事件顺序即界面渲染顺序。先发 `plan_update` 再发 `tool_execution_end`，用户会看到"计划变了，但工具还没结束"——因果倒置。会话层（`AgentSession`）转发 Agent 事件与派生事件的顺序是契约，协议测试把它钉住。

### 10.6 为什么提问与权限是两套类型？

两者都是"运行中问用户"，但语义不同：权限问**能不能做**（三档范围：once/session/deny），提问问**你要哪一个**（选项/多选/补充文本）。共用类型会让两边长出对方不需要的字段， eventually 语义漂移。相同的是**通道形态**（请求-应答、取消、离线收尾），所以结构上刻意同构：`PermissionPrompt/ApprovalAnswer` ↔ `QuestionRequest/QuestionAnswer`，`_deny_pending_permissions` ↔ `_deny_pending_questions`，连调用点都成对。

### 10.7 为什么 revision 去重发生在会话层而不是工具层？

工具层只回答"这次调用写了什么"，会话层才知道"上次通知过哪一版"。去重放在 `_maybe_notify_plan` 让三种调用路径（REPL、RPC、print）共享同一条规则；放在工具层会让每个运行模式各自实现一遍。

### 10.8 完成证据与计划的分工

计划回答"说好要做什么"，完成证据（S24 的 `completion_evidence`）回答"实际做了什么、验证没有"。两者在最终回答处汇合：改了文件却没跑验证时，会话追问模型一次；计划里标着 completed 但验证没跑的步骤，就是审计时要追问的地方。

### 10.9 规划模式为什么不能只靠提示词

提示词让模型"不想写"，权限引擎让它"写不了"。两者的可靠性差一个数量级：模型可以
被上下文里的另一段话带偏、可以在压缩后忘记规则、可以被用户一句"直接改吧"说服。
只读承诺必须落在**工具执行前**的判定上，判定要能被测试直接触发（`engine.authorize`），
而不是只能通过观察模型行为来间接验证。

`/plan` 在没有权限引擎时会直接报错，而不是退化成"只有提示词的规划模式"——一个
挡不住写操作的规划模式是危险的：用户以为自己在审阅，Agent 已经在改文件。

### 10.10 为什么审批必须在回合边界

系统提示词按回合计算（`PromptBuilder.patch_for` 在 `prompt()` 开头算一次补丁），
权限判定按每次工具调用计算。在一次 run 中间切模式，会出现一段"提示词说只读、
权限已放开"的窗口：模型可能因为提示词而拒绝动手，也可能因为权限放开而做出用户
没批准的动作。把审批放在 `prompt()` 返回之后，两侧看到的是同一个事实。

代价是批准之后要多一次模型请求（"按计划开始实施"），收益是每个边界的提示词与权限
一致——这个交换在任何时候都成立。

### 10.11 为什么只读命令要按 argv 判

字符串关键词判定两头都错：`git commit` 没有危险词却写仓库，`grep "rm -rf" docs`
有危险词却完全无害。按段取程序名与参数之后，判定对象变成"这条命令会调用什么程序、
带什么参数"，既能挡住 `sed -i`、`find -delete`、`git -c`，也不会误伤搜索命令。
默认拒绝是这套判定的前提：白名单不可能穷尽，方向必须偏向"多问一句"。

---

## 11 边界与失败模式

| 场景 | 行为 |
|---|---|
| `update_plan` 带空 `step` 文本 / 未知状态 | `ValueError` → `is_error` 结果，模型可改参重试 |
| 重复提交同一份表 | 不写条目、不发事件、结果照常返回完整摘要 |
| 清空计划（`steps: []`） | 写一条空计划条目（区分"清空过"与"从来没有"），界面显示"计划已清空" |
| 会话文件里的 plan 条目损坏 | 跳过并留 warning，退回更早的合法条目 |
| 压缩 / `/resume` / 进程重启 | 步骤表与规划模式都立即恢复 |
| RPC 客户端不回答就断开 | 挂起提问按取消收尾，工具得 `is_error`，run 正常落盘 |
| `abort` / `new_session` | 同上 |
| `--tools` 排除两个计划工具 | 模型调用得到"未知工具"错误；`/plan` 显示"没有装配" |
| `plan` 模式下 `write` 非计划文件 | 权限拒绝，理由进工具结果，磁盘无副作用 |
| `plan` 模式下 `bash` 跑修改性命令 | 权限拒绝，理由写明是哪条参数不能确认只读 |
| 规划模式下派生子代理 | 子代理按父会话当前模式钳制，同样只读 |
| 用户批准计划 | 权限模式恢复为进入前的那个，不放宽任何规则 |
| 规划模式下用户说"直接改吧" | 写操作仍被拒绝；模型被要求先交付计划并等批准 |
| `/plan` 不带参数 | 进入规划模式（已在模式内则显示状态），不发模型请求 |
| `/plan` 无权限引擎 | 直接报错，不退化成只靠提示词约束 |
| 计划提交后用户按 Ctrl+C | 计划保持待批，`/plan approve` 可以补上 |
| 运行中切模式（RPC 并发命令） | 拒绝："会话正在运行，不能在回合中途切换规划模式" |
| 模型不守规则（不更新计划、多个 in_progress） | 提示词只是引导，不做强制；护栏（回合上限、重复调用拦截）兜底 |
| `--cwd` 不存在的目录 + 检查点开启 | git 子进程起不来，报"找不到 git"（errno 混淆，S38 已知边界，见 learning/046 §3.7） |

---

## 12 快速上手

```bash
# 交互：直接交给模型，它会先给计划
uv run braid
> 为认证模块补测试并运行

# 只读审阅整段会话（只是权限模式，没有规划指引与审批）
uv run braid --permission-mode plan

# 进入规划模式：只读探索 → 提交计划 → 批准后开始实施
braid> /plan 为认证模块补测试列一个分步计划
braid> /plan show      # 看计划正文与步骤表
braid> /plan approve   # 跳过审批提问，直接批准
braid> /plan off       # 退出规划模式，不执行

# 排除计划工具
uv run braid --tools read,bash,edit

# RPC：订阅 plan_update / plan_mode，调用 {"type":"plan","action":"enter"}
# （见 README「RPC」一节与 tests/cli/test_plan_mode.py 的进程级用例）
```

相关文档：`docs/learning/061-plan-mode.md`（规划模式的状态、权限与审批设计）、
`docs/learning/046-plan-tasks-and-questions.md`（步骤表与提问的设计记录）、
`docs/learning/050-plan-command-with-goal.md`（`/plan` 接受目标的那次改动）、
`docs/user_docs/braid-agent-loop.md`（Agent 循环全景）、
`docs/user_docs/checkpoints-and-undo.md`（撤销与检查点）、
`docs/learning/043-permission-engine-and-run-modes.md`（权限模式的判定规则）。
