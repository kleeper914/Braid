# Skills 发现与加载：让重复工作流变成模型按需读取的说明（S42）

本切片对应 `plan/2026-10-30-maturity-roadmap.md` 的 S42。目标是把团队里反复出现的流程写成一份带 frontmatter 的 `SKILL.md`，让清单常驻提示词、正文只在需要时加载，并在加载前用权限引擎核对技能声明的工具与模式。

---

## 1. 改动前的现状与流程

| S42 要求 | 改动前 |
|---|---|
| 三类目录发现 `SKILL.md` | 只有提示词渲染层，没有目录扫描 |
| 解析 `name` / `description` / `disable-model-invocation` | `Skill` 数据类只有这四个渲染字段，`SKILL.md` 从未被读取 |
| 清单进提示词、正文按需加载 | `format_skills_for_prompt()` 已渲染 `<available_skills>`，但没人把清单喂给它；正文加载路径不存在 |
| `/skills` 列出、`/skill <name>` 显式加载 | `/skills` 是 `reserved` 占位，执行时只说「尚未实现（S42）」；`/skill` 不存在 |
| 声明所需工具与权限，加载时检查 | 无 |
| 文件变化重新扫描并更新提示词分节 | 无 |

三处既有实现决定了这次的形状：

1. **渲染层完备**：`prompt/system_prompt.py` 的 `Skill` 与 `format_skills_for_prompt()` 已经按 Agent Skills 规范生成 `<available_skills>` 块，含 XML 转义与「没有读者工具就整节不渲染」的门槛。缺的是装载层，渲染层一行不改即可复用。
2. **分节差分是现成的刷新通道**：`ProjectContext.refresh()` 按原文哈希比对，`AgentSession._refresh_project_context()` 在每次 `prompt()` 前用 `replace(builder, context_files=...)` 更新提示词，剩下的按名打补丁由 `diff_system_prompt_sections()` 负责。技能照这套做，不引入第二条刷新机制。
3. **权限判定有纯函数**：`permissions/engine.py` 的 `evaluate_rules(settings, request)` 只查规则、不弹批准，正好适合「加载时预检」；`subagents/settings.py` 的 `clamp_permission_mode()` 给出模式的宽严顺序，可直接用来比较技能要求的最低模式。

上游 `.scratch/s33/snapshot/.../core/skills.ts`（对照基线）提供了发现与冲突的蓝本：目录含 `SKILL.md` 即为技能根、跳过隐藏项与 `node_modules`、按名字去重并产出 collision 诊断。它在冲突时让先加载的 user 技能胜出；本切片按路线图要求改成项目技能胜出，见第 3 节。

## 2. 对比来源

