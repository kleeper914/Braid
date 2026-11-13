# Tab 确认补全：把指令候选写进输入行

日期：2026-11-13
分支：`refactor/optimize-tui`
范围：第一阶段指令添加的交互细节修正。TUI 界面美化仍未开始，等待审查。

## 1. 问题与现状

用户指出：指令补全应当由 Tab 把候选写进输入行，当前按 Tab 会切换到下一个指令。

`PromptToolkitInput` 用 `PromptSession` 承载交互输入，行首补全由 `_CommandCompleter` 提供。`PromptSession` 默认 `complete_while_typing=True`，在行首输入 `/` 加若干字母时，后台补全任务会生成候选并展开菜单。`prompt_toolkit` 的默认按键绑定把 `c-i`（Tab）交给 `menu-complete`：

- `key_binding/bindings/basic.py` 第 172 行把 `c-i` 绑定到 `menu-complete`。
- `key_binding/bindings/named_commands.py` 第 518 行的 `menu_complete()` 调用 `generate_completions()`。
- `key_binding/bindings/completion.py` 第 35 行的 `generate_completions()` 在 `buffer.complete_state` 已存在时调用 `complete_next()`，把高亮项移到下一个候选并写进缓冲区。

菜单展开之后每按一次 Tab 就切换一个命令，连按几次会在命令之间循环。菜单尚未展开时，Tab 调用 `start_completion(insert_common_part=True)`，补全结果要等后台任务完成，按键很快连续到达时来不及写入输入行。

## 2. 改动后的行为

`_command_completion_bindings()` 生成一张 `KeyBindings`，把 `c-i` 覆盖成写入候选：

- `buffer.complete_state` 已有候选时，选取 `complete_index` 指向的高亮项；菜单里没有高亮项时选取第一项。
- 菜单尚未生成、候选还在加载时，用 `CompleteEvent(completion_requested=True)` 同步调用 `buffer.completer.get_completions()`，选取第一项。Tab 的效果不依赖后台任务是否已跑完。
- 没有匹配候选时直接返回，输入行保持原样，也不会插入一个字面的制表符。
- 取到候选后调用 `buffer.apply_completion(completion)`，把候选文本写进输入行并把 `complete_state` 清空，菜单随之收起。

`complete_while_typing=True` 保持不变，候选列表仍随输入显示。`apply_completion()` 写入完整命令之后，`prompt_toolkit` 会过滤掉「补全没有新增内容」的单候选，菜单不会立刻重新弹出。方向键与 Shift+Tab 继续使用默认绑定在候选之间移动，Tab 负责确认。

## 3. Python 文件映射

| 文件 | 改动 |
|---|---|
| `packages/braid-coding-agent/src/braid_coding_agent/modes/repl.py` | 新增 `CompleteEvent`、`KeyBindings`、`KeyPressEvent`、`Input`、`Output` 导入；模块说明增加 Tab 补全一节；新增 `_command_completion_bindings()`；`PromptToolkitInput` 接入自定义绑定，并增加 `input`、`output` 两个可选参数 |
| `packages/braid-coding-agent/tests/repl/test_completion.py` | 新增五个无头按键测试 |
| `README.md` | 命令分组段落补充一句 Tab 补全说明 |
| `docs/learning/README.md` | 索引新增本任务文档 |
| `docs/refactor/2026-11-13-tab-completion.md` | 本文件 |

`cli.py`、`repl_commands.py`、`braid_ai`、`braid_agent`、`session/`、`mcp/`、`render/`、`braid_tui` 没有改动。agent 执行层没有新增功能，命令表与 `/help` 输出保持第一阶段的状态。

## 4. 取舍

覆盖 `c-i` 之前先确认了绑定优先级：`PromptSession._create_application()` 用 `merge_key_bindings([self.key_bindings, key_bindings])` 把自定义绑定排在默认绑定之前，因此 `key_bindings=` 传入的 `c-i` 会先命中，`menu-complete` 不再执行。

保留 `complete_while_typing=True`。关闭它会让候选列表只在按 Tab 时出现，用户失去边输入边看候选的能力，也无法用方向键挑选别的命令。这次改动要解决的是 Tab 的确认动作，菜单的显示时机保持不变。

没有覆盖 `s-tab`。默认 `menu-complete-backward` 承担向后移动候选，配合方向键后，Tab 用于确认，按键含义不再重叠。

`PromptToolkitInput` 增加 `input`、`output` 可选参数，让测试注入 `create_pipe_input()` 与 `DummyOutput()`。这两个类属于 `prompt_toolkit` 提供的无头输入输出实现，按键字节经过真实的 Vt100Parser 与 KeyProcessor，测试没有构造假的按键事件。`Repl` 本身已经接受注入的输入与输出，组合根不传这两个参数时仍使用真实终端。

## 5. 提炼出的 Agent 知识

