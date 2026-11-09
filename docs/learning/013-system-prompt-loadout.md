# 系统提示词与工具装载：让"模型能调用什么"成为可重放的数据

> 切片：S11（PLAN §5「S11 — 系统提示词与工具装载」）
> 上游基线：Pi 1.4.0，`packages/coding-agent/src/core/system-prompt.ts` 等（见 `source-baseline.md`）
> 代码：`packages/braid-ai/src/braid_ai/transcript.py`、`packages/braid-agent/src/braid_agent/loop.py`、
> `packages/braid-coding-agent/src/braid_coding_agent/prompt/`

## 0. 这一片要回答的问题

模型每次请求都带着两份能力描述：一段系统提示词，一份工具清单。真实会话里这两样都会变。
工作目录会换，项目里可能多出一份 `AGENTS.md`，某个工具也可能被权限挡住。

换成别的实现方式，变化往往意味着重新拼一遍提示词，再改一下请求参数。Pi 走的是另一条
路：**两者都是转录里的系统消息**。于是"此刻模型知道什么"这件事，可以由"把系统消息按
顺序重放"算出来。S11 要建的就是这条路的三端。

```text
拼装端：工具 + 规则 + 项目说明  ──► 分节（有序、有名字的文本）
                                      │
                                      ▼
装载端：可执行工具集  ──► 与"已声明集合"求差  ──► 一条带 toolsAdded/toolsRemoved 的系统消息
                                      │
                                      ▼
重放端：系统消息序列  ──► 当前提示词全文 + 当前工具集
```

三端必须一致。只做拼装，模型看不到工具变化；只做装载，提示词无从分节更新；只做重放，
前两端写进去的东西没人验证。

## 1. 上游怎么做的

### 1.1 提示词是一份有序的字典

`core/system-prompt.ts` 全文 229 行，核心是一个函数 `buildSystemPromptSections`，返回
`Record<string, string>`。键的顺序就是渲染顺序。

```mermaid
flowchart TD
  A[BuildSystemPromptOptions] --> B[normalizeBuildSystemPromptOptions<br/>补齐默认值、复制数组]
  B --> C{有 customPrompt?}
  C -->|有| D[preamble = customPrompt]
  C -->|没有| E[preamble = 默认开场白<br/>tools = 工具清单<br/>rules = buildRules]
  D --> F
  E --> F{appendSystemPrompt?}
  F -->|有| G[addendum]
  F -->|没有| H
  G --> H{有 contextFiles?}
  H -->|有| I[project_context]
  H -->|没有| J
  I --> J{有 skills 且有 read/bash?}
  J -->|有| K[skills]
  J -->|没有| L
  K --> L[cwd<br/>反斜杠换成 /]
  L --> M{有自定义 sections?}
  M -->|有| N[逐个追加，名字要合法]
  M -->|没有| O
  N --> O[除 preamble 外，每节包成 &lt;name&gt;...&lt;/name&gt;]
```

设计上有两条值得记住的取舍。

- **只有 `preamble` 不带标签**。它是开场白，没有"被替换的旧版本"需要指认；其余每节都
  自带标签，模型才能把后来的一条补丁与它要改的那一节对上。
- **空节直接跳过**。`appendSystemPrompt` 是空串就不产生 `addendum`，没有上下文文件就不
  产生 `project_context`。空节会让提示词里出现 `<addendum>\n\n</addendum>` 这种空壳。

`buildSystemPrompt` 只是把这份字典塞进一条 `SystemMessage` 再调 `getSystemMessageText`
重放出来。渲染路径只有一条，示例、测试与真实请求看到的是同一份字符串。

### 1.2 三种消费方式

```mermaid
sequenceDiagram
  participant Root as 组装点（AgentSession）
  participant T as 转录
  participant Loop as Agent Loop
  participant P as Provider

  Root->>T: 首条系统消息：content + sections（preamble/tools/rules/cwd…）
  Root->>T: 首条系统消息同时带 toolsAdded（完整声明）
  Note over Root,T: 一份消息承担两件事：提示词 + 工具装载点

  Root->>Loop: 用户改了 cwd
  Root->>Root: diffSystemPromptSections(重放得到的分节, 新分节)
  Root->>T: 一条只含 {cwd: 新文本} 的系统消息

  Loop->>Loop: declareToolChanges(转录, 可执行工具集)
  Loop->>T: 一条 content 为空、只含 toolsAdded/toolsRemoved 的系统消息

  Loop->>P: convertToLlm(转录) → 请求体
  Note over P: tools 数组取自 getCurrentTools(转录)，<br/>提示词取自重放后的系统消息
```

`diffSystemPromptSections` 的输入是**重放转录**得到的分节，不是上一轮算出来的那份。
中间可能有压缩、分支、另一条写入路径，只有转录是事实。差值里 `null` 表示删除该节，
这与"没提到这一节"是两件事。

