# 执行记录：`~/.braid/settings.json` 自定义供应商 + OpenAI Responses 适配

- 分支：`feat/add-settings-json`
- 日期：2026-11-20
- 任务来源：用户要求参考 Claude Code / Codex CLI / OpenCode 的成熟实现，让用户通过 `~/.braid/settings.json` 自定义供应商（base url、apikey、model name），兼容 OpenAI completion 与 responses 两种协议；完成本阶段测试、全量测试，并用 `.env.user` 的真实 Key 实测（每次不超过 5 次请求）。
- 用户附加要求：只写 `docs/task_logs/` 下的执行记录，不写 `user_docs` 与 `learning_docs`。

## 一、开工前状态

- `git status --short` 只有 ` M .gitignore`（`.env.user` 被加入忽略），无其他改动。
- `.env.user` 已存在，内容（密钥脱敏）：`BASE_URL=https://myai.bupt.edu.cn/llm-gw/v1`、`MODEL_NAME=deepseek-v4-flash`、`API_KEY=***`。
- 仓库里没有任何 settings.json 读取或 Responses API 实现；`config.py` 的 `MODEL_API` 常量把所有目录模型硬编码成 `openai-completions`，运行时只有 `OpenAICompatProvider` 打 `/chat/completions`。
- 项目约定（AGENTS.md）：全局配置目录 `~/.braid`，全局规则与 skills 已在 `~/.braid/` 这一层，`BRAID_AGENT_DIR` 可覆盖。

## 二、参考的成熟实现与取舍

| 工具 | 做法 | 本仓库取舍 |
|---|---|---|
| Claude Code | `~/.claude/settings.json` 的 `env` 块写 `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_MODEL`；设置文件里的变量覆盖 shell；明确禁止在会被提交的项目级 settings 里放凭证 | 只认全局 `~/.braid/settings.json`（`agent_dir.parent`），不提供项目级同名文件，避免凭证进仓库；不复用 `env` 块，直接用结构化的 `providers`，因为本仓库还要区分两种 API 协议与多个模型 |
| Codex CLI | `~/.codex/config.toml` 里 `model_provider` 指向自定义 base URL + env key | 已有 TOML 目录承担高级配置；settings.json 作为"最小可用"入口，优先级低于 config.toml，高级字段可在 TOML 里覆盖 |
| OpenCode | 配置文件里声明 provider 与 model 两层的映射 | 沿用本仓库既有的 `provider/id` 标识，settings.json 生成的模型自动进入 `/models`、`--model` 与会话记录 |

配置优先级定为：**内置目录 → settings.json → `~/.braid/config.toml` → 项目 config.toml → `--config` → 环境变量 → 命令行**。settings.json 放在最前面，是为了让后可以逐字段改从 settings.json 生成的模型（例如调小 `max_tokens`），而不是整条替换。

## 三、设计决定

1. **文件位置**：`<agent_dir>/../settings.json`，即默认 `~/.braid/settings.json`；`BRAID_AGENT_DIR` 改到别处时跟随它的父目录。文件不存在是正常的。
2. **两种写法**：
   - 扁平（一个供应商最省事）：`{"base_url":..., "apikey":..., "model":"..."}`，provider id 固定 `custom`；
   - 分组（多个供应商）：`{"providers":{"<id>":{"base_url":...,"apikey":...,"api":"openai-completions|openai-responses","models":["..."]}}}`，可选 `context_window` / `max_tokens` / `max_tokens_field`。
   两种写法同时出现直接报错，避免"以为扁平那份生效了"。
3. **凭证**：settings.json 的 `apikey` 允许用于远端端点（config.toml 的 `api_key` 仍只限本机），因为它在用户主目录、不会被提交；仍然保留 env / keychain 优先级，settings.json 的值作为兜底，并在 `braid auth status` / `/models` 里标注来源。
4. **协议**：`Model.api` 增加 `openai-responses`；`create_models()` 按 provider 的 `api` 分派到新适配器。Messages/工具/工具结果映射到 Responses 的 `input` 项，响应事件映射到现有的 12 种统一事件；`response.completed` 是语义完成信号，与 completion 侧的 `finish_reason` 对应。
5. **不新增依赖**：JSON 用标准库 `json`，HTTP 仍用已有的 `httpx`。

## 四、实施与验证记录

### 4.1 改动文件

新增：

