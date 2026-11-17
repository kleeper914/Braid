# Braid 的 Skills：从一份 Markdown 到模型按需读取的指令

本文回答一个在 Agent 面试里反复被问到的问题：**Agent Harness 怎样让「重复的工作流程」变成可复用、可发现、按需加载的能力？** 全文结论都来自本仓库的 Python 源码（`packages/` 下的五个包），给出具体文件、类名与函数名，方便对照阅读。

读本文不需要 TypeScript 基础。遇到代码片段时看注释即可。要先把 Agent 循环的整体流程补齐，可以先读同目录的 [braid-agent-loop.md](./braid-agent-loop.md)。

---

## 1. 为什么需要 Skills：三类知识的取舍

一个 Agent 每次请求都会带上系统提示词。团队里反复出现的流程（怎么写发布说明、怎么审查代码、怎么填 PDF 表单）如果全部写进系统提示词，会带来三个问题：

1. **占用上下文**：每回合都带着所有流程的全文，模型的注意力被稀释，token 费用上升；
2. **难以复用与评审**：流程散落在提示词字符串里，无法随仓库分发，也无法单独评审；
3. **无法按需**：大多数任务只用得上其中一种流程，其余全是噪音。

Skills 给出的结构把所有流程拆成一份份独立的 `SKILL.md`，并做一次关键切分：

- **元数据常驻**：名字与说明（"这个技能做什么、什么时候用"）一直放在系统提示词的 `skills` 分节；
- **正文按需**：完整指令只在模型判断任务匹配时才加载进上下文。

这个切分是 Skills 机制的核心。模型先看到一份稀疏的目录，再按需要取其中一页。它对应人类专家的工作方式：先知道"有这份手册"，遇到问题时再去翻，而不是每次开会都把整个书架搬进来。

在成熟 Harness 里的对应物：Claude Code 的 Skills 按需加载、Codex CLI 把技能元数据注入提示词、OpenCode 兼容 `.claude/skills`。本仓库的实现遵循 Agent Skills 规范的 `<available_skills>` XML 形状，因此 `.claude/skills` 目录里的标准技能可以直接被发现。

---

## 2. 一份 SKILL.md 长什么样

`SKILL.md` 是带 frontmatter 的 Markdown。frontmatter 同时接受两种写法：Agent Skills 标准的 YAML（`---`）与项目子代理定义沿用的 TOML（`+++`）。

```markdown
---
name: release-note-writer
description: 撰写发布说明。当用户要求写 release note 或发布说明时使用本技能。
disable-model-invocation: false
allowed-tools: [read, bash]
permission: accept-edits
---

# 发布说明技能

写发布说明时，先读 CHANGELOG，再按"新增 / 修复 / 变更"分节。
```

字段含义：

| 字段 | 类型 | 作用 |
|---|---|---|
| `name` | 字符串 | 技能名，模型用它调用 `skill` 工具。缺省时取父目录名 |
| `description` | 字符串 | 说明"做什么、什么时候用"，是模型判断要不要加载的唯一依据。必需且非空 |
| `disable-model-invocation` | 布尔 | 为 `true` 时不进模型清单，只能由用户用 `/skill <name>` 显式加载 |
| `allowed-tools` | 字符串数组 | 技能正文要用到的工具，加载前交给权限引擎预检 |
| `permission` | 模式字符串 | 技能要求的最低权限模式：`read-only` / `plan` / `accept-edits` / `full` |

解析由 `braid_coding_agent/skills/loader.py` 的 `parse_skill_document()` 完成。它用 `yaml.safe_load()` 与标准库 `tomllib` 解析 frontmatter，不自己写 YAML 解析器，因为 YAML 是成熟格式，手写子集会在引号、换行、注释上不断出错。

解析失败的技能不会让整个进程崩掉，也不会静默消失：`parse_skill_document()` 返回 `(None, 诊断)`，装配期由 CLI 把诊断打到 stderr。用户能直接看到"某个技能因为缺 description 没生效"，而不是对着一个永远不出现的技能名猜原因。

---

## 3. 全景：一次加载经过哪些层