按键绑定是交互契约的一部分，库默认值未必符合产品语义。`menu-complete` 适合在候选之间轮换，命令输入需要的是确认动作。定位这类差异要顺着「键名 → 命名命令 → 缓冲区方法」查到 `complete_next()`，再决定覆盖哪一层。

补全状态与输入文本是两份数据。`complete_state` 保存候选列表与 `complete_index`，高亮切换会临时改写缓冲区文本；`apply_completion()` 先回到原始文档，再写入选定候选，并清空状态。理解这个顺序才能解释「菜单收起」和「文本落定」同时发生。

异步补全带来竞态。后台任务尚未完成时按 Tab，等待型实现会丢掉这次按键。补一条同步获取候选的路径，行为就与按键到达的快慢无关。无头测试里默认绑定把 `/mo` 原样留在输入行，正是这个竞态的表现。

验证交互行为要覆盖菜单展开与未展开两种状态。菜单展开的用例先等待 `buffer.complete_state.completions` 真正出现，再送入按键，复现了人在终端里打完字停顿后按 Tab 的情形；一次性送入全部按键的用例则覆盖后台任务尚未跑完的情形。

## 6. 验证命令与真实结果

先补充测试再改实现。刚写入测试文件时，`PromptToolkitInput` 还没有 `input`、`output` 参数：

```bash
uv run pytest -q packages/braid-coding-agent/tests/repl/test_completion.py
```

输出 `4 failed in 0.43s`，四个用例都因 `TypeError: unexpected keyword argument 'input'` 失败。

只加入无头输入输出注入、尚未覆盖按键绑定时：

```text
2 failed, 2 passed in 0.48s
```

其中菜单展开用例送入 `/m` 加两次 Tab 得到 `/mcp`，精确复现了「切到下一个指令」。

实现 `_command_completion_bindings()` 之后：

```text
5 passed in 0.45s
```

五个用例分别是单次 Tab 写入首个候选、连续两次 Tab 保持已确认候选、菜单展开时连续两次 Tab 不再切换候选、普通提示词里的 Tab 不插入字符，以及无匹配候选时输入行保持不变。

静态检查：

```bash
uv run ruff check .            # All checks passed!
uv run ruff format --check .   # 243 files already formatted
uv run pyright                 # 0 errors, 0 warnings, 0 informations
graphify extract . --code-only # 6775 nodes, 19527 edges, 224 communities
```

完整验证：

```bash
TMPDIR=/Users/roy/Workspace/.braid-verify-tmp \
PATH="/Users/roy/Workspace/ppi/.scratch/bin:$PATH" make verify
```

输出 `1403 passed, 40 deselected in 51.65s`，其中 `40 deselected` 是默认排除的 `network` 标记用例。真实 provider 测试本次没有运行，没有发出付费请求。`tests/test_provenance.py` 在图谱重建之后通过。

环境处理有两处。系统临时目录的 `mkdir(exist_ok=True)` 在当前沙箱代理下会抛出 `EEXIST`，`TMPDIR` 需要指向项目外的 `/Users/roy/Workspace/.braid-verify-tmp`；放在项目内会让上下文文件测试读到仓库根的 `AGENTS.md`。命令被提升到无沙箱模式时，`head` 会回退到系统的 BSD 版本，`head -c 0` 输出 `illegal byte count -- 0`，让两个既有的管道断开测试失败。为正常沙箱使用的 toybox 创建符号链接 `.scratch/bin/head`，并把 `.scratch/bin` 放在 `PATH` 首位，恢复测试预期的外部命令行为。`.scratch/` 已被 `.gitignore` 排除。文档定稿之后，安全中心开始阻止删除临时文件，两次全量 pytest 各有 115 个依赖 `tmp_path` 的用例在 fixture 阶段报错；静态检查、补全测试与图谱新鲜度检查在同一状态下仍全部通过。安全提示要求停止重试，验证停在这里。这些失败来自运行环境，与本次源码改动无关。

## 7. 尚未覆盖的场景与已知限制

- `create_pipe_input()` 覆盖的是 `prompt_toolkit` 的按键解析，没有覆盖不同终端对 Tab 与 Shift+Tab 的实际编码差异。
- 只覆盖 `c-i`。`s-tab` 保持默认的向后移动候选。
- 候选仍来自 `SPECS` 的命令名与扩展注册的命令，只在行首且输入中没有空格时生效。
- `complete_while_typing=True` 会持续生成候选列表。Tab 写入完整命令之后，单候选被 `prompt_toolkit` 过滤，菜单不再出现；继续输入参数时菜单按原有规则重新生成。

## 8. 与后续阶段的关系

界面美化仍未开始，等待用户审查指令添加结果。第一阶段留下的 `/help` 中文 usage 错列问题仍归入界面美化范围。后续设计会保留这次确定的按键语义：候选列表随输入显示，方向键与 Shift+Tab 移动，Tab 确认。