| 文件 | 作用 |
|---|---|
| `packages/braid-coding-agent/src/braid_coding_agent/settings.py` | 读 `~/.braid/settings.json`，两种写法归一化到统一结构，形状校验；只认全局文件，避免凭证进仓库 |
| `packages/braid-ai/src/braid_ai/providers/openai_responses.py` | `/responses` 适配器：请求体映射、四类 SSE 事件到统一事件、用量折算、失败编码 |
| `packages/braid-coding-agent/tests/test_settings_json_loader.py` | 14 条：两种写法、字段级覆盖、凭证来源、错误文案 |
| `packages/braid-ai/tests/providers/test_openai_responses.py` | 10 条：请求形状、文本/思考/工具事件序列、HTTP 错误、缺完成信号 |
| `tests/cli/test_settings_json_cli.py` | 5 条进程级：`/models`、`get_state`、显式 `--model`、错误清单、配置错误早失败 |
| `tests/cli/test_settings_json_live.py` | 2 条 network 实测，硬预算 2 次请求 |
| `docs/task_logs/2026-11-20-settings-json-custom-provider.md` | 本文 |

修改：

| 文件 | 改动 |
|---|---|
| `config.py` | 新增 `ModelApi`、`MODEL_API_RESPONSES`；`_merge_settings()` 把 JSON 并进既有草稿；`ProviderEntry` 记 `api` 与 `api_key_source`；远端静态密钥只在来自 settings.json 时放行；`create_models()` 按协议分派 |
| `credentials.py` | 凭证来源区分 `settings.json` 与 `config.toml`，保留既有文案 |
| `openai_compat.py` | 导出同包适配器共享的边界工具别名（`decode_chunk`/`cancelled`/`apply_cost`/工具参数流等），避免复制两份逻辑；满足 pyright strict 的私有引用检查 |
| `braid_ai/__init__.py` | 导出 Responses 适配器与请求构造函数 |
| `.gitignore` | 忽略 `.env.user`（开工前已存在） |

### 4.2 关键实现细节

- **位置**：`settings_path(agent_dir) = agent_dir.parent / "settings.json"`，默认即 `~/.braid/settings.json`；`BRAID_AGENT_DIR` 改到别处时跟随父目录。
- **两种写法**：扁平 `{"base_url", "apikey", "model"}` → provider id 固定 `custom`；分组 `{"providers": {"<id>": {...}}}` → 可声明多模型与 `api`。两者同时出现报"二选一"。
- **默认值**：自定义模型没写窗口/输出上限时取 128000 / 16384（保守值，宁可早压缩）；后续 config.toml 可按字段覆盖。
- **凭证**：`api_key_source` 标记来源。config.toml 里的静态 Key 仍只准本机端点；settings.json 的 `apikey` 允许远端。env / keychain 优先级不变，settings.json 的值作为兜底。
- **Responses 映射**：`input` 项（`input_text`/`input_image`/`function_call`/`function_call_output`）、`max_output_tokens`、扁平 function 工具声明；响应侧 `response.output_text.delta` / `response.reasoning_summary_text.delta` / `response.function_call_arguments.delta` 映射到统一事件，完成信号取 `response.completed` 而非 `[DONE]`。

### 4.3 先写测试再实现

先补三组离线用例，跑出基线失败：

```text
$ TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/settings-base-XXXXXX)" \
  uv run pytest packages/braid-coding-agent/tests/test_settings_json_loader.py \
    packages/braid-ai/tests/providers/test_openai_responses.py \
    tests/cli/test_settings_json_cli.py -q
E   ModuleNotFoundError: No module named 'braid_ai.providers.openai_responses'
1 error in 0.24s
```

实现后：

```text
$ TMPDIR="..." uv run pytest <上述三个文件> -q
28 passed in 1.64s
```

### 4.4 静态检查与全量测试

```text
$ uv run ruff check <改动文件>    All checks passed!
$ uv run ruff format --check <改动文件>    8 files already formatted
$ uv run pyright                  0 errors, 0 warnings, 0 informations
```

第一次 `make verify` 暴露一处回归：`test_credentials.py::test_static_value_is_the_last_resort`
断言 `status.detail == "配置文件里的 api_key"`，而新代码把文案改成了 `config.toml 里的 api_key`。
改成"来源为 settings.json 才换文案，否则保持原文案"后修复。

最终全量（`network` 标记默认排除）：

```text
$ TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/settings-verify-last-XXXXXX)" make verify
2343 passed, 4 skipped, 66 deselected in 272.97s (0:04:32)
```

