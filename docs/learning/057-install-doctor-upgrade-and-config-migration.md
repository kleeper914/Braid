# 安装自检、版本升级与配置迁移：让一台机器上的 braid 状态可查询

对应 `plan/2026-10-30-maturity-roadmap.md` 的 S48「安装、入口与发布」。048 交付了本地 wheel 与 sdist，049 交付了一键安装脚本，入口与 `--version` 早已就位。本切片补上剩下的四件事：装机后的自检、版本升级、配置模板与迁移、发布前的产物门禁。

---

## 1. 改动前的现状与流程

装完 braid 之后，用户能做的只有"跑一条提示看它能不能回"，出问题只能靠猜：

| 问题 | 改动前的处置方式 |
|---|---|
| 缺 API Key | 跑 `braid models` 看某一行写着「不可用」，再翻文档找该设哪个环境变量 |
| 配置文件写错 | 启动时报一行带路径的错误，改完再试 |
| 沙箱开不起来 | `--sandbox workspace-write` 启动失败，错误里带安装建议 |
| `braid` 命令找不到 | 靠自己判断是 PATH 没刷新还是装错了环境 |
| 想升级 | 重跑一遍 `install.sh`，不知道有没有新版，也不知道会装成哪个版本 |
| 配置文件是旧格式 | 没有版本概念，字段改名时只能整篇重写 |
| 发布前检查 | 只有 `make verify` 与 `make smoke`，产物里混进缓存没有断言 |

`config.toml` 里没有版本键。`load_config` 的合并顺序是"内置默认值 → 全局 → 项目 → `--config` → 环境变量 → 命令行"，读取与校验在同一个函数里完成，中间没有插入迁移的位置。

## 2. 本次改动的文件映射与取舍

新增：

| 文件 | 职责 |
|---|---|
| `packages/braid-coding-agent/src/braid_coding_agent/config_files.py` | `config_version` 常量、迁移表、文本级迁移函数、旧目录搬迁计划、默认配置模板 |
| `commands/doctor.py` | 十项检查、严重程度模型、文本与 JSON 两种输出 |
| `commands/upgrade.py` | 索引查询、版本比较、命令拼装、确认与执行 |
| `commands/config.py` | `path` / `init` / `migrate` 三个子命令 |
| `tests/cli/test_doctor.py`、`test_upgrade.py`、`test_config_command.py`、`packages/braid-coding-agent/tests/test_config_files.py` | 各自切片的契约 |
| `fixtures/pypi/pypi_index.py` | 按 PyPI JSON API 形状回包的测试服务器 |

修改：

| 文件 | 改动 |
|---|---|
| `config.py` | 读文件前先迁移、`config_version` 进白名单、`AgentConfig` 增加 `config_version` 与 `pending_migrations` |
| `cli.py` | 子命令表加 `doctor` / `upgrade` / `config`，帮助文本与模块文档补安装面一节 |
| `commands/__init__.py` | 模块文档列出六个子命令 |
| `pyproject.toml` | 增加 `packaging>=24.0` |
| `tests/test_packaging_contract.py` | 构建五个包并断言 wheel 与 sdist 的内容 |
| `Makefile` | 增加 `doctor` 与 `release` 目标 |
| `README.md`、`docs/user_docs/installation.md`、`docs/user_docs/usage.md` | 安装面说明 |

几处设计取舍值得写清。

**迁移在文本上做。** 迁移函数的输入与输出都是文件原文：

```text
原文（含注释、空行、字段顺序） → 迁移函数 → 新原文 → tomllib 校验版本戳
```

用 TOML 写回器重排整篇会把用户手写的注释与分组全部压平，一份"迁移完看起来像别人写的"配置比不迁移更糟。文本级迁移的代价是每一步只能做文本上说得清的动作（补一个键、改一个值、搬一段），这恰好覆盖配置结构的演进方式。每一步执行完立刻用 `tomllib` 读出 `config_version`，写错会当场失败。版本 0 → 1 这一步只补 `config_version` 一个键；真实的结构迁移（旧布局 `~/.braid/agent/` 搬上来）发生在文件系统上，由 `braid config migrate` 完成。

