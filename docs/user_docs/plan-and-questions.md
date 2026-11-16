# Braid 的计划、任务清单与澄清工具（update_plan / question）

本文讲清楚两件事：**模型怎么把一个多步骤任务变成一份可审阅、可恢复的计划**，以及**模型在歧义处怎么向用户提问、用户取消之后会发生什么**。内容来自本仓库 S39 的实现（`packages/braid-coding-agent/src/braid_coding_agent/session/plan.py`、`tools/plan.py`、`tools/question.py`、`questions.py`），文中给出的文件与类名都能在源码里找到。

这也是 Agent 面试的高频考点：**Plan-and-Execute、上下文管理（计划为什么不进上下文）、Human-in-the-loop 的交互协议**。第 10 节把这些考点单独列出来。

阅读前不需要了解任何一家产品的实现；第 3 节把用到的名词单独解释，后文遇到 `revision`、`custom` 条目、`question_request` 时回头看那一节即可。

---

## 1 问题：模型缺一张"做到哪一步"的表

一个没有计划机制的编码 Agent，接到"为认证模块补测试并运行"这样的多步骤任务时，行为由模型自由发挥：

| 现象 | 根因 |
|---|---|
| 直接开始改文件，漏掉探索与验证 | 上下文里没有任何东西要求"先计划" |
| 用户无法在执行前审阅 | 没有一个结构化的中间产物可供确认 |
| 压缩或恢复之后"做到哪一步"丢失 | 进度只存在于模型的"记忆"（上下文）里 |
| 遇到歧义只能瞎猜或停机 | 模型没有向用户发起结构化提问的能力 |

Braid 在 S39 之前只有 `steer` / `follow_up`（用户主动插话），模型是单向输出。S39 补上两个工具，方向相反：

- **`update_plan`：模型 → 用户与未来回合**。把步骤表写进会话树，让用户看得到进度、让恢复后的会话看得到历史、让模型自己看得到当前状态。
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

### 3.5 plan 运行模式

S36 权限引擎的四种模式之一（`read-only` / `plan` / `accept-edits` / `full`）。`plan` 模式放行四个只读工具 + 两个计划工具 + `plan.md` 写入，拒绝其余一切写操作。进入方式有两种：

- 启动时定下：`braid --permission-mode plan`，整段会话都处于 plan 模式；
- 单次请求临时进入：在 REPL 里执行 `/plan <目标>`，只把这一次规划请求切到 plan 模式，请求结束自动恢复原模式（见 §7.3）。

后者的实现是 `PermissionEngine.set_mode()` 原地切换、`AgentSession.prompt_plan()` 在 `finally` 里恢复。恢复这一步很关键：确认计划后用户要能照常执行，不能永久停在只读状态。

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

## 6 plan 权限模式：先看后改的边界

`--permission-mode plan`（S36 实现，S39 验证接缝）：

| 工具 | plan 模式下 |
|---|---|
| `read` `grep` `find` `ls` | 放行 |
| `update_plan` `question` | 放行（`PLAN_TOOLS`） |
| `write` `edit`（目标是 plan.md/PLAN.md） | 放行 |
| `write` `edit`（其他路径）、`bash` | 拒绝，理由写进工具结果 |

拒绝是一条数据（`is_error` 结果 + 中文理由），不是异常：模型看到"plan 模式拒绝调用 write"后可以继续探索，用户在界面上看到拒绝原因（验收 2）。

这张表对两种进入方式同样成立。`--permission-mode plan` 让整段会话都按它判定；`/plan <目标>` 让它只在这一次规划请求里生效。临时切换靠 `PermissionEngine.set_mode()` 原地替换设置——工具钩子持有的是引擎对象引用，判定每次都读引擎上的当前模式，所以切换对下一次工具调用立即生效，不必重建会话或重装钩子。请求结束后 `prompt_plan()` 在 `finally` 里恢复原模式。

> 边界：没有装配权限引擎时，`/plan <目标>` 直接报错退出，不会退化成"只靠提示词劝模型别改文件"。规划模式的只读保证落在工具层，提示词只是引导；少了权限引擎这层硬约束，宁可失败关闭。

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

### 7.3 `/plan`：查看计划，或按目标做一次规划

`/plan` 有两种用法，按有没有参数区分。

**不带参数**：展示当前计划的完整视图。

```
braid> /plan
计划
· 第 3 版 · 2/3 完成 · 更新于 2025-11-15T01:23:45.000Z
  [x] 1. 读认证模块
  [x] 2. 补单元测试
  [ ] 3. 运行 pytest
```

**带目标**：进入一次只读规划请求，模型只读探索、用 `update_plan` 出计划、停下来等确认，不改源码。

```
braid> /plan 根据 notes.txt 给出一个贪吃蛇项目规划
· 计划（第 1 版 · 0/3 完成 · 正在做：设计数据结构）：
  [>] 1. 设计数据结构：定义棋盘尺寸、蛇身坐标队列、食物位置
  [ ] 2. 实现移动与吃食物：推进蛇头、判碰撞、生成食物并计分
  [ ] 3. 运行验证：跑通移动、吃食物、碰撞结束流程
（模型给出一段方案说明后停下，等待你确认）
```

带目标时具体发生这些事：

1. 命令解析接受参数（保留内部空格），`Repl` 分流到 `_turn_planned()`；
2. `AgentSession.prompt_plan()` 把权限引擎临时切到 plan 模式，并在系统提示词末尾追加一段规划指引；
3. 模型按指引只读探索、产出计划；写源码与 `bash` 被 plan 模式在工具层拒绝；
4. 请求结束，`finally` 恢复原权限模式与原提示词，确认后可以照常执行。