4 个 skipped 都是本机没有可用的内核沙箱后端（sandbox-exec 探测失败），与本次改动无关。
66 deselected 含 2 条新增 network 实测。

## 五、真实端点实测记录

### 5.1 怎么做的

1. `.env.user`（已在 `.gitignore` 中）提供三项真实配置：
   `BASE_URL=https://myai.bupt.edu.cn/llm-gw/v1`、`MODEL_NAME=deepseek-v4-flash`、`API_KEY=<真实密钥，不写进记录>`。
2. 测试由 `--env-file .env.user` 把这三项注入 pytest 进程；用例在临时目录现场生成
   `<tmp>/home/.braid/settings.json`，内容就是这三项加 `"api": "openai-completions"`
   与保守的窗口/输出上限。**密钥只落在临时 settings.json，不进仓库、不进命令参数**。
3. 子进程环境里删掉 `BASE_URL` / `MODEL_NAME` / `API_KEY` / `DEEPSEEK_API_KEY` /
   `OPENAI_API_KEY`，只把 `HOME` 与 `BRAID_AGENT_DIR` 指向临时目录。这样请求能成功，
   只能说明凭证与端点确实来自 settings.json。
4. 每次调用带 `--no-retry --max-tokens 64`，避免一次失败触发重试导致请求数失控。
   预算常量 `MAX_REQUESTS = 2`，超限直接 `pytest.fail`。

### 5.2 执行的命令与结果

```text
$ TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/settings-live-XXXXXX)" \
  uv run --env-file .env.user pytest tests/cli/test_settings_json_live.py -m network -q -s
..
2 passed in 2.73s
```

为留下可核对的响应正文，加了打印后重跑一次（仍是每次运行 2 次请求）：

```text
$ TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/settings-live2-XXXXXX)" \
  uv run --env-file .env.user pytest tests/cli/test_settings_json_live.py -m network -q -s

[实测 1] stdout:
收到

[实测 1] stderr:

.
[实测 2] stdout:
7

[实测 2] stderr:

.
2 passed in 2.45s
```

两次真实回答分别是"收到"与"7"，均来自 `custom/deepseek-v4-flash`，请求路径为
`https://myai.bupt.edu.cn/llm-gw/v1/chat/completions`。每轮运行恰好 2 次请求，
低于任务要求的 5 次上限；两轮共 4 次。stdout 没有打印密钥，stderr 为空。

### 5.3 未覆盖与已知限制

- Responses 协议只做了 MockTransport 级验证（10 条用例），没有拿真实 Key 打 `/responses`：
  `.env.user` 给的网关是 OpenAI completions 兼容端点，不能假定它实现 Responses API，
  贸然实测会浪费请求且得不到有效结论。Anthropic Messages 兼容按任务要求本次不做。
- settings.json 只提供全局单文件，没有 Claude Code 那套项目级 / 本地级分层；这是为了
  避免带凭证的文件被提交。需要按项目切换时可用 `BRAID_AGENT_DIR` 指到不同的配置根。
- 配置在进程启动时读一次，运行中改 settings.json 不会影响当前会话（与 config.toml 一致）。

## 六、追加修改：全局配置根统一到 `~/.braid/`

用户随后要求：一切 `~/.braid` 内的设置（AGENTS.md、skills、subagents、settings.json 等）
都不能落在 `~/.braid/agent`，强制改为 `~/.braid/`。这是一次 `agent_dir` 语义变更，
不只是字符串替换。

### 6.1 行为改动

| 位置 | 改动 |
|---|---|
| `cli.py:_agent_dir()` | 缺省从 `~/.braid/agent` 改为 `~/.braid`；`BRAID_AGENT_DIR` 仍是覆盖变量 |
| `session/manager.py:default_session_dir()` | 独立兜底路径同步为 `~/.braid`（这里不经过 `_agent_dir()`） |
| `settings.py:settings_path()` | 从 `agent_dir.parent / settings.json` 改为 `agent_dir / settings.json` |
| `prompt/context_files.py` | 全局 `AGENTS.md` 从 `agent_dir.parent / AGENTS.md` 改为 `agent_dir / AGENTS.md` |
| `skills/loader.py` | 原来扫两个用户级目录（父目录与 agent_dir 下各一份），现在合并成唯一一处 `agent_dir / skills` |