```mermaid
flowchart TB
    subgraph Disk["磁盘：用户级两处 + 项目级两处"]
        A1["项目 .braid/skills/*/SKILL.md"]
        A2["全局 ~/.braid/skills/*/SKILL.md<br/>全局 ~/.braid/agent/skills/*/SKILL.md"]
        A3["兼容 .claude/skills/*/SKILL.md"]
    end
    subgraph Load["装载层（skills/loader.py）"]
        B["SkillsLoader<br/>发现 → 解析 → 冲突裁决 → 哈希快照"]
    end
    subgraph Prompt["提示词（prompt/system_prompt.py）"]
        C["skills 分节<br/>&lt;available_skills&gt; 名字 + 说明 + 路径"]
    end
    subgraph Session["会话层（session/agent_session.py）"]
        D["PromptBuilder.skills<br/>AgentSession._refresh_skills"]
        E["AgentSession.load_skill<br/>用户显式加载"]
    end
    subgraph Tools["工具层"]
        F["skill 工具<br/>按名字加载 + 权限预检"]
        G["read 工具<br/>按路径读 SKILL.md"]
    end
    subgraph Perm["权限（permissions/engine.py）"]
        H["check_skill_access<br/>evaluate_rules（纯判定）"]
    end

    A1 --> B
    A2 --> B
    A3 --> B
    B -->|prompt_skills| C
    C --> D
    D -->|每回合按哈希刷新| B
    F --> H
    E --> H
    B -->|find name / body| F
    B -->|find name / body| E
    G -->|读正文| A1
```

分层职责一句话说清：

- **装载层**知道去哪找、怎么解析、同名谁赢；它不碰提示词渲染，也不碰会话；
- **提示词层**只把已经解析好的清单渲染成 XML，正文永远不进这里；
- **会话层**负责刷新（把磁盘变化变成提示词补丁）与用户显式加载（把正文注入转录）；
- **工具层**负责模型主动加载，加载前过权限判定；
- **权限层**提供纯规则判定，不弹批准框。

---

## 4. 发现：从哪几个目录找，同名谁赢

`SkillsLoader.__init__()` 扫描四处目录，顺序从低到高：

```text
1. 全局   <agent_dir>/../skills/<name>/SKILL.md       默认 ~/.braid/skills
2. 全局   <agent_dir>/skills/<name>/SKILL.md          默认 ~/.braid/agent/skills
3. 兼容   <cwd>/.claude/skills/<name>/SKILL.md
4. 项目   <cwd>/.braid/skills/<name>/SKILL.md
```

用户级有两处全局目录。路线图写的是 `~/.braid/agent/skills`，项目的配置约定又把用户配置根放在 `~/.braid`，于是用户会照着项目的 `.braid/skills` 在 `~/.braid/skills` 放技能。两处都扫，技能才不会因为放错一层而悄悄消失。两者同属 `user` 来源，扫描顺序让路线图指定的 `<agent_dir>/skills` 在同名冲突时胜出。

后加载的同名技能整体覆盖先加载的，并写一条 `collision` 诊断（含赢家路径）。**项目技能优先**是路线图明确的验收要求：项目技能随仓库分发、可评审，全局技能只影响个人；让个人配置盖掉团队约定，会让同一个仓库在不同机器上行为不同。

这里有一处值得面试时点出来的对比：上游对照实现让先加载的 user 技能在冲突中胜出，本仓库改成项目胜出。两种顺序都自洽，差别在"更信任随身配置还是团队配置"。Braid 选团队配置。

扫描只覆盖一级子目录（`<root>/<name>/SKILL.md`），跳过不是文件的条目。`SkillsLoader.find(name)` 按名字查当前快照，供工具与 `/skill` 使用。

---

## 5. 清单怎样进入提示词，正文怎样被隔离

`SkillsLoader.prompt_skills()` 把 `disable_model_invocation` 之外的文档转成渲染用的 `Skill` 对象（定义在 `prompt/system_prompt.py`），交给 `PromptBuilder.skills`。`build_system_prompt_sections()` 在固定顺序的 `skills` 分节里调用 `format_skills_for_prompt()`，生成这样的块：