| 来源 | 用到的结论 |
|---|---|
| [Agent Skills 规范：集成技能](https://agentskills.io/integrate-skills) | `<available_skills>` 的 XML 形状、`name` / `description` / `location` 字段、正文按需加载的约定（渲染层已按此实现） |
| [Claude Code 概览](https://code.claude.com/docs/zh-CN/overview) | 技能按需加载、清单常驻而正文不入提示词 |
| [OpenCode Agents / Rules](https://opencode.ai/docs/agents/) | 项目级与全局级配置分层，同名时更具体的一层生效 |
| 上游 `.scratch/s33/snapshot` 的 `core/skills.ts` 与 `utils/frontmatter.ts` | 目录扫描规则、frontmatter 解析形状、冲突诊断字段 |

三家的共同点是「元数据常驻、正文按需、项目优先」。本切片按这三条实现。

## 3. Python 文件映射

新增：

| 文件 | 职责 |
|---|---|
| `braid_coding_agent/skills/loader.py` | 三类目录发现、YAML/TOML frontmatter 解析、冲突裁决、快照哈希与刷新、权限预检、`skill` 工具工厂 |
| `braid_coding_agent/skills/__init__.py` | 公共 API 导出；导入包本身零 I/O |
| `packages/braid-coding-agent/tests/skills/` | 解析、发现、冲突、刷新、工具、接线与真实端点测试 |

修改：

| 文件 | 改动 |
|---|---|
| `prompt/system_prompt.py` | `format_skills_for_prompt()` 增加 `skill` 读者分支；`_skill_read_tool()` 把 `skill` 纳入读者优先级 |
| `session/agent_session.py` | `PromptBuilder` 加 `skills` 字段并传入分节构造；`AgentSession` 加 `skills_loader`、`_refresh_skills()`、`load_skill()` |
| `modes/repl_commands.py` | `/skills` 从 `reserved` 转 `ready`，新增 `/skill <name>` |
| `modes/repl.py` | `_cmd_skills()` 列清单与诊断，`_cmd_skill()` 显式加载正文 |
| `tools/__init__.py` | `SKILL_TOOL_NAMES`、提示词片段与规则 |
| `cli.py` | 装配 `SkillsLoader`、注入技能工具与提示词清单、把诊断打到 stderr |
| `packages/braid-coding-agent/pyproject.toml` | 新增 `pyyaml>=6.0` |
| `tests/repl/test_commands.py`、`tests/repl/test_extended_commands.py`、`tests/cli/test_subagents.py` | 命令状态与工具数量断言随本切片更新 |

## 4. 设计取舍

### 4.1 三类目录，项目优先

扫描顺序从低到高：全局 `<agent_dir>/skills` → Claude 兼容 `<cwd>/.claude/skills` → 项目 `<cwd>/.braid/skills`。后加载的同名技能整体覆盖先加载的，并记录一条 `collision` 诊断（含赢家路径）。

路线图的验收场景明确要求项目技能优先。项目技能随仓库分发、可评审，全局技能只影响个人；让个人配置盖掉团队约定会让同一仓库在不同机器上行为不同。这与上游先发现者胜的顺序相反，取舍记录在此。

### 4.2 frontmatter 同时接受 YAML 与 TOML

Agent Skills 标准用 `---` 包裹的 YAML，`.claude/skills` 因此必须支持 YAML；项目里的子代理定义用 `+++` 包裹的 TOML，团队已经习惯这套写法。解析用 `yaml.safe_load()` 与标准库 `tomllib`，两者都是成熟库。新增 `pyyaml` 依赖的理由与替代方案：不引入它就得自己写 YAML 子集解析器（被项目规则禁止）；子代理定义的 TOML 方案无法读取 `.claude/skills` 的标准技能。

字段：`name`（缺省用父目录名）、`description`（必需）、`disable-model-invocation`（布尔）、`allowed-tools`（工具名数组）、`permission`（`read-only` / `plan` / `accept-edits` / `full`）。坏文件不被静默丢弃：解析错误或缺 `description` 会产出 `warning` 诊断，装配期打到 stderr，用户能看出某个技能为何没生效。

### 4.3 清单进分节，正文按需加载

`SkillsLoader.prompt_skills()` 把 `disable_model_invocation` 之外的文档转成 `Skill` 渲染对象，交给 `PromptBuilder.skills`。`build_system_prompt_sections()` 把它渲染成 `skills` 分节，正文不进提示词。模型要读正文有两条路：

- 模型主动调 `skill` 工具，按名字查清单取正文，加载前走 `check_skill_access()`；
- 用户用 `/skill <name>` 显式加载，正文作为 `custom` 消息注入转录与会话。`disable-model-invocation` 的技能只能走这条路。

### 4.4 加载前用权限引擎预检

`check_skill_access()` 是纯函数：不声明工具与模式直接放行；声明了却没权限引擎时失败关闭；声明的 `permission` 用 `clamp_permission_mode()` 比较（当前模式比要求更严则拒绝）；每个 `allowed-tools` 用 `evaluate_rules()` 判定，出现 `deny` 则拒绝。工具预检不弹批准框：加载说明本身不该触发交互，真正的工具调用才走 `authorize()`。

### 4.5 刷新沿用哈希快照

`SkillsLoader.refresh()` 重扫三类目录，按 `(路径, 正文, 说明, 来源)` 算 SHA-256，变化才更新快照。`AgentSession._refresh_skills()` 在每次 `prompt()` 前调用它，变化时 `replace()` 两份 `PromptBuilder`，剩下的按名打补丁由既有分节差分完成。新增、删除、改名、改内容都能被发现。

## 5. 如何验证

### 5.1 最小相关测试

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s42-min-XXXXXX)" \
  uv run pytest -q packages/braid-coding-agent/tests/skills/ \
    packages/braid-coding-agent/tests/repl/test_commands.py \
    packages/braid-coding-agent/tests/repl/test_extended_commands.py \
    tests/cli/test_subagents.py
```

结果：`121 passed in 5.46s`。覆盖解析（YAML/TOML/缺字段/坏语法）、三类目录发现、项目优先冲突、隐藏技能、哈希刷新、权限预检、`skill` 工具、`/skills` 与 `/skill` 的 REPL 行为。

### 5.2 全量验证

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s42-verify-XXXXXX)" make verify
```

结果（最终一次，4 分 06 秒；修正 `skill` 读者提示后又跑了一遍，数字以这一遍为准）：

```text
uv run ruff check .         → All checks passed!
uv run ruff format --check . → 已格式化文件全部通过
uv run pyright              → 0 errors, 0 warnings, 0 informations
uv run pytest -q            → 2049 passed, 4 skipped, 58 deselected in 246.40s
```

第一次运行在加入 `skill` 读者提示测试之前得到 `2048 passed, 4 skipped, 57 deselected in 260.61s`。

4 个 skip 来自沙箱后端探测（本机 `sandbox-exec` 不可用），与本切片无关。

### 5.3 真实端点实测

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/s42-live-XXXXXX)" \
  uv run --env-file .env pytest \
    packages/braid-coding-agent/tests/skills/test_skills_live.py -m network -q -s
```

结果（18.46 秒，1 passed）：

```text
[live-skills] requests=2 tool_calls=['skill'] marker_in_tool_result=True marker_in_answer=True
1 passed in 18.46s
```

测试用 `DEEPSEEK_API_KEY`，`deepseek-chat`，`max_tokens=320`，硬上限 3 次请求（第 4 次直接抛错）。实际只花 2 次请求，远低于任务给的 5 次上限。

## 6. 真实端点实测结果

实测在临时项目里写一份 `release-note-writer` 技能，正文含口令 `SKILL-BODY-LOADED-7F3A`，然后让真实模型写发布说明。三条断言都在真实端点上通过：

1. **清单进提示词**：`sections["skills"]` 含技能名与说明（这是前提断言，失败则连请求都不发）；
2. **模型按说明加载**：转录里出现 `skill` 工具调用，参数是 `release-note-writer`，工具结果 `is_error=False` 且含口令；
3. **正文影响回答**：最终 `assistant` 消息 `stop_reason="stop"`，并复述了只存在于技能正文里的口令。

三次结论串起来，证明「元数据常驻 → 模型判断匹配 → 按名字加载正文 → 正文进入下一回合并影响输出」这条链路在真实模型上成立。离线测试只能证明我们拼的字符串正确，证明不了模型的判断与调用。预算与命令细节另见用户文档 `docs/user_docs/braid-skills.md` 第 9 节。

## 7. 尚未覆盖与已知限制

1. **只扫描一级子目录**：`<root>/<name>/SKILL.md`。上游支持递归嵌套技能，本切片按路线图的 `* /SKILL.md` 路径实现；嵌套技能不会被发现。
2. **frontmatter 字段有限**：只认五个字段，其余按「未知字段」忽略（但不会报错）。Claude 技能里的 `argument-hint` 等字段暂不处理。
3. **`/skill` 不触发模型**：显式加载把正文注入转录，等下一回合才被模型读到；用户要接着提问才会触发模型响应。
4. **`skill` 工具默认随主会话装配**：子代理的工具白名单来自代理定义，默认不带 `skill`；要让子代理用技能需在定义里显式列出。
5. **RPC 没有 skills 命令**：本切片的斜杠命令只接进 REPL。RPC 客户端要读技能清单得从 `get_state` 的系统提示词分节里看，没有专门命令。
6. **权限预检是静态的**：`allowed-tools` 用 `evaluate_rules` 查规则，不弹批准；技能正文里若要调用工具，真正的调用仍走正常 `authorize()` 流程。