配置根下的布局统一为：`AGENTS.md`、`settings.json`、`config.toml`、`skills/`、`agents/`、
`mcp.json`、`mcp_trust.json`、`mcp_oauth.json`、`models-cache.json`、`sessions/`、
`repl_history.txt`。

### 6.2 文档与测试同步

- 全仓库的 `~/.braid/agent` 字面量改为 `~/.braid`（AGENTS.md、README、plan、docs/learning、
  docs/user_docs 与源码 docstring）。`docs/user_docs/braid-skills.md` 重写了"两处全局技能目录"
  的段落为单一目录；两个学习文档的示例输出路径也同步。
- 依赖父目录语义的测试重写：settings loader 的 agent_dir 改为 tmp 根；context_files 改为验证
  "父目录的 AGENTS.md 不被读取"；skills loader 改为验证"只有配置根的技能被发现"。
- 靠 `HOME` 走默认路径的 CLI 测试（MCP 命令、信任记录、sandbox、上下文快照）把断言路径从
  `~/.braid/agent/...` 改为 `~/.braid/...`；显式设置 `BRAID_AGENT_DIR` 的测试同步去掉 `agent` 层级。

### 6.3 验证

```text
$ TMPDIR="..." uv run pytest tests/cli/test_mcp_command.py tests/cli/test_mcp_trust.py \
    tests/cli/test_sandbox.py packages/braid-coding-agent/tests/prompt/test_context_snapshot.py \
    packages/braid-coding-agent/tests/prompt/test_context_files.py \
    packages/braid-coding-agent/tests/skills/test_loader.py \
    tests/cli/test_settings_json_cli.py -q
75 passed in 12.87s
```

首次全量跑出 7 条失败，全部是上述路径假设没改干净的测试夹具，修完 75 条定向用例全绿。

最终全量（`network` 标记默认排除）：

```text
$ TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/path-final-verify2-XXXXXX)" make verify
2342 passed, 4 skipped, 66 deselected in 264.83s (0:04:24)
```

比路径改动前的 2343 少 1 条，是因为两个"扫两处用户技能目录"的用例合并成了一条
"只扫配置根"的用例。4 个 skipped 仍是本机没有可用的内核沙箱后端。

### 6.4 真实端点复测

配置根变更后重跑 .env.user 实测，确认 settings.json 在新位置仍生效：

```text
$ TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/path-live-XXXXXX)" \
  uv run --env-file .env.user pytest tests/cli/test_settings_json_live.py -m network -q -s

[实测 1] stdout:
收到
[实测 2] stdout:
7
2 passed in 9.54s
```

仍是 2 次请求（上限 5），回答与路径改动前一致。子进程只把 `HOME` / `BRAID_AGENT_DIR`
指向临时目录，凭证与端点仍只来自新位置的 `~/.braid/settings.json`。

## 七、真实 `~/.braid/settings.json` 落地核对（用户追问）

### 7.1 先澄清此前的实测范围

第五、六节里的 live 用例把 `HOME` 与 `BRAID_AGENT_DIR` 指向了**临时目录**，settings.json
也写在临时目录里。那验证的是"settings.json 这条加载链路能通"，但**没有**在真实
`~/.braid/settings.json` 落盘。用户追问后补做这一步。

### 7.2 权限检查与写盘

```text
$ ls -ld ~/.braid
drwxr-x---  6 roy  staff  192  11-20 14:02 /Users/roy/.braid
$ [ -w ~/.braid ] && echo yes
yes
$ ls ~/.braid/settings.json        # 写之前不存在
No such file or directory
```

`~/.braid` 可写，因此不需要退回项目的 `.braid/`。用 `.env.user` 的三项生成 JSON，
权限设为 `0600`（含真实密钥，不能是默认的 644）：

```text
written: /Users/roy/.braid/settings.json
mode: 0o600
base_url: https://myai.bupt.edu.cn/llm-gw/v1
model: deepseek-v4-flash
apikey: <masked, len=51>
```

### 7.3 CLI 确认读到真实文件

```text
$ uv run python -m braid_coding_agent.cli models --cwd /Users/roy/Workspace/ppi
  custom/deepseek-v4-flash · 上下文 128000 · 输出 64 · 输入 text
配置文件：/Users/roy/.braid/settings.json
凭证：...；custom ← settings.json 里的 api_key
```

### 7.4 用户可直接执行的测试

新增 `tests/cli/test_settings_json_home_live.py`，两条用例：