```xml
<skills>
The following skills provide specialized instructions for specific tasks.
Use the skill tool with a skill's name to load its full instructions when the task matches its description.
When a skill file references a relative path, resolve it against the skill directory ...

<available_skills>
  <skill>
    <name>release-note-writer</name>
    <description>撰写发布说明。当用户要求写 release note 或发布说明时使用本技能。</description>
    <location>/abs/path/.braid/skills/release-note-writer/SKILL.md</location>
  </skill>
</available_skills>
</skills>
```

三个细节决定这段文本能否稳定工作：

1. **正文不在里面**：只有名字、说明、路径。模型看到的是一张目录，不是整本书。
2. **有读者工具才渲染**：`_skill_read_tool()` 按 `read` → `skill` → `bash` 的顺序挑一个可用工具；三者都没有时整节不渲染。列出一堆模型打不开的路径，只会让它反复尝试调用不存在的工具。
3. **XML 转义是硬要求**：`_escape_xml()` 转义 `& < > " '`。技能名或说明里出现 `<`，不转义就会把整块 XML 变成另一棵树，模型看到的清单直接错乱。

分节顺序 `preamble → tools → rules → docs → addendum → project_context → skills → cwd` 是契约。改这个顺序会破坏 transcription 重放（见 braid-agent-loop.md 第 6 节），因此新增分节只能插在既有位置之间，不能重排。

---

## 6. 正文加载：两条入口、一道权限门

### 6.1 模型主动加载：`skill` 工具

`create_skill_tool(loader, engine, cwd)` 造出一个名为 `skill` 的工具，参数是 `name`。执行流程：

```mermaid
flowchart TB
    A["模型调用 skill<br/>name=release-note-writer"] --> B["find(name)"]
    B -->|找不到| E1["is_error 结果<br/>附上 /skills 提示"]
    B -->|找到了| C{"disable_model_invocation?"}
    C -->|是| E2["is_error 结果<br/>提示只能用户显式加载"]
    C -->|否| D["check_skill_access<br/>权限预检"]
    D -->|不满足| E3["is_error 结果<br/>列出被拒工具"]
    D -->|满足| F["截断后返回正文<br/>details 带路径与 base_dir"]
```

所有失败出口都是 `is_error=True` 的工具结果，不向循环抛异常。这是整个 Harness 的契约：错误是数据，模型拿到结果后自己决定换名字、改用 `read`、还是告诉用户。第 10 节会解释为什么这条契约让循环能写成直线逻辑。

正文用 `truncate_head()` 截断（默认 2000 行或 50KB），避免一份巨型技能占满上下文；截断时结果里附一句提示去读原始 `SKILL.md`。`details` 带 `base_dir`，让正文里的相对路径能被正确解析。这是 Agent Skills 规范明确要求的：技能文件里的相对路径相对技能目录，不是相对工作目录。

### 6.2 用户显式加载：`/skill <name>`

`disable-model-invocation: true` 的技能不进模型清单，模型无法主动调用它们。用户用 `/skill <name>` 显式加载：`Repl._cmd_skill()` 调 `AgentSession.load_skill(name)`，后者把正文包成 `<skill name="..."> ... </skill>` 的 `CustomMessage`，同时写进转录与会话文件。

这条路径同样过 `check_skill_access()`：用户显式加载也不能越过权限规则。两者的差别只在触发方。工具由模型主动调用，命令由用户发起。

`/skills` 列出所有技能（包括隐藏的），每行显示名字、来源（`project` / `claude` / `user`）、是否"仅显式"、所需工具与模式、说明与文件路径。发现阶段的诊断也在这里显示，冲突用 `err` 角色标出。

### 6.3 第三条可用路径：`read` 工具

因为清单里带 `<location>` 绝对路径，模型也可以直接用 `read` 工具读 `SKILL.md`。这是 Agent Skills 规范里最常见的方式，也是 `format_skills_for_prompt()` 在有 `read` 工具时优先给出的提示。三者的关系：