目标措辞会明显影响结果。让模型**先调用 update_plan、再只读补充细节**，比笼统的"给出规划"更稳——真实端点实测里，笼统的目标把预算花在反复探索上，没来得及出计划（见 `docs/learning/050` §4.3）。

两种用法共同的边界：

- 没装工具时明说"本次运行没有装配 update_plan 工具"；
- 不带参数且还没有计划时提示"多步骤任务直接交给模型；只读审阅用 `--permission-mode plan` 启动"，也可用 `/plan <目标>` 开一次规划；
- **恢复会话后立刻可用**——计划在树上，不在被压缩的上下文里。

### 7.4 提问的交互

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

### 7.5 RPC / JSON 客户端

- `get_state.data.plan`：当前计划（没装配或没提交过步骤时无此键）；
- `plan_update` 事件：与 `--mode json` 完全同形；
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

装配清单（`cli.py` 的 `build_session`）：

- 默认工具白名单：`BUILTIN_TOOL_NAMES = (*ENCODING_TOOL_NAMES, "update_plan", "question")`（内建九件套）；
- `PlanStore(session=target)` 造一次，**同一个实例**交给工具与 `AgentSession(plan=...)`；
- `--tools read,bash` 可以把两个计划工具排除（排除后脚本硬点 `update_plan` 会得到"未知工具"的 `is_error` 结果）。

---

## 9 三家产品的做法

| 维度 | Claude Code | Codex CLI | OpenCode | Braid |
|---|---|---|---|---|
| 计划工具 | Task/TodoWrite | 内置 `update_plan` | `todowrite` | `update_plan` |
| 计划存储 | 会话内任务列表 | 会话内 | 会话内 + todo API | **会话树 custom 条目**（跨压缩/恢复） |
| 计划模式 | Plan 权限模式（`/plan <目标>` 进入） | 沙箱+审批（`/plan` 命令） | Build/Plan 双主代理（Tab 切换） | `--permission-mode plan` 或 `/plan <目标>` 单次临时进入 |
| 澄清 | SDK 批准回调 | 运行中引导消息 | `question` 工具 | `question` 工具 |
| 提问协议 | 进程内回调 | 流内引导 | 工具权限 | `question_request`/`question_response` 配对 |

三家的 `/plan` 都是进入 Plan 模式的入口，可带任务种子；Braid 的 `/plan <目标>` 是单次请求级的临时切换，请求结束即恢复，常驻模式仍用 `--permission-mode plan`。

Braid 的差异点集中在**持久层**：多数工具把计划放在会话内存里，压缩后靠摘要续命；Braid 把它放树上的 `custom` 条目，投影返回零条消息，恢复即得。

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

---

## 11 边界与失败模式

| 场景 | 行为 |
|---|---|
| `update_plan` 带空 `step` 文本 / 未知状态 | `ValueError` → `is_error` 结果，模型可改参重试 |
| 重复提交同一份表 | 不写条目、不发事件、结果照常返回完整摘要 |
| 清空计划（`steps: []`） | 写一条空计划条目（区分"清空过"与"从来没有"），界面显示"计划已清空" |
| 会话文件里的 plan 条目损坏 | 跳过并留 warning，退回更早的合法条目 |
| 压缩 / `/resume` / 进程重启 | `/plan` 与状态行立即恢复同一份表 |
| RPC 客户端不回答就断开 | 挂起提问按取消收尾，工具得 `is_error`，run 正常落盘 |
| `abort` / `new_session` | 同上 |
| `--tools` 排除两个计划工具 | 模型调用得到"未知工具"错误；`/plan` 显示"没有装配" |
| plan 模式下 `write` 非计划文件 | 权限拒绝，理由进工具结果，磁盘无副作用 |
| `/plan` 不带参数 | 展示已有计划，不发模型请求 |
| `/plan <目标>` 无权限引擎 | 直接报"规划模式需要权限引擎"，不退化成只靠提示词约束 |
| `/plan <目标>` 请求结束 | 自动恢复原权限模式与原提示词，确认后可照常执行 |
| 模型不守规则（不更新计划、多个 in_progress） | 提示词只是引导，不做强制；护栏（回合上限、重复调用拦截）兜底 |
| `--cwd` 不存在的目录 + 检查点开启 | git 子进程起不来，报"找不到 git"（errno 混淆，S38 已知边界，见 learning/046 §3.7） |

---

## 12 快速上手

```bash
# 交互：直接交给模型，它会先给计划
uv run braid
> 为认证模块补测试并运行

# 只读审阅：整段会话的计划模式
uv run braid --permission-mode plan

# 交互中按目标做一次规划（只读出计划，结束自动恢复）
braid> /plan 为认证模块补测试列一个分步计划

# 排除计划工具
uv run braid --tools read,bash,edit

# RPC：订阅 plan_update、回答 question
# （见 README「RPC」一节与 tests/cli/test_plan_mode.py 的进程级用例）
```

相关文档：`docs/learning/046-plan-tasks-and-questions.md`（S39 设计与验证记录）、`docs/learning/050-plan-command-with-goal.md`（`/plan <目标>` 的改动与实测记录）、`docs/user_docs/braid-agent-loop.md`（Agent 循环全景）、`docs/user_docs/checkpoints-and-undo.md`（撤销与检查点）、`docs/learning/043-permission-engine-and-run-modes.md`（plan 模式的判定规则）。
