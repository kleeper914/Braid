# TUI 界面美化集成（第三阶段）

日期：2026-11-13
分支：`refactor/optimize-tui`
范围：把第二阶段审查通过的设计与 demo 集成进 `braid-coding-agent`。只改渲染层、REPL 呈现与 CLI 装配，agent 执行层没有改动。

## 1. 任务范围与执行顺序

用户分三步验收：先完成指令添加并暂停审查；审查通过后设计与可预览 demo 并再次暂停；审查通过后集成。前两步的记录分别是 `docs/refactor/2026-11-12-cli-commands-and-entry.md`、`docs/refactor/2026-11-13-tab-completion.md` 与 `docs/refactor/2026-11-13-tui-visual-design.md`。本文件记录第三步。

集成按设计文档第 3 节的文件映射执行。先补测试并跑出红色结果，再逐个文件接线，接着运行最小相关测试与 `make verify`，最后更新文档、索引与 graphify 图谱。

## 2. 改动前的实现

`cli.py` 用 `RenderStyle(width=_terminal_width(), color=sys.stdout.isatty())` 构造样式。`StreamRenderer` 把 `SessionEvent` 写成连续的行：`notice` 是 `· ` 开头的暗色行，工具调用折叠成一行摘要，并发工具共用一行 `\r\x1b[K` 原地覆盖的聚合 spinner，`status_line` 在每条助手消息结束后输出一条已经收尾的普通行。`startup` 由 `_show_banner()` 打印三行纯文本。

命令输出用 `write_line` 加一串 `notice`。`/help` 用 `f"{spec.usage:<26} {spec.summary}"` 排版，`<26` 按 Python 字符数补齐，含中文的 `/compact [要求]` 与纯英文 usage 在等宽终端里错列。`braid_tui` 包提供组件树与全屏差分渲染，只在示例里演示，没有接入 REPL。

## 3. 集成后的界面

### 3.1 主题模块

新增 `render/theme.py`。`Theme` 是一个带 `palette` 映射的冻结数据类，`LIGHT_THEME` 与 `DARK_THEME` 各提供 13 个角色的 `#rrggbb` 色值，`THEMES` 按名字索引，`resolve_theme(name)` 在未知名字处抛出 `KeyError`。`paint(text, role, theme)` 生成 truecolor 前景色 SGR 并在末尾复位，可选加粗。

同文件提供 `display_width`（由 `stream.py` 下沉）、`pad_to_width`（按显示列数补空格）、`progress_bar`（生成 `█░` 图形）。主题模块不依赖渲染器，因此没有循环导入。

`stream.py` 的 `_ROLE_ALIASES` 把旧的 `dim`、`bold`、`red` 等角色名映射到主题角色，调用点沿用旧名字，颜色值统一从 `Theme` 读取。`RenderStyle` 增加 `theme` 字段，默认 `LIGHT_THEME`。

### 3.2 渲染层的视觉方法

`StreamRenderer` 增加 `visual` 属性，等价于 `RenderStyle.color`。新增方法：

| 方法 | 交互终端 | 纯文本 |
|---|---|---|
| `write_line(text, role)` | 按角色上色 | 原样输出 |
| `section(title, subtitle)` | 加粗标题、副标题、一条 `─` 分隔线 | 标题行，副标题走 `notice` |
| `key_value(pairs)` | 键按显示宽度补齐到 12 列 | `· 键 值` 逐行 |
| `progress(label, percent, detail)` | 20 格进度条加百分比 | `· label：detail · 百分比` |
| `panel_row(left, right, tag)` | 左列补齐到 26 列，右列带状态标记 | `· 补齐后的左列 右列` |
| `rule()` | 一条按宽度生成的分隔线 | 不输出 |
| `status_line(text)` | `\r\x1b[K` 原地覆盖 | 完全不写 |
| `end_footer()` | 输入前换行收尾 | 不输出 |

