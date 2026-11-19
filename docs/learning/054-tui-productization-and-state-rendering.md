# S44 全屏 TUI 产品化与状态呈现

把 `braid_tui` 差分渲染库接进 REPL，形成稳定的全屏终端界面。三条核心呈现要求：
输入框恒定在终端最下侧；执行过程中用小卡片滚动展示思考与工具状态；模型一旦规划，
任务步骤常驻并实时同步完成状态。保留行式 REPL 作为 `--simple` 模式。

## 1. 改动前的现状与流程

`braid_tui` 已有差分渲染器、滚动视口、输入、文本与加载组件，但 CLI 从未使用它。
`braid_tui` 是零第三方依赖、零内部依赖的渲染库（导入边界测试钉住），因此它不能感知
会话事件、计划状态或主题。

交互式入口只有 `modes/repl.py` 一条路：`Repl` 用 `prompt_toolkit` 读行，用
`render/stream.py` 把 `SessionEvent` 写成滚动的终端行。思考只在结束时打印一行
"思考 N 字（已折叠）"，工具只留一行摘要，计划每次变化整表重印。界面缺少固定底栏、
常驻状态栏、常驻计划面板与独立工具卡。

事件侧可直接复用：`AgentSession.subscribe` 广播 `SessionEvent`（含 `MessageUpdateEvent`
里的 `ThinkingDeltaEvent`、`ToolExecutionStartEvent/EndEvent`、`PlanUpdateEvent`、
`ModelChangedEvent` 等），`PlanState` 有 `lines()` / `completed` / `total`，`ContextStatus`
有 `model` / `percent` / `totals` / `tool_names`。这些是 TUI 的现成数据源。

## 2. 对比来源

参考 Claude Code 的"输入框底部固定 + 上方历史滚动"布局，参考 WorkBuddy 的"小卡片滚动
展示思考过程"。两者的共同点是：执行期间的中间状态占少量固定空间，主回答占据主轴。
本切片据此把屏幕划成四层：历史滚动区、常驻计划/思考/工具卡区、状态栏、底部输入框。

## 3. Python 文件映射

渲染库新增四个零依赖组件（`packages/braid-tui/src/braid_tui/`）：

| 文件 | 作用 |
|---|---|
| `components/card.py` | `Card`：带标题的边框小卡，支持折叠/展开、行尾滚动、定宽截断 |
| `components/status_bar.py` | `StatusBar`：压成一行的状态栏，窄终端按可见宽度截断加省略号 |
| `components/fixed_height.py` | `FixedHeight`：把子组件裁成固定行数，帧行数因而稳定 |
| `screen.py` | `Screen`：历史 + 活动区 + 状态栏 + 输入框的固定高度合成，`layout(rows)` 定高 |

产品层新增两个模块（`packages/braid-coding-agent/src/braid_coding_agent/modes/`）：

| 文件 | 作用 |
|---|---|
| `tui_model.py` | `TuiModel`：会话事件归约成只读 `TuiSnapshot`；含思考滚动、工具卡、计划、状态栏与键位表 |
| `tui.py` | `Tui`：输入循环编排，含订阅事件重画、读键提交、命令分发、SIGWINCH 重排、SIGTERM 收尾 |

改动既有文件：

| 文件 | 改动 |
|---|---|
| `braid_tui/__init__.py`、`components/__init__.py` | 导出新组件 |
| `cli.py` | 新增 `--tui` / `--simple`；有真实终端默认进全屏 TUI，管道 stdin 走行式 REPL |

## 4. 设计取舍

**渲染库与产品状态分层。** 渲染库保持零依赖，`Card`/`Screen` 只认字符串与宽度；
计划、费用、权限这些领域状态由 `TuiModel` 归约成纯文本后交给渲染库。这样导入边界
测试无需改动，渲染库可以被任何层无害引入。

**帧行数恒等于终端行数。** `Screen.layout(rows)` 先定死活动区与输入区高度，历史视口
取剩余行数；`render()` 恒返回 `rows` 行。渲染器的不变量是"光标停在内容最后一行"，
于是输入框天然固定在终端底行。resize 时行数变化被渲染器检测为全量重绘，历史按新宽度
重折行（`wrap_text` 已处理中文/emoji/ANSI 宽度）。

**思考只滚动展示末尾。** `TuiModel` 只保留思考增量的末尾数行（上限 4），结束时把总字数
折成历史里一行"已折叠"说明。屏幕上是小卡片，历史里是可追溯摘要，二者分开。实测抓帧
证明思考卡在运行期间被 reasoning 事件填充了 134 帧。

**工具卡按 `tool_call_id` 独立。** 并发工具的开始/结束事件用 id 对回各自的卡片，
Ctrl+E 切换第一张卡的展开态，展开后显示参数、耗时、结果大小与完整输出路径。一张工具
结束不会覆盖另一张的状态。

**计划面板常驻并原位更新。** `PlanUpdateEvent` 一到就替换 `PlanView`，活动区第一张卡
显示"计划 vN · 完成数/总数"与每步 `[x]/[>]/[ ]`，无需翻历史就能看到进度。