| 入口 | 触发方 | 权限检查 | 适用 |
|---|---|---|---|
| `skill` 工具 | 模型 | 加载前预检声明的工具与模式 | 需要权限核对的技能 |
| `/skill` 命令 | 用户 | 同样预检 | 显式加载、隐藏技能 |
| `read` 工具 | 模型 | 读文件时按路径规则判定 | 快速查看、无声明需求的技能 |

### 6.4 加载前的权限预检

`check_skill_access(doc, engine, cwd)` 是纯函数，分四种情形：

1. 技能没声明 `allowed-tools` 也没声明 `permission` → 放行；
2. 声明了需求却没有权限引擎 → **拒绝**（失败关闭）。否则"只读模式里加载一个需要写工具的技能"会绕过权限系统；
3. 声明了 `permission` 且当前模式更严 → 拒绝。模式顺序用 `clamp_permission_mode()` 比较，与子代理权限钳制共用一套语义；
4. 任一 `allowed-tools` 被 `evaluate_rules()` 判为 `deny` → 拒绝，并列出被拒工具。

预检刻意不弹批准框：加载一份说明本身不该触发交互，真正的工具调用才走 `PermissionEngine.authorize()`。这样把"能不能看这份流程"与"能不能执行流程里的动作"分开，前者静态判定，后者动态批准。

---

## 7. 文件变化怎样刷新提示词

编辑 `SKILL.md` 后，下一次请求里模型看到的是新清单。这条链路完全复用项目上下文的刷新机制：

```mermaid
sequenceDiagram
    participant U as 用户 / 模型
    participant S as AgentSession.prompt()
    participant L as SkillsLoader
    participant B as PromptBuilder
    participant T as 转录（系统消息）

    U->>S: 发起一次 run
    S->>L: _refresh_skills() → refresh()
    L->>L: 重扫四处目录，算 SHA-256
    alt 哈希变化
        L-->>S: True + 新清单
        S->>B: replace(builder, skills=新清单)
    else 哈希未变
        L-->>S: False
    end
    S->>B: patch_for(转录, 当前分节)
    B->>T: 差异 → 一条按名替换的 skills 补丁
    T-->>U: 下一回合模型看到新清单
```

`SkillsLoader._digest()` 按 `(路径, 正文, 说明, 来源)` 排序后算 SHA-256。新增、删除、改名、改内容都会让哈希变化；只改文件时间戳不会。`AgentSession._refresh_skills()` 用 `replace()` 同时更新 `_base_prompt` 与 `_prompt` 两份 builder。只改一份会在下次工具集变化时覆盖回旧清单。

补丁由既有的 `diff_system_prompt_sections()` 算出：变化的节写新文本，消失的节写 `None`（删除）。这保证删除一个技能后，模型那版旧清单会被显式移除，而不是留在上下文里继续起作用。

---

## 8. 用户如何体验到这部分功能

从用户视角看，Skills 的体验分成"放进目录"和"在会话里用"两段。

### 8.1 放进目录：写一份文件就完成注册

用户不需要改配置、不需要注册命令。在项目里建一个目录、写一份 `SKILL.md`：

```text
my-project/
└── .braid/
    └── skills/
        └── deploy-checklist/
            └── SKILL.md
```

保存之后，下一次启动 `braid`，这个技能就出现在 `/skills` 里，也出现在模型看到的清单里。改说明、改正文、删目录，下一回合自动生效。

### 8.2 在会话里看：`/skills`

用户在 REPL 里输入 `/skills`，看到的是一张带来源与约束的表：

```text
── 技能 ──────────────────────────────────
deploy-checklist [project] 模型可调用 · 需工具 [read, bash] · 需模式 accept-edits
  上线前的检查清单
  /abs/path/.braid/skills/deploy-checklist/SKILL.md
release-note-writer [project] 仅显式
  撰写发布说明
  /abs/path/.braid/skills/release-note-writer/SKILL.md
```

用户从这里能看出：有哪些技能、来自哪一层、哪些只能自己加载、哪些需要额外权限。发现阶段的冲突警告也在这里出现。