**读取时就地迁移，写回交给显式命令。** `load_config` 读到没有版本戳的文件时先迁移再校验，`AgentConfig.pending_migrations` 记下哪几份文件经历过迁移。写回磁盘会改用户的文件，属于用户该点头的动作，因此只在 `braid config migrate` 里做，并且先在旁边留一份 `.bak`。启动路径不打印这类提示：RPC 与 `--mode json` 的 stderr 是诊断通道，正常运行时应当为空，一句"你的配置是旧版本"会把这条契约破坏掉。配置状态改由 `braid doctor` 与 `braid config path` 报告。

**搬迁排在写回之前，冲突时整体停下。** 旧目录里可能有一份 `config.toml`，搬上来它就是全局配置。命令先做搬运再做版本迁移，备份留在新位置旁边。任一条目在新位置已有同名文件时，整个命令失败并列出两条路径：旧目录里的 `AGENTS.md` 与新位置的 `AGENTS.md` 都可能是用户手写的内容，覆盖任何一份都会丢东西。搬完旧目录本身保留，命令提示"确认无误后可以删除"。自动删掉一个用户可能还想翻一翻的目录是不可逆动作。

**`doctor` 分三档结论，只有 `fail` 影响退出码。** `ok` 表示正常，`warn` 表示建议处理，`fail` 表示现在用不起来。缺一个 provider 的 Key 是 `warn`（另一家还能用），一家都没有是 `fail`（`braid` 发不出任何请求）。沙箱后端不可用时，配置里 `mode = off` 是 `info`（不依赖它），配置里要内核沙箱则是 `fail`（启动必然失败）。这套分级让 `doctor` 在装机后第一次运行就能给出可读的结论，把"没配 OpenAI"和"Python 版本不对"分开报。

**`doctor` 不联网。** 它读配置文件、环境变量、钥匙串、`PATH`，再起一个最小 `/bin/true` 探测沙箱后端。版本检查属于 `braid upgrade --check`。启动路径与自检路径都不发模型请求、不查包索引，这是 031 定下的约束：一次外部请求不该决定首屏能不能出来。

**升级是显式命令。** 每次启动都问一次索引，等于把离线可用性与首屏延迟交给一次外部请求。`braid upgrade` 是用户主动发起的那一刻，它可以联网。查到的版本用 `packaging.version.Version` 比较（PEP 440 的预发布、本地版本号与区间判定不适合自己实现），同时用 `packaging.specifiers.SpecifierSet` 核对 `requires_python` 与本机解释器：装一个自己解释不了的版本，下一次启动就会在导入阶段失败。

**升级前先确认"装的是不是正在跑的这份代码"。** `installation_kind()` 从模块文件往上找最近的 `pyproject.toml`：找到就是源码可编辑安装，找不到就是装在 `site-packages` 里的包。源码树里执行 `braid upgrade` 会被拒绝并给出两条出路（`git pull` 加 `uv sync`，或先 `uv tool uninstall` 再安装）。`uv tool install` 装的是另一份代码，正在运行的这份不会变，用户会以为升级成功了。安装完成后打印的版本号由 `uv tool dir --bin` 找到启动器再跑一次 `--version` 读出，确认装上去的是新产物。

**退出码 `10` 表示"有动作待执行"。** `braid upgrade --check` 在有新版时、`braid config migrate --check` 在有迁移时都返回 `10`。脚本据此区分"查过了，确实该动"与"查失败"，不需要解析人读的输出。`--yes` 没给且 stdin 不是终端时，`upgrade` 只打印将要执行的命令并返回 `10`，不擅自安装。

**产物内容用构建后的断言固定。** `make verify` 里的 `tests/test_packaging_contract.py` 会离线构建五个包到临时目录，逐个打开 wheel 与 sdist 断言没有 `__pycache__`、`.pyc`、`.pytest_cache`、`.scratch`、`tests/` 与 `.DS_Store`，并检查 wheel 带许可证、CLI 的 wheel 声明了 `packaging`。构建耗时约 0.2 秒，每次跑测试都是当前源码打出来的产物，不会去看上一次留下的 `dist/`。

## 3. 提炼出的 Agent 知识

**配置格式需要版本号，且迁移要发生在校验之前。** 校验函数只会对着当前结构判断，旧文件在它眼里全是"未知字段"。把迁移插在解析与校验之间，旧文件就能被新程序读懂；把迁移做成幂等的纯函数（原文进、原文出），测试可以同时断言"迁移后的内容"与"再迁一次没有变化"。

**用户手写的文件，机器只做能解释清楚的改动。** 文本级迁移保住了注释、空行与顺序，代价是每一步都要能说清改了什么。这条边界比"用序列化器重写"更符合配置文件的性质：它是用户维护的文档，也是程序读取的数据。

