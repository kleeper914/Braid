# 一键安装：把六种手动步骤收成一条命令

对应 `plan/2026-10-30-maturity-roadmap.md` 的 S48「安装、入口与发布」。目标是让安装体验接近 Claude Code 的原生安装：一条命令装完，`braid` 命令在新终端里直接可用。

---

## 1. 改动前的现状与流程

048 交付了本地 wheel 与 sdist，用户要安装得依次做四件事：进到产物目录、建虚拟环境、用 `pip install --find-links dist/` 装顶层包、确认 `braid` 命令位置。每一步都能出错，尤其是漏掉 `--find-links` 会让 pip 去 PyPI 找 `braid-ai` 这类内部包而失败。用户因此提出安装过于繁琐。

入口本身早就完整：`braid = "braid_coding_agent.cli:main"` 与 `--version` 都在，缺的是把「找 uv、找产物、装包、配 PATH、验证」这串动作收成一步。

## 2. 对比来源

查询日期 2026-11-16，来源为 Claude Code 官方安装页面（重定向后的 `https://code.claude.com/docs/en/setup`）。CSDN 等站点在检索里给出的「37KB Rust 核心」「动态编译调度器」等描述与官方页面不符，没有采用。

| 产品 | 官方做法 | 本切片取值 |
|---|---|---|
| Claude Code | `curl -fsSL https://claude.ai/install.sh \| bash` 一行安装；macOS/Linux 的启动器在 `~/.local/bin/claude`，符号链接指向 `~/.local/share/claude/versions/`；PATH 不含该目录时按文档修复 | `~/.local/bin` 同为启动器目录；用 `uv tool update-shell` 写 PATH 配置 |
| Claude Code | 原生安装带后台自动更新，`claude update` 手动更新，`claude doctor` 检查安装 | 用 `uv tool install --reinstall --force` 支持重复执行即升级；卸载用 `uv tool uninstall` |
| Claude Code | 另有 Homebrew、WinGet、npm 三种安装方式，npm 包运行时不依赖 Node | 当前只做本地产物与 uv 索引两条路径；Windows 用等价的 uv 命令 |

两者最关键的同构点：安装器把启动器放进 `~/.local/bin`，用户体验到的「一键」来自启动器自动进 PATH。Braid 用 `uv tool install` 拿到同样的启动器，不必自己写二进制安装逻辑。

## 3. Python 文件映射与新增脚本

新增：

| 文件 | 职责 |
|---|---|
| `install.sh` | 一键安装脚本：定位 uv → 判定本地产物或索引 → `uv tool install` → `uv tool update-shell` → 打印版本 |
| `docs/learning/049-one-command-install.md` | 本记录 |

修改：

| 文件 | 改动 |
|---|---|
| `Makefile` | 增加 `install`（依赖 `dist`）与 `uninstall` 目标，加入 `.PHONY` |
| `docs/user_docs/installation.md` | 新增「一键安装」主节，原手动方式降为备选，补充 PATH、离线、故障排查条目 |
| `docs/user_docs/usage.md` | 开头指向一键安装 |

没有改 Python 源码。一键安装是分发层的封装，`braid` 的入口、命令解析与运行逻辑保持原样。

几处设计取舍值得写清。

**用 uv tool，不用自建安装器。** `uv tool install` 一次完成环境隔离、依赖解析、启动器生成，并把 `braid` 放进 `~/.local/bin`。这与 Claude Code 原生安装器的产物同形，省掉自己维护版本目录与符号链接。`--reinstall --force` 让同一条命令既能首次安装也能升级，对齐 `claude update` 的重复执行语义。实测只加 `--force` 时，同名同版本会命中缓存而复用旧代码；构建出新 wheel 后必须加 `--reinstall` 才会真正替换已装包。

**本地产物与公网索引共用一段脚本。** 脚本先找同目录的 `dist/`，有 `braid_coding_agent-*.whl` 就带 `--find-links` 安装；没有就从默认索引装。当前产物没上公网，走前一条；发布到 PyPI 后，从公网 `curl` 下来的脚本落在没有 `dist/` 的目录，自动走后一条，脚本本身不用改。

**不擅自改用户的 shell 配置，交给 uv。** `uv tool update-shell` 是 uv 官方的 PATH 写入命令，脚本在它失败时打印手动配置提示。当前会话不刷新 PATH 属于这类安装器的共同行为，脚本明确提示重开终端。

**第三方依赖默认联网。** 内部四个包从 `dist/` 解析，第三方包（`httpx`、`keyring` 等）走 PyPI 或 uv 缓存。实测里缓存中的 `wcwidth` 0.9.3 被索引里的 0.9.4 替换，说明一键安装默认取最新第三方版本。完全离线的机器仍走 048 的 `--offline` 路径。

## 4. 如何验证

所有命令在仓库根目录执行，uv 在 `~/.local/bin/uv`。

脚本语法与权限：

```bash
bash -n install.sh
chmod +x install.sh
```

两项均无报错，`install.sh` 权限为 `-rwxr-xr-x`。

端到端实测在隔离的 tool 与 bin 目录里跑，避免污染本机环境：

```bash
export PATH="$HOME/.local/bin:$PATH"
TMP="$(mktemp -d /Users/roy/Workspace/ppi-tmp/install-e2e-XXXXXX)"
export UV_TOOL_DIR="$TMP/tools" UV_TOOL_BIN_DIR="$TMP/bin"
./install.sh
```

输出含 `Installed 1 executable: braid` 与 `安装完成`。随后逐项确认：

```bash
uv tool list                          # braid-coding-agent v0.1.0，下有 - braid
PATH="$TMP/bin:$PATH" braid --version # braid 0.1.0
printf '%s\n' '{"provider":{"seed":0,"chunk_size":[4,4]},"script":[{"text":"一键安装可用。","stop_reason":"stop"}]}' > "$TMP/reply.json"
PATH="$TMP/bin:$PATH" braid -p --model faux/faux-1 --script "$TMP/reply.json" --no-session "你好"
uv tool uninstall braid-coding-agent  # Uninstalled 1 executable: braid
```

faux 单发输出 `一键安装可用。`，卸载后 `braid --version` 报 `command not found`。全链路通过。

`make install` 与 `make uninstall` 是对同一脚本的封装，分别依赖 `dist` 和调用 `uv tool uninstall`。

## 5. 尚未覆盖的场景与已知限制

- 当前没有公网托管，`curl -fsSL <url>/install.sh | bash` 要等产物发布到 PyPI 或对象存储后才能用。脚本已预留无本地产物时走索引的分支。
- Windows 没有 `install.ps1`。Windows 用户用等价命令 `uv tool install --find-links dist/ braid-coding-agent`，再执行 `uv tool update-shell`。
- `uv tool install --reinstall --force` 每次重装都会解析依赖，第三方包可能升级；需要锁定全部依赖版本时走 048 的离线安装路径。
- 一键安装不验证 API Key 与沙箱后端，只验证 `braid` 命令可用。凭证与沙箱分别在使用指南的安装后步骤里处理。
- `claude doctor` 这样的安装自检命令尚未实现，当前用 `uv tool list` 与 `braid --version` 代替。