### 8.3 在会话里用：三种方式

**方式一，直接提任务。** 用户说"帮我写一份发布说明"，模型在清单里看到 `release-note-writer` 的说明与任务吻合，主动调用 `skill` 工具加载正文，按正文的指令完成。用户看到工具卡片显示"加载技能 release-note-writer"，然后看到按技能格式写出的发布说明。用户不需要知道技能叫什么。

**方式二，点名要技能。** 用户说"用 deploy-checklist 技能检查一遍"，模型按名字加载，走同一条路径。

**方式三，显式加载隐藏技能。** 用户先 `/skill release-note-writer`，看到"已加载技能……下一回合模型可见"，再提任务。这一步对 `disable-model-invocation: true` 的技能是必需的：它们不在模型清单里，模型永远不会主动加载。

### 8.4 在会话里排错

技能没生效时，用户有三处可看：

1. **启动时 stderr**：frontmatter 坏语法、缺 description、名字冲突都在这里报出；
2. **`/skills`**：列出的清单就是模型实际看到的那份，少了哪一个一目了然；
3. **工具结果**：`skill` 工具找不到名字、技能被权限拒绝、技能被标为仅显式，都返回带原因的 `is_error` 结果，界面上显示成错误卡片。

技能放在用户目录却没出现时，按第 4 节的四处路径核对位置：用户级接受 `~/.braid/skills` 与 `~/.braid/agent/skills`，两种都能被发现。目录里要有 `<名字>/SKILL.md` 这一层，直接把 `SKILL.md` 丢在 `skills/` 根下不会被识别。

### 8.5 非交互场景

`skill` 工具是内建工具，出现在默认工具集里，所以 `-p` 单发、`--mode json` 事件流也能用。技能清单照样进系统提示词，模型照样能按名字加载。斜杠命令只在 REPL 里存在；RPC 客户端要读清单，从系统提示词分节里看（`get_state` 返回的状态含提示词信息）。

---

## 9. 真实 API Key 实测：做了什么、怎么跑、结果

用户要求用工作区 `.env` 里的真实 API Key 实测，每次实测不超过 5 次请求。本切片只跑一次实测，命令、过程与结果如下。

### 9.1 实测文件

`packages/braid-coding-agent/tests/skills/test_skills_live.py`，标记为 `pytest.mark.network`，默认被 `-m "not network"` 排除，不会在普通测试里偷偷花钱。

### 9.2 执行的命令

```bash
cd /Users/roy/Workspace/ppi
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s42-live2-XXXXXX)" \
  uv run --env-file .env pytest \
    packages/braid-coding-agent/tests/skills/test_skills_live.py \
    -m network -q -s
```

`--env-file .env` 把 `DEEPSEEK_API_KEY` 注入环境。`TMPDIR` 指向工作区下的临时目录，因为本机沙箱会拦系统临时目录里 `pytest-of-unknown` 的创建。

### 9.3 使用的 provider 与预算

| 项 | 值 |
|---|---|
| provider | DeepSeek（OpenAI 兼容端点 `https://api.deepseek.com/v1`） |
| 模型 | `deepseek-chat` |
| 凭证来源 | `.env` 里的 `DEEPSEEK_API_KEY`（通过 `--env-file` 注入） |
| 单次输出上限 | `max_tokens=320` |
| 请求预算 | 硬上限 3 次，第 4 次直接抛错（严于任务给的 5 次） |
| 实际请求 | **2 次** |

`counting_stream()` 包住 `models.stream`，每次调用计数，超过上限立刻中止。预算写死在测试文件里，测试失控时也只花到上限为止。

### 9.4 实测做了什么

测试在临时目录里写一份 `release-note-writer` 技能，正文里放一个只存在于技能文件中的口令 `SKILL-BODY-LOADED-7F3A`，然后让真实模型"用 release-note-writer 技能写一段发布说明"。三件事按顺序被断言：