### 1.3 工具装载：`declareToolChanges`

`agent-loop.ts:342` 的实现有个容易被忽略的细节。待发消息里的系统消息，其工具字段被
当作"意图"，不算"事实"。

```mermaid
flowchart TD
  A[declareToolChanges context, pendingMessages] --> B{pending 里有系统消息?}
  B -->|没有| C[baseline = pendingMessages]
  B -->|有| D[baseline = pending 的副本<br/>把那条系统消息的工具字段清空]
  C --> E[changes = 比较 getCurrentTools context + baseline<br/>与 context.tools 的声明]
  D --> E
  E --> F{pending 里有系统消息?}
  F -->|有| G{差异为空 且 它自己也没工具字段?}
  G -->|是| H[原样返回，保留调用方对象]
  G -->|否| I[把差异写回那条消息]
  F -->|没有| J{差异为空?}
  J -->|是| K[原样返回]
  J -->|否| L[新建一条空内容系统消息<br/>插在第一条非系统消息之前]
```

清空再算的理由：调用方每回合都可能重新塞一份 `toolsAdded`。如果拿它当基线，差异永远
算成"没变"，而转录里其实一条声明都没有。

### 1.4 上下文文件：顺序即优先级

`resource-loader.ts:211` 的 `loadContextFileFromDir` 在一个目录里只取一份文件，候选名
按优先级排：`AGENTS.override.md`、`AGENTS.md`、`AGENTS.MD`、`CLAUDE.md`、`CLAUDE.MD`。
`loadProjectContextFiles` 先放全局配置目录，再沿父目录链从根往下取，由内向外找到的
文件被 `unshift` 到前面，于是最终顺序是"最外层在前、`cwd` 自己最后"。

```text
~/.braid/agent/AGENTS.md        最先渲染（用户级偏好）
/repo/AGENTS.md              仓库级
/repo/packages/app/AGENTS.md 最后渲染（最具体）
```

模型按顺序读提示词，靠后的内容更容易压过前面的判断，所以最具体的规则放最后。

### 1.5 工具自带的提示词素材

七个工具各自导出一个 `*ToolSystemPromptContribution`：一行 `snippet` 加若干条
`guidelines`（例如 `read` 的 "Use read to examine files instead of cat or sed."）。
`agent-session.ts` 的 `_rebuildSystemPrompt` 收集这些素材，交给
`buildSystemPromptSections` 拼成 `tools` 与 `rules` 两节。提示词模块只负责排序与去重，
措辞归工具作者。

## 2. 本次做了什么

### 2.1 文件映射

| 上游 | ppi | 内容 |
|---|---|---|
| `ai/src/utils/transcript.ts` 的 `toToolDeclaration` / `declarationsEqual` / `getToolStateChanges` / `getDeclaredTools` | `braid_ai/transcript.py` | 声明归一化、比较、差异计算、历史声明 |
| `agent/src/types.ts` 的 `AgentTool extends Tool` | `braid_agent/tools.py` 的 `tool_declaration` / `tool_declarations` | Python 侧两者是不同类型，需要一个折叠函数 |
| `agent/src/agent-loop.ts` 的 `declareToolChanges` / `withToolChanges` | `braid_agent/loop.py` 的 `declare_tool_changes` / `_with_tool_changes` | 三档行为 + 插入位置 |
| `core/system-prompt.ts` | `braid_coding_agent/prompt/system_prompt.py` | 分节构建、差分、技能渲染、名字校验 |
| `core/resource-loader.ts` 的上下文文件部分 | `braid_coding_agent/prompt/context_files.py` | 候选名、向上查找、预算裁剪 |
| `core/tools/*.ts` 的 `promptSnippet` / `promptGuidelines` | 七个工具模块的 `PROMPT_SNIPPET` / `PROMPT_GUIDELINES` + `tools/__init__.py` 的汇总表 | 素材来源 |

`tool_declaration` 从 `braid_coding_agent.tools` 移到了 `braid_agent.tools`。循环自己要用它把
可执行集合折成声明做差异计算，留在产品层会让循环反向依赖。原路径保留导入，示例与测试
不受影响。

### 2.2 关键决策

1. **分节顺序写死为契约**：`preamble`、`tools`、`rules`、`docs`、`addendum`、
   `project_context`、`skills`、`cwd`，调用方自带的额外分节排在最后。顺序变化会让
   模型看到的上下文顺序变化，属于公共行为。
2. **`custom_prompt` 只替换 `preamble`**。上游会连 `tools` / `rules` 一并跳过，那样用户
   换一段开场白就顺手让模型失去了工具清单。PLAN 的契约也要求保留（PARITY P-43）。