`_write` 在写任何内容前调用 `_clear_footer()` 擦掉底部状态行。`status_line` 在文本没变化且状态行仍打开时直接复用，避免每个 delta 都重写控制序列；工具状态行在跑时占用同一行，此时状态行让位。`_paint` 在 `color=False` 时返回原文，管道与日志采集继续拿到纯文本。

`write_user` 在交互终端改成 `▌ 用户` 前缀，非 TTY 仍是 `braid> `。流式文本、工具摘要、思考折叠与事件顺序都没有改动。

### 3.3 REPL 呈现

`ReplOptions` 增加 `theme` 字段。`_show_banner()` 在交互终端画会话卡：上下各一条分隔线，标题是版本与「交互会话」，键值列出模型、工作目录、会话文件，下面接上下文进度条与累计费用、工具数、自动压缩触发线，末尾是帮助提示。非 TTY 保持原来的三行文本，`tests/cli/test_repl.py` 的逐字断言继续成立。

`/help` 按 `SPECS` 的 `status` 分成可用命令、预留接口、扩展命令三组，每组一个 `section`，每条命令一行 `panel_row`，预留接口带 `[接口]` 标记。usage 含中文时按 `display_width` 补齐，第一阶段记录的错列问题消失。

`/model`、`/mcp`、`/status`、`/context`、`/effort`、`/branch`、`/hooks`、`/diff` 的输出改用 `section` 与 `panel_row`。`/status` 与 `/context` 在交互终端用键值表，并把上下文占用画成进度条；纯文本路径保留原来的 `notice` 行与 `_context_lines`。`/diff` 的差异行用 `write_line(line, role)` 按 `+`、`-` 上色，纯文本仍是原文。`/export` 与预留接口命令的文本内容保持第一阶段的状态。

`_status_line_text()` 扩展成「模型 · 上下文百分比 · 累计费用 · 工具数 · /help 帮助 · Ctrl+C 取消」。`_on_event` 在每条会话事件渲染后重画状态行；输入循环在 `read_line` 之前调用 `end_footer()`，提示符从下一行开始。

### 3.4 CLI 主题入口

`cli.py` 增加 `--theme light|dark`，`THEME_NAMES` 是允许值，`parse_args` 对未知值写入一条 diagnostic，入口在装配前打印到 stderr 并返回退出码 1。`CliArgs.theme` 默认 `light`。

交互分支用 `color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")`，`theme = resolve_theme(args.theme)`，把两者传给 `RenderStyle` 与 `ReplOptions`。`NO_COLOR` 存在时走无颜色路径，非 TTY 的判定保持原样。`print`、`json`、`rpc` 三种通道的输出协议没有变化，主题只作用于交互画面。USAGE、模块说明与 `README.md` 的命令行清单同步补上 `--theme`。

命令表 `modes/repl_commands.py` 与 `braid_tui` 保持不动。Tab 确认补全、方向键与 Shift+Tab 的按键语义沿用上一阶段的结果。

## 4. Python 文件映射

| 文件 | 改动 |
|---|---|
| `render/theme.py`（新增） | `Theme`、两套配色、`resolve_theme`、truecolor 序列、`display_width`、`pad_to_width`、`progress_bar` |
| `render/stream.py` | `RenderStyle.theme`、`visual` 属性、角色别名、`_paint` 读主题；新增 `write_line(role)`、`section`、`rule`、`key_value`、`progress`、`panel_row`、`status_line` 原地刷新、`end_footer`、`_clear_footer`；`write_user` 的交互前缀 |
| `render/__init__.py` | 导出 `DARK_THEME`、`LIGHT_THEME`、`Theme`、`resolve_theme` |
| `modes/repl.py` | `ReplOptions.theme`；会话卡 banner；命令面板分组与两列对齐；状态行文本扩展与每条事件重画；输入前收尾；`_cmd_*` 的输出改用面板方法 |
| `cli.py` | `--theme` 解析与校验、`NO_COLOR` 处理、把主题传给 `RenderStyle` 与 `ReplOptions`、USAGE 与模块说明 |
| `tests/repl/test_theme.py`（新增） | 主题解析、未知名字失败、两套配色差异、SGR 序列、显示宽度、补齐、进度条，9 个用例 |
| `tests/repl/test_visual.py`（新增） | 主题色、面板、中文两列对齐、进度条、原地状态行、纯文本契约、会话卡、`/help` 分组、`/context` 进度、预留接口文本，13 个用例 |
| `tests/repl/test_render.py` | TTY 状态行的契约从「一条收尾的普通行」改成「原地覆盖 + 后续输出先擦除」 |
| `tests/cli/test_cli_entry.py` | `--theme dark` 被接受、未知主题报用法错误，2 个用例 |
| `README.md`、`docs/learning/README.md` | 命令行清单、交互呈现说明与索引 |
| `docs/refactor/2026-11-13-tui-integration.md` | 本文件 |