1. **前置条件**：`sections["skills"]` 里含技能名与说明。这一步在本地完成，失败则不发任何请求；
2. **工具调用**：转录里出现一次 `skill` 工具调用，参数含 `release-note-writer`；工具结果 `is_error=False`，且正文里含口令；
3. **正文影响输出**：最终 `assistant` 消息 `stop_reason="stop"`，回答里复述了口令。

口令只写在技能正文里，没有出现在系统提示词的清单里，也没有出现在用户提示里。模型能复述它，只能说明模型真的调用了 `skill` 工具、真的拿到了正文、真的把它当指令执行。这是离线测试无法证明的部分。

### 9.5 实际输出

```text
[live-skills] requests=2 tool_calls=['skill'] marker_in_tool_result=True marker_in_answer=True
.
1 passed in 18.46s
```

逐项解释这行输出：

- `requests=2`：一次是模型带 `skill` 工具声明的请求（模型决定调用工具），一次是工具结果回到上下文后的请求（模型给出最终回答）。低于 3 次硬上限，也低于任务给的 5 次上限；
- `tool_calls=['skill']`：模型按说明判断任务匹配，选择了 `skill` 工具，没有用 `read`、没有凭空编答案；
- `marker_in_tool_result=True`：工具返回的正文含口令，正文确实进了转录；
- `marker_in_answer=True`：模型在最终回答里复述口令，正文确实影响了输出。

### 9.6 首次实测的一次修正

第一次运行这份实测时，测试在发请求前就失败了：技能清单没有进 `skills` 分节。原因是 `_skill_read_tool()` 只认 `read` 与 `bash` 两种读者工具，实测场景里只给了 `skill` 工具，于是整节被判为"无读者"而跳过。

修正方式是把 `skill` 纳入读者优先级（`read` → `skill` → `bash`），并给 `format_skills_for_prompt()` 补一条针对 `skill` 工具的提示文案。这反映了一个真实的产品约束：当 `read` 与 `bash` 都被 `--tools` 排除、只留 `skill` 时，清单仍应渲染，否则模型看不到任何技能。修正后重跑，即得到第 9.5 节的结果。

---

## 10. 为什么这样设计：面试高频考点

Skills 是 Agent 面试里高频出现的话题，因为它同时考察上下文管理、工具设计与权限边界。下面把本实现对应的考点逐条拆开。

### 10.1 "元数据常驻、正文按需"解决什么问题

考察点：上下文是稀缺资源，提示词工程的核心是决定"什么常驻、什么按需"。

答法：清单里只有判断"要不要用"所需的最小信息（名字与说明），正文里才是执行的细节。模型每回合都付得起清单的成本，正文只在匹配时加载。这个切分让"技能数量"与"每回合上下文成本"解耦：技能从 10 个涨到 100 个，常驻成本只涨清单那部分。本实现里这个边界落在 `prompt_skills()` 与 `SkillDocument.body` 的分开。

### 10.2 为什么清单用 XML 标签而不是纯文本

考察点：可重放的提示词结构。

答法：XML 标签让清单成为可定位的分节。更新时按名替换整个 `skills` 节，压缩与恢复后靠重放系统消息就能算出"模型此刻看到哪些技能"，不需要外部状态。这与 braid-agent-loop.md 第 2、6 节的"转录自包含"是同一条原则。转义 `& < > " '` 是硬要求，否则技能名里的特殊字符会破坏结构。

### 10.3 为什么冲突要让项目技能优先

考察点：配置分层与可复现性。

答法：全局技能属于个人，项目技能属于团队。同一个仓库在不同机器上应该给出同样的行为，因此更具体、可评审的那一层胜出。冲突时还要产出诊断，让用户知道"有两个同名技能，用了哪一个"。本实现把这条规则写在加载顺序与 `collision` 诊断里。

### 10.4 为什么加载前要做权限预检

考察点：能力发现阶段的安全边界。

答法：技能声明了所需工具与权限，说明它预期在某种能力下运行。若当前模式更严（例如只读模式遇到需要写工具的技能），把正文加载进来只会诱导模型发起必然被拒的调用，浪费一次请求还让用户体验变差。预检用纯规则判定（`evaluate_rules`），不弹批准框，把"能不能看流程"与"能不能执行动作"分开。声明了需求却没有权限引擎时拒绝加载，是失败关闭。