3. **声明比较走规范 JSON 文本**，键排序、`ensure_ascii=False`。上游比 `JSON.stringify`
   的字符串，参数键顺序一变就判成"定义变了"，白发一遍移除加添加（PARITY P-44）。
   比较用 JSON 文本，Python 的 `==` 在这里不适用：`True == 1` 与 `1.0 == 1` 都成立，
   而 JSON 里这是三种不同写法。
4. **上下文文件有总长度上限**（默认 32000 字符），预算按"离 `cwd` 最近优先"分配，
   截断处留 `[... truncated N characters ...]`（PARITY P-45）。上游无上限。
5. **`docs` 节要显式给路径**（`PromptDocs`），不给就不渲染（PARITY P-46）。ppi 不是
   随包分发的产品，指一堆不存在的路径只会让模型去读、然后失败。
6. **技能节只是渲染占位**。`Skill` 是纯数据，`format_skills_for_prompt` 负责
   `<available_skills>` 那块 XML 与转义。没有 `read` 也没有 `bash` 时整节不渲染；
   列一堆打不开的路径会诱使模型调用不存在的工具。
7. **空差异不产生消息**。`{}` 与 `None` 在差分函数里分开处理：返回 `{}` 会让下游以为
   "有一条补丁但没内容"，每回合都多发一条空系统消息。

### 2.3 与上游的差异

见 `PARITY.md` 的 P-43 至 P-46。四条差异各有具体场景：上游那样的做法在 ppi 里没有对应
条件，或者 PLAN 明确要求另一种做法。每条都有测试固定。

## 3. 提炼出的 Agent 知识

### 3.1 工具的"声明"与"能执行"必须分开建模

`AgentContext.tools` 决定我们真的能跑什么，转录里的系统消息决定模型以为能跑什么。
这两份状态分开存，才有三件好处。

- 权限、沙箱、灰度都能只改"能执行"的一侧，模型下一回合立刻看到差异；
- 恢复会话时不需要重新构造工具对象，转录里已经有完整定义；
- 压缩、分支之后，工具集跟着消息走，不会出现"对象上是新的、历史里是旧的"。

代价是每次请求前都要算一次差量。这个代价很小（声明数量在个位到十位），换来的是
"模型看到的世界"和"运行时的世界"永远可以说清。

### 3.2 提示词补丁是状态机的增量

分节之后，一次变化只发它改到的那一节。这条约束的深层理由是**重放**：转录只能追加，
不能修改历史。如果提示词靠"每次重算再整体替换第一条消息"维护，压缩、分支、恢复之后
就分不清"这条消息是原始的还是后来改的"。

### 3.3 差异计算有三个坑

| 坑 | 表现 | 处置 |
|---|---|---|
| 同名工具改了定义 | 只发 `toolsAdded`，模型手里有两份同名定义，参数按哪份校验成了运气 | 同时进 `toolsRemoved` 与 `toolsAdded` |
| 参数键顺序不同 | 判成"定义变了"，每回合都发一遍补丁 | 键排序后的规范 JSON 比较 |
| `True` 与 `1` | Python 里相等，JSON 里不等 | 比 JSON 文本，不比 Python 对象 |

### 3.4 上下文文件是优先级链

同一目录只取一份（`AGENTS.override.md` 盖 `AGENTS.md`），越靠近 `cwd` 越靠后。加上总
长度上限之后，超限时牺牲的是最外层那份。这条策略来自"最具体的规则最不可替代"，也
解释了为什么截断要从优先级最低的一端开始。

### 3.5 常见陷阱

- 系统消息的 `content` 可以是空串。它的作用是携带补丁，不要因为"没内容"就整条省略。
- `timestamp` 是毫秒整数，不是 ISO 字符串。会话 entry 的时间戳才用 ISO。
- 差异计算要拿"转录 + 待发消息（工具字段已清空）"当基线，不能拿待发消息原样当基线。
- 分节名要能当标签用：`^[a-z][a-z0-9_-]*$`，且 `preamble` 是保留名。
- 技能节的提示语要指名具体工具（`read` 或 `bash`）；没有工具可指时整节不渲染。

### 3.6 一个面试问题

**问**：模型能调用哪些工具，应该放在请求参数里，还是放在对话历史里？

**答**：放在历史里。请求参数只描述"这一次"，而会话要能恢复、分支、压缩。放进历史之后，
"此刻的工具集"变成重放函数的结果，与提示词、压缩摘要走同一条路径；代价是每次请求前
要算一次差量，并且必须把"能执行的集合"与"已声明的集合"的差异显式写成消息，否则模型
会拿着过期声明去调用。

## 4. 如何验证

### 4.1 全量检查

```bash
make verify
```