`braid_ai`、`braid_agent`、`session/`、`mcp/`、`modes/repl_commands.py`、`modes/print_mode.py`、`braid_tui` 的实现没有改动。界面美化只改变事件写成什么行，`handle` 的事件消费顺序、转录写入与 JSON/RPC 的 wire 映射保持不动。

## 5. 取舍

视觉判断收敛在 `RenderStyle.color` 与 `StreamRenderer.visual`。界面代码读一个属性，不在每个输出点重复判断终端类型，纯文本契约因此只需要一组测试钉住。

状态行与所有追加输出共用屏幕最后一行。`_write` 先擦除、`status_line` 后重画，是行式渲染里维持固定信息区的做法。工具状态行优先级更高，两者不会同时占用。全屏差分渲染器留在独立包里，本方案不接管终端 raw mode，也不与 `prompt_toolkit` 争夺屏幕控制权。

命令面板读取 `SPECS` 的 `usage`、`summary`、`status`、`note`。新增命令只需登记一处，面板分组、补全菜单与帮助输出同时生效。

主题色用 truecolor 前景色 SGR，没有写背景色，终端自身的浅色或深色背景保持不变。`--theme dark` 调整的是文字配色，这样同一套色值在两种终端背景里都能读。

## 6. 验证结果

新增测试写在实现之前。改动前 `render/theme.py` 不存在，`--theme` 也没有接入参数解析。先跑新增测试的真实结果：

```text
uv run pytest -q packages/braid-coding-agent/tests/repl/test_theme.py \
    packages/braid-coding-agent/tests/repl/test_visual.py \
    packages/braid-coding-agent/tests/repl/test_render.py \
    tests/cli/test_cli_entry.py 2>&1 | tail -30
  -> E   ModuleNotFoundError: No module named 'braid_coding_agent.render.theme'
  -> ERROR packages/braid-coding-agent/tests/repl/test_theme.py
  -> ERROR packages/braid-coding-agent/tests/repl/test_visual.py
  -> 2 errors in 0.34s
```

主题模块、渲染层与 REPL 接线之后，`cli.py` 尚未接线时的中间结果：

```text
uv run pytest -q packages/braid-coding-agent/tests/repl/test_theme.py \
    packages/braid-coding-agent/tests/repl/test_visual.py \
    packages/braid-coding-agent/tests/repl/test_render.py \
    packages/braid-coding-agent/tests/repl/test_completion.py \
    packages/braid-coding-agent/tests/repl/test_commands.py \
    tests/cli/test_cli_entry.py 2>&1 | tail -40
  -> stderr='Unknown option: --theme\n'
  -> FAILED tests/cli/test_cli_entry.py::test_theme_option_is_accepted_in_default_interactive_mode
  -> 1 failed, 124 passed in 1.84s
```

接线完成后的命令与真实输出：