### 10.5 为什么错误都变成 `is_error` 结果

考察点：Agent 循环的健壮性。

答法：工具执行层的任何失败（找不到技能、权限拒绝、被标为仅显式）都返回 `is_error=True` 的结果，不抛异常穿透。循环因此是一条直线逻辑，恢复决策集中在模型一侧：模型看到错误可以选择换名字、改用 `read`、或告诉用户。抛异常会打断事件序列，让 UI 与落盘看到半截流程。braid-agent-loop.md 第 10.1 节对这条契约有完整说明。

### 10.6 为什么刷新用哈希而不是时间戳

考察点：缓存失效的正确判定。

答法：时间戳会被无关操作（touch、重新保存相同内容）改变，导致无谓的提示词补丁；内容哈希只在真正的内容变化时触发。哈希按"路径 + 正文 + 说明 + 来源"计算，因此新增、删除、改名、改内容都能被发现，而只改时间戳不会。这与 `ProjectContext` 的刷新策略一致。

### 10.7 为什么 `disable-model-invocation` 的技能仍能由用户加载

考察点：人与模型的权限边界。

答法：有些流程只应在人明确要求时执行（破坏性操作、合规流程）。把它从模型清单里移除，模型永远不会主动触发；用户用 `/skill <name>` 显式加载则保留人的决定权。`create_skill_tool()` 对这类技能返回 `is_error`，`AgentSession.load_skill()` 允许它，两条路径的差别正好表达"模型不能、人可以"。

### 10.8 与 MCP、子代理的边界

考察点：能力扩展方式的比较。

答法：Skills 是提示词级的知识复用，加载的是文本指令，不改变可执行工具集（声明的工具仍要经权限检查）；MCP 是工具级的外部能力接入，改变的是模型能调用什么；子代理是上下文级的隔离，用独立会话与转录。三者解决不同层次的问题，可以叠加：一个技能可以指导模型去调用某个 MCP 工具，也可以指导主代理派生子代理。本仓库这三块分别在 `skills/`、`mcp/`、`subagents/` 下实现。

---

## 11. 源码阅读路线

按这个顺序读，每一步都有前一步铺垫：

1. `packages/braid-coding-agent/src/braid_coding_agent/skills/loader.py`：先看 `parse_skill_document()` 与 `SkillsLoader`，理解发现与解析；
2. 同文件的 `check_skill_access()` 与 `create_skill_tool()`：理解加载前的权限门与 `is_error` 契约；
3. `prompt/system_prompt.py` 的 `Skill`、`format_skills_for_prompt()`、`_skill_read_tool()`：理解清单渲染与读者门槛；
4. `session/agent_session.py` 的 `PromptBuilder.skills`、`_refresh_skills()`、`load_skill()`：理解刷新与显式注入；
5. `modes/repl_commands.py` 与 `modes/repl.py` 的 `_cmd_skills()` / `_cmd_skill()`：理解用户接口；
6. `cli.py` 里 `SkillsLoader` 的装配段与 `build_session()`：理解进程级与会话级的分工；
7. `docs/learning/052-skills-discovery-and-loading.md`：本次切片的设计取舍、验证命令与真实结果。

相关文档：`braid-agent-loop.md`（Agent 循环全景）、`mcp-and-network-tools.md`（工具级外部能力）、`subagents-and-worktrees.md`（上下文隔离）、`plan-and-questions.md`（计划与澄清工具）。

---

## 12. 已知限制

1. 目录扫描只覆盖一级子目录，嵌套技能不会被发现；
2. frontmatter 只认第 2 节列出的五个字段，其余字段被忽略；
3. `/skill` 把正文注入转录后不触发模型，用户需要接着提问；
4. `skill` 工具默认只装进主会话，子代理要在定义里显式列出；
5. RPC 没有专门的 skills 命令，清单从系统提示词分节里读；
6. 权限预检是静态规则判定，不弹批准；正文里工具的实际调用仍走正常批准流程。