**"检查"命令的价值在分级。** 把发现问题分成"必须处理"与"建议处理"，退出码只表达前者，`doctor` 才能同时服务两种场景：人看一遍知道下一步做什么，脚本拿退出码决定要不要拦住流程。

**升级必须验证"装的是不是正在跑的这份代码"。** 分发形态有两种（工具安装、源码可编辑），升级动作只对前一种成立。判据放在文件系统上（模块文件是否有 `pyproject.toml` 祖先）比放在环境变量上可靠：`uv run` 与 `pip install -e` 都会留下这个痕迹，而工具安装不会。

**网络动作要有一个明确的发起者。** 启动路径保持离线，把"查索引""拉模型清单"这类动作留给显式命令，用户就能在完全断网的机器上使用同一个程序，只是少了那两个子命令。

**产物内容是一条可以提前失败的契约。** wheel 里收什么由构建后端的收录规则决定，看一眼源码目录得不出结论。构建一次再打开归档断言，比在发布说明里写"产物不含测试文件"可靠。

## 4. 如何验证

所有命令在仓库根目录执行，`uv` 位于 `~/.local/bin/uv`。

三项静态检查与全量测试：

```bash
export PATH="$HOME/.local/bin:$PATH"
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/release-XXXXXX)"
TMPDIR="$TMPDIR" make verify
```

`ruff check` 输出 `All checks passed!`，`ruff format --check` 输出 `476 files already formatted`，`pyright` 输出 `0 errors, 0 warnings, 0 informations`，pytest 结果 `2421 passed, 4 skipped, 68 deselected in 316.07s`。四个 skip 仍是本机 `sandbox-exec` 探测失败导致的沙箱执行用例。

发布门禁（验证加干净环境安装）：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/release-XXXXXX)"
TMPDIR="$TMPDIR" make release
```

`make release` 先跑 `verify`，再由 `smoke` 在 `.scratch/smoke-venv` 里离线安装五个 wheel。输出末尾：

```text
.scratch/smoke-venv/bin/braid --version
braid 0.1.0
.scratch/smoke-venv/bin/braid -p --model faux/faux-1 --script fixtures/scripts/hello.json --no-session "你好"
你好！我是 Braid 的 faux 模型。
```

隔离安装到 `uv tool` 目录，再跑自检：

```bash
TMP="$(mktemp -d /Users/roy/Workspace/ppi-tmp/live-install-XXXXXX)"
export UV_TOOL_DIR="$TMP/tools" UV_TOOL_BIN_DIR="$TMP/bin"
./install.sh
BRAID_AGENT_DIR="$TMP/home" PATH="$TMP/bin:/usr/bin:/bin" "$TMP/bin/braid" doctor --cwd "$TMP/project"
```

`install.sh` 输出 `安装完成：braid 0.1.0`，`uv tool list` 列出 `braid-coding-agent v0.1.0`。这次安装设置了 `UV_TOOL_*`，脚本按隔离安装处理，只打印入口路径，不执行 `uv tool update-shell`——否则临时目录会被写进 `~/.zshenv`，见 [060](./060-install-path-shadowing.md)。`doctor` 在装机环境下逐项判定，末尾为：

```text
[ok] 安装方式：已安装包（…/tools/braid-coding-agent/lib/python3.13/site-packages）
[ok] 入口：…/bin/braid
[ok] 凭证：deepseek：macOS Keyring deepseek
[warn] 凭证：openai：未配置：环境变量 OPENAI_API_KEY 为空；运行 braid auth login openai 写入系统钥匙串
[info] 沙箱：后端不可用（sandbox-exec 探测失败：sandbox_apply: Operation not permitted）；当前 mode = off，不依赖沙箱
检查完成：6 项通过，1 项建议处理，0 项必须处理
```

退出码 0。同一台机器上工作区的 `braid doctor` 报 `[info] 安装方式：源码可编辑安装`，两种分发形态都能被认出来。

真实升级，从已安装的工具里执行（`UV_TOOL_DIR` 与 `UV_TOOL_BIN_DIR` 指向上面的临时目录）：

```bash
BRAID_AGENT_DIR="$TMP/home" "$TMP/bin/braid" upgrade --dist dist --check   # 退出码 10
BRAID_AGENT_DIR="$TMP/home" "$TMP/bin/braid" upgrade --dist dist --yes     # 退出码 0
"$TMP/bin/braid" --version
```

`--check` 打印 `uv tool install --reinstall --force --find-links dist braid-coding-agent`；`--yes` 真的执行了它，uv 解析 27 个包并输出 `Installed 1 executable: braid`，命令收尾打印 `升级完成。新版本：braid 0.1.0` 与 `braid 0.1.0`。这个版本号来自 `uv tool dir --bin` 找到的启动器，不是被升级进程自己的。

对真实索引查一次（此时包还没有发布）：

```bash
"$TMP/bin/braid" upgrade --check
```

输出 `braid: 索引里没有 braid-coding-agent（https://pypi.org/pypi/braid-coding-agent/json 返回 404）：它还没有发布到那里。用 braid upgrade --dist <含 wheel 的目录> 从本地产物升级`，退出码 1。这条路径是本切片上线时的真实状态，也是 `--dist` 存在的原因。