```text
uv run pytest -q packages/braid-coding-agent/tests/repl/test_theme.py \
    packages/braid-coding-agent/tests/repl/test_visual.py \
    packages/braid-coding-agent/tests/repl/test_render.py \
    packages/braid-coding-agent/tests/repl/test_completion.py \
    packages/braid-coding-agent/tests/repl/test_commands.py \
    tests/cli/test_cli_entry.py
  -> 125 passed in 1.41s

TMPDIR=/Users/roy/Workspace/.braid-verify-final uv run pytest -q \
    packages/braid-coding-agent/tests/repl/ tests/cli/test_repl.py \
    tests/cli/test_cli_entry.py tests/cli/test_print_mode.py
  -> 194 passed in 7.62s

graphify extract . --code-only
  -> 6839 nodes, 19713 edges, 222 communities
  -> 286 files cached/unchanged, 9 re-extracted, 0 deleted

TMPDIR=/Users/roy/Workspace/.braid-verify-final \
PATH="/Users/roy/Workspace/ppi/.scratch/bin:$PATH" make verify
  -> uv run ruff check .                All checks passed!
  -> uv run ruff format --check .       246 files already formatted
  -> uv run pyright                    0 errors, 0 warnings, 0 informations
  -> uv run pytest -q                  1427 passed, 40 deselected in 45.18s
```

`40 deselected` 是默认排除的 `network` 标记用例，真实 provider 测试本次没有运行，没有发出付费请求。`tests/test_provenance.py` 在 `make verify` 内通过，确认图谱不比源码旧。

文档定稿之后又用 `pty.openpty()` 起了一个真实终端，运行 `--theme dark` 的 faux 会话并逐条送入 `/help`、`/context`、`/quit`。输出里有 47 行带 truecolor 序列，会话卡标题、分隔线、上下文进度条、可用命令与预留接口分组都在，退出码 0。去掉转义序列后的两列命令行：

```text
· /help                      列出可用命令与预留接口
· /compact [要求]            压缩当前上下文，可给摘要侧重点
· /permissions [子命令]      [接口] 权限管理
```

含中文的 usage 与纯英文 usage 落在同一列，第一阶段记录的错列问题在真实终端里也已消失。

环境处理沿用前两阶段的结论。系统临时目录的 `mkdir(exist_ok=True)` 在当前沙箱代理下会抛出 `EEXIST`，`TMPDIR` 指向项目外的 `/Users/roy/Workspace/.braid-verify-final`；放在项目内会让上下文文件测试读到仓库根的 `AGENTS.md`。命令被提升到无沙箱模式时，`head` 回退到系统的 BSD 版本，`head -c 0` 拒绝执行，让两个既有的管道断开测试失败。`.scratch/bin/head` 是指向 toybox 的符号链接，把 `.scratch/bin` 放在 `PATH` 首位即可恢复测试预期的外部命令行为；`.scratch/` 已被 `.gitignore` 排除。

## 7. 尚未覆盖的场景与已知限制

- 主题色使用 truecolor 前景色 SGR，只支持 16 色的终端会显示近似色。`NO_COLOR` 与非 TTY 输出保持纯文本，主题此时只影响配色表的选取，不会写控制字符。
- 状态行原地刷新依赖 `live=True`，在部分多路复用终端里可能与窗口尺寸变化重排叠加。窗口尺寸处理沿用现有的 `resize` 路径。
- demo 用 CSS 模拟终端窗口，字体度量、行高与 ANSI 着色和真实终端存在差异。集成后以包内测试和 `make verify` 固定输出。
- `/plan`、`/skills` 等 11 条预留接口在面板里带 `[接口]` 标记，执行时仍只输出依赖说明。`/mcp` 只有状态视图，管理操作没有接线。
- `/diff` 显示已跟踪文件的未暂存改动，`/export` 不写入图片、思考块与工具调用参数，`/branch` 序号随活动分支变化，`/effort` 会被模型档位钳制。这些都是第一阶段留下的行为，本次只改呈现。
- 主题没有写背景色，浅色终端选 `dark` 主题时需要终端本身是深色背景。

## 8. 第三阶段之后的产物

`docs/refactor/tui-preview.html` 保留为设计预览，可以继续用来对照真实终端的视觉层次。指令添加、Tab 补全、界面设计、集成四份记录都在 `docs/refactor/` 下，`docs/learning/README.md` 索引到 040。