1. `test_settings_json_values_match_env_user`（零请求）：逐项比对真实 settings.json
   与 `.env.user` 的 `BASE_URL` / `MODEL_NAME` / `API_KEY`，证明数据确实来自 `.env.user`。
2. `test_real_home_settings_json_drives_a_real_request`（1 次请求，硬预算）：不改 HOME、
   不设 `BRAID_AGENT_DIR`，直接让 CLI 读真实 `~/.braid/settings.json` 发一次请求。

执行：

```bash
cd /Users/roy/Workspace/ppi
uv run pytest tests/cli/test_settings_json_home_live.py -m network -q -s
```

真实输出：

```text
[核对] settings.json 的 base_url / model / apikey 与 .env.user 完全一致
.
[配置] /Users/roy/.braid/settings.json（权限 0o600）
[配置] base_url = https://myai.bupt.edu.cn/llm-gw/v1
[配置] model    = deepseek-v4-flash
[配置] apikey   = <已读取，长度 51>
[实测] stdout:
收到

[实测] stderr:

.
2 passed in 1.02s
```

只有 1 次真实模型请求，低于 5 次上限。至此可确认：`.env.user` 的值已写入真实
`~/.braid/settings.json`，CLI 读到该文件，并用其中的 Key 完成了真实调用。

全量复核（新增 home live 用例后）：

```text
$ TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/final-verify-XXXXXX)" make verify
2342 passed, 4 skipped, 68 deselected in 261.46s (0:04:21)
```

68 deselected 含 3 条 network 用例（settings live 2 条 + home live 1 条）。

## 八、追加修改：修复深色背景下的文字可读性

### 8.1 现象与根因

用户在深色背景终端里反馈"输出文字完全无法看清"。对截图做像素取样：

- 终端背景 `#1f1f28`（31,31,40）；
- `用户 你是谁` 为 `#0969da` —— 正是浅色主题的 `user`，对比度 3.15:1；
- `模型切换为 …` 为 `#6b7280` —— 浅色主题的 `muted`，对比度 3.38:1。

源码里 `--theme` 的默认值在五处硬编码为 `light`，且没有任何终端背景探测。
浅色主题的正文是近黑色 `#1f2328`，在深色背景上对比度接近 1:1，等于看不见。

### 8.2 改动

- `render/theme.py`：新增 `THEME_NAMES`（`auto|light|dark`）、`detect_theme()` 与
  OSC 11 背景查询。查询走 `rgb:` 应答解析 + sRGB 相对亮度阈值 0.5，探测失败取深色。
  查询前短暂切 raw 模式：OSC 应答不带换行，规范模式的 stdin 读不到；逐字节读并在
  首字节不是 ESC 时停手，避免吞掉用户已经敲下的字符；`finally` 恢复原始终端属性。
- `BRAID_THEME=light|dark` 可作为环境变量覆盖，命令行 `--theme` 仍优先。
- `cli.py`：`CliArgs.theme` 默认改为 `auto`，两处帮助文本同步，`THEME_NAMES` 从
  theme 模块导入，不再重复定义。
- 显式 `light` / `dark` 从不触发 OSC 查询。

### 8.3 验证

单元测试用注入的 probe 覆盖应答解析、亮度判断、环境变量覆盖、探测失败回退；
进程级用例用 `pty.fork()` 模拟终端回答 OSC 11，断言输出里的 truecolor 序列确实切换：

```text
$ TMPDIR="..." uv run pytest tests/cli/test_theme_detection.py \
    packages/braid-coding-agent/tests/repl/test_theme.py \
    tests/cli/test_cli_entry.py -q
30 passed in 4.94s
```

手工 pty 对照（同一命令，仅终端应答不同）：

```text
reply 1f1f/1f1f/2828 | light muted False | dark muted True
reply f7f7/f8f8/fafa | light muted True  | dark muted False
```

深色背景拿到 `#8b949e`（5.31:1），浅色背景拿到 `#6b7280`（4.6:1），都可读。

全量验证（theme 改动后）：

```text
$ TMPDIR="$(mktemp -d ...)" make verify
2356 passed, 4 skipped, 68 deselected, 2 warnings in 266.53s (0:04:26)
```

两条 warning 来自 pytest 进程多线程时 `pty.fork()` 的 Python 3.12 弃用提示，
与被测代码无关；随后在两条伪终端用例上加了针对性的 filterwarnings，重跑
`3 passed`，无告警。显式 `--theme` 从不触发 OSC 查询，也不会抢走用户输入。