**默认模式按终端判定。** 有真实终端且未指定模式时进 TUI；stdin 是管道时仍走行式 REPL，
所有既有的管道测试与脚本场景保持不变。`--simple` 强制行式，`--tui` 强制全屏（无终端
则报用法错误）。三者互斥，装配前判定。

**审批与提问通道暂不接进 TUI。** 本次三条呈现要求不含交互式审批；TUI 模式下未绑定
`approval`/`question` 处理器，按失败关闭原则，需要批准的工具会被拒绝、提问按取消处理。
完整的终端内审批面板留待后续切片；需要它的场景用 `--simple`。

## 5. 如何验证

静态检查与全量测试（本切片新增 44 个用例，全部纳入）：

```bash
cd /Users/roy/Workspace/ppi
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/tui-verify-XXXXXX)" make verify
```

真实输出：

```
uv run ruff check .
All checks passed!
uv run ruff format --check .
413 files already formatted
uv run pyright
0 errors, 0 warnings, 0 informations
uv run pytest -q
2185 passed, 4 skipped, 62 deselected in 245.43s (0:04:05)
```

4 项 skip 是本机缺内核沙箱后端（sandbox-exec 探测失败），与本切片无关；62 项 deselected
是 `-m "not network"` 默认排除的真实端点用例。

本阶段最小相关测试（单独跑，便于定位）：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/tui-min-XXXXXX)" \
  uv run pytest -q \
  packages/braid-tui/tests/test_cards_and_screen.py \
  packages/braid-coding-agent/tests/modes/test_tui_model.py \
  packages/braid-coding-agent/tests/modes/test_tui_mode.py \
  tests/cli/test_tui.py
```

56 passed。覆盖：卡片折叠/展开/滚动、宽窄终端不越界、全屏帧输入固定底行、resize
全量重绘、思考滚动上限、并发工具卡独立、展开显示路径、计划实时同步、状态栏字段、
键位覆盖、命令解析与前缀补全、可打印字母不被快捷键吞掉、CLI 参数互斥与管道 REPL。

## 6. 真实端点实测结果

用 `.env` 内的 `DEEPSEEK_API_KEY`，模型 `deepseek/deepseek-flash`（reasoning 模型），
思考级别 `high`，**请求硬上限 5 次**，由测试里的 `RequestBudget` 在 `stream_fn` 上强制计数。
单次 prompt 让模型先列计划、读文件、把计划同步到完成、再回答；实测 3–4 次请求。

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/tui-live-XXXXXX)" \
  uv run --env-file .env pytest \
  packages/braid-coding-agent/tests/modes/test_tui_live.py -m network -q -s
```

真实输出（连续两次，均 4/5 次请求）：

```
[live] requests=4/5
[live] tool_cards=[('call_00_...', 'update_plan', 'done'),
                   ('call_00_...', 'read notes.txt', 'done'),
                   ('call_00_...', 'update_plan', 'done')]
[live] 思考卡出现帧数=134        （第二次 135）
[live] plan=PlanView(revision=2, total=2, completed=2,
      lines=('[x] 1. 读取 notes.txt 全部内容', '[x] 2. 汇报文件内容概括'))
[live] history_lines=6
1 passed in 4.03s               （第二次 3.83s）
```

实测证明四件离线测不到的事：真实 reasoning 流的 `ThinkingDelta` 事件能在执行期间驱动
小思考卡（134 帧）、真实工具调用产生按 id 独立的完成卡片、真实 `update_plan` 事件在
同一次运行里让计划面板出现并同步到 2/2 完成、真实工具结果带着文件内容进了转录。
思考卡是瞬时的（回合末尾收起），所以测试在订阅回调里逐帧抓快照验证，而非只看终态。

## 7. 尚未覆盖与已知限制

- TUI 模式未绑定审批与提问通道：需要批准的工具按拒绝处理，提问按取消处理。
- `/diff` 在全屏 TUI 里只提示摘要，完整差异查看用 `--simple`。
- `/resume`、`/compact` 在 TUI 里是提示入口，实际操作用行式 REPL。
- 浮层选择器（`/models`、`/sessions`）已接线但用方向键选择，鼠标交互未实现。
- 未做 ALT 键序列、终端焦点报告与鼠标事件；键盘以方向键 + Ctrl+E + Tab + Ctrl+C/D 为主。
  可打印字母一律留给输入框：工具卡展开用 Ctrl+E，避免吞掉字母 `e`。
- 输入框以 `/` 开头且命令名还没带空格参数时弹命令补全：↑↓ 选中、Tab 接受、Esc 关闭。
  候选来自 TUI 实际支持的命令表，按输入前缀过滤，选中项始终滚动在可视窗口内。
- Tab 接受后光标移到补全文本末尾：`Input.replace_before_cursor(count, text)` 借用
  prompt_toolkit 的 `Completion(start_position=-count)` 语义（先删后插，光标由结果推导），
  `set_value` 只在新参数里显式给 `cursor` 时才移动，旧调用方行为不变。
- 长时间运行的重排开销：每帧重算历史文本再交给差分渲染器，超长会话的帧成本随行数增长；
  `TuiModel.HISTORY_MAX_LINES` 限 400 行兜底。