```text
uv run ruff check .          → All checks passed!
uv run ruff format --check . → 102 files already formatted
uv run pyright               → 0 errors, 0 warnings, 0 informations
uv run pytest -q             → 591 passed, 10 deselected in 15.45s
```

`10 deselected` 是 `-m "not network"` 排除掉的真实端点测试（本切片新增 1 个）。

### 4.2 本切片新增的测试（70 项）

```bash
uv run pytest \
  packages/braid-ai/tests/test_transcript_tools.py \
  packages/braid-agent/tests/test_tool_loadout.py \
  packages/braid-coding-agent/tests/prompt/test_system_prompt.py \
  packages/braid-coding-agent/tests/prompt/test_context_files.py -q
```

```text
70 passed in 1.31s
```

| 文件 | 项数 | 覆盖 |
|---|---:|---|
| `test_transcript_tools.py` | 13 | 深拷贝、键顺序无关、`True` vs `1`、增删改三类差异、历史声明顺序 |
| `test_tool_loadout.py` | 10 | 三档行为、插入位置、合并进待发系统消息、重放不变式、经循环只声明一次 |
| `test_system_prompt.py` | 31 | golden、分节顺序、标签、custom/append、规则去重、名字校验、技能渲染与转义、差分与重放 |
| `test_context_files.py` | 16 | 候选名优先级、向上顺序、全局目录、空文件、预算裁剪、BOM |

golden 在 `fixtures/prompts/default_prompt.txt`：固定 `cwd` 与七个工具，比对渲染出的
整段提示词。

### 4.3 golden 变更

`s06_tool_loop` 的 trace 因为"首条系统消息现在声明工具"而变化：`usage.input` 从 16 涨到
63、从 39 涨到 86（工具声明本身占 token）。重录用 `PPI_UPDATE_TRACE=1`，逐行看过 diff。

```bash
PPI_UPDATE_TRACE=1 uv run pytest packages/braid-agent/tests/test_agent_loop_trace.py -q
```

`s05_text` 的 `final.json` 被重录器重排了缩进，内容没有变化，已手工还原，避免无意义的
diff 噪声。

### 4.4 反向实验

把 `declare_tool_changes` 里"差异为空就原样返回"那一支临时改成永不命中，两个测试立刻
变红。

```text
FAILED test_no_change_returns_the_pending_messages_untouched
FAILED test_loop_declares_tools_once_and_reuses_the_transcript_afterwards
```

确认断言确实能失败，然后恢复代码。

### 4.5 真实端点实测（DeepSeek，3 次请求）

```bash
uv run --env-file .env pytest \
    packages/braid-coding-agent/tests/prompt/test_prompt_live.py -m network -q -s
```

```text
[live] requests=3 declared=['read', 'bash'] patch_tools=['bash'] used=['bash']
       prompt_tokens=[634, 822, 880] output_tokens=[29, 41, 18] tool_output='LOADOUT-OK\n'
1 passed in 2.67s
```

这一次 run 验证了三件离线证明不了的事。

1. **`project_context` 真的到了请求里**。临时目录里写一份 `AGENTS.md`，要求"每次回答的
   第一行必须单独写 `PROJECT-CONTEXT-OK`"。两轮回答都以这句话开头，说明分节拼装、
   `<project_instructions>` 包裹、折叠成首条 system 这条链路是通的。
2. **`toolsAdded` 让模型多了一个可调用工具**。第一轮只有 `read`，模型只回了文本、
   没有发起任何工具调用；第二轮把可执行集合换成 `read + bash`，循环插入一条只含
   `toolsAdded=[bash]` 的系统消息，模型随即调用 `bash`，工具结果里是 `LOADOUT-OK\n`。
3. **一条系统消息可以同时是提示词与工具装载点**。首条消息既有 `sections` 又有
   `tools_added`，重放后 `get_current_tools` 得到 `['read', 'bash']`，与可执行集合一致。

`prompt_tokens` 从 634 涨到 822，第二轮的增量来自新增的工具声明与工具结果；第三轮 880
是工具结果进上下文之后的读数。

请求预算硬编码为 5：第 6 次请求会让 `stream_fn` 直接抛错。本次实际用 3 次。

### 4.6 尚未覆盖

- **技能的真实加载**：`Skill` 只是数据类，没有目录扫描、frontmatter 解析、`SKILL.md`
  读取。S18 才做。
- **`hidden_tools`**（只能经由别的工具到达的工具）与任意 `sections` 注入的完整形态：
  前者服务 `prepareLoadout`，后者服务扩展，当前没有调用方。
- **git worktree 的上下文文件遮蔽**：见 `PARITY.md` 第 3 节。
- **`prepare_request` / `prepare_next_turn` 两个钩子**：把分节写进转录的时机目前由
  调用方掌握，S12 的 `PromptBuilder` 才会把它接进循环。