配置迁移的端到端：

```bash
mkdir -p "$TMP/legacy/agent/skills/demo"
printf '# 旧配置\n\n[retry]\nmax_retries = 1\n' > "$TMP/legacy/agent/config.toml"
BRAID_AGENT_DIR="$TMP/legacy" uv run braid config migrate
BRAID_AGENT_DIR="$TMP/legacy" uv run braid config migrate
```

第一次输出列出两条规划（旧布局 `agent/config.toml` 上移、全局配置 `版本 0 → 1`），执行后打印搬动与写回位置，`config.toml` 首行变成 `config_version = 1`，原文件存为 `config.toml.bak`，`skills/demo/SKILL.md` 出现在新位置。第二次输出 `配置已经是最新版本，没有需要迁移的内容`，退出码 0。

真实端点实测，两次单发，每次一次模型请求（预算上限 5 次）：

```bash
set -a && . ./.env && set +a
BRAID_AGENT_DIR="$TMP/home" "$TMP/bin/braid" -p --model deepseek/deepseek-flash \
    --no-session --cwd "$TMP/project" "用一句话说明你能为用户做什么"
BRAID_AGENT_DIR="$TMP/home2" uv run braid -p --model deepseek/deepseek-flash \
    --no-session --cwd "$TMP/empty" "用一句话说明命令行参数 --no-session 的作用"
```

第一次（已安装的 0.1.0 产物，包含本切片全部改动）回答 `我能读写和搜索项目代码、执行命令并验证结果，帮你完成调试、重构、新功能开发等编码任务。`，退出码 0。第二次（工作区可编辑安装）回答 `--no-session 让 CLI 在本次运行中不创建、不恢复也不持久化会话…`，退出码 0。两次都证明加入 `packaging` 依赖、改动配置读取路径之后，模型选择与请求链路仍然可用。

## 5. 尚未覆盖的场景与已知限制

- Windows 只有文档里的手动命令，没有 `install.ps1`：开发机上没有 PowerShell，写一个无法解析检查的脚本不如不写。
- `braid upgrade` 没有回滚：`uv tool install` 失败时用户仍是旧版本（uv 自己保证不会装到一半），但升级成功后无法用这条命令退回上一版。
- 交互确认分支（终端里回答 `y/N`）没有自动化用例：测试只覆盖非终端路径返回 `10` 的行为，真终端下的提问靠手工实测。
- 发布门禁由 `make release` 组成：`verify`（含 wheel 与 sdist 的内容契约）加 `smoke`。行为评测集尚未建立（S47），它的确定性用例还没有进入这条链。
- 索引只支持 PyPI 的 JSON API 形状。私有索引（devpi、artifactory 的 simple 页面）没有实现，需要时用 `--dist` 走本地产物。
- 迁移表目前只有一步。结构迁移的扩展点是 `MIGRATIONS`，契约测试要求版本连续、每步幂等、每步输出可解析；真正需要改字段的那一步还要把"整篇重写"引入，届时普通写回器无法保住注释，得单独设计。
- `doctor` 会读系统钥匙串，macOS 上首次读取可能弹出授权框。这是钥匙串本身的交互，`braid auth status` 一样。
- `doctor` 的 MCP 检查只看命令是否存在、URL 是否 https，不发起连接：自检不该启动外部进程。
- PyPI 上的包名占用情况仍未核查，`braid-ai` 等名字可能已被占用。发布前要逐个确认。
