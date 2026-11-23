# Braid 安装指南

Braid 是一个命令行程序。安装后在终端运行 `braid`，可以进入交互会话，也可以用 `-p` 单发执行任务。这份文档讲怎么把打包产物装到机器上，以及装完怎么确认可用。命令用法见[使用指南](./usage.md)。

## 前置条件

| 项目 | 要求 |
|---|---|
| Python | 3.12 或更新版本 |
| 包索引 | 安装第三方依赖需要访问 PyPI；用 `--offline` 从本地缓存安装时不需要 |
| 磁盘 | 五个 wheel 与五个 sdist 合计约几兆字节 |

本机 Python 版本用这条命令确认：

```bash
python3 --version
```

输出以 `Python 3.12` 开头即可。缺少合适版本时，先用 [uv](https://docs.astral.sh/uv/) 准备解释器：

```bash
uv python install 3.12
```

## 一键安装

在仓库根目录，一条命令完成构建、安装和验证：

```bash
export PATH="$HOME/.local/bin:$PATH"   # uv 不在默认 PATH 的机器上先加这一行
make install
```

`make install` 先运行 `make dist` 生成产物，再调用 `./install.sh`。脚本做的事和 Claude Code 的原生安装一样：找到 `uv`（没有就提示安装命令）、从 `dist/` 安装 `braid-coding-agent`、把启动器放进 `~/.local/bin`、更新 `PATH` 配置、打印版本确认。安装完在**新开的终端**里就能直接用：

```bash
braid --version          # braid 0.1.0
braid -p "你好"           # 配好密钥后发一条真实请求
```

如果当前终端一时找不到 `braid`，重开终端即可；脚本已经把 `~/.local/bin` 写进 shell 配置，新终端会读到。这条路径把包装进 uv 管理的隔离环境，不碰系统 Python，也不需要手动建虚拟环境。

把 `UV_TOOL_DIR` 或 `UV_TOOL_BIN_DIR` 指到临时目录时，脚本会跳过 shell 配置，只打印入口路径。临时目录不该留在 `~/.zshenv` 里：目录清掉后那条 `PATH` 就永久失效，目录留着则会遮住真正的安装，让 `braid` 一直跑旧代码。需要在这个环境里用 `braid`，把脚本打印的目录临时加进 `PATH`。

拿到的是产物目录（含 `install.sh` 与 `dist/`）而非整个仓库时，直接运行脚本：

```bash
./install.sh
```

脚本同目录下要有 `dist/`。产物还没发布到公网，所以现在必须用本地产物；发布到 PyPI 之后，`uv tool install braid-coding-agent` 一条命令就能从索引安装，脚本在没有本地产物时也会自动走这条路。

卸载：

```bash
uv tool uninstall braid-coding-agent
```

下面几节是手动安装方式，适合要自定义虚拟环境位置、离线安装或做二次分发的场景。日常使用一键安装即可。

## 获取产物

项目根目录运行 `make dist`，产物写入 `dist/`：

```bash
export PATH="$HOME/.local/bin:$PATH"   # uv 不在默认 PATH 的机器上先加这一行
make dist
```

`dist/` 里有十个文件，每个成员包各一个 wheel 与一个 sdist：

```text
braid_ai-0.1.0-py3-none-any.whl
braid_agent-0.1.0-py3-none-any.whl
braid_coding_agent-0.1.0-py3-none-any.whl
braid_mcp-0.1.0-py3-none-any.whl
braid_tui-0.1.0-py3-none-any.whl
braid_ai-0.1.0.tar.gz
braid_agent-0.1.0.tar.gz
braid_coding_agent-0.1.0.tar.gz
braid_mcp-0.1.0.tar.gz
braid_tui-0.1.0.tar.gz
```

用户实际要装的是顶层包 `braid-coding-agent`，其余四个是它的内部依赖。分发产物时要把五个 wheel 一起带上，原因见下面的「依赖如何解析」。

## 手动安装到虚拟环境

一键安装用的是 uv 隔离环境。要自己控制虚拟环境的位置时，按下面的步骤操作。手动建环境同样避免和系统 Python 的其它包冲突。

```bash
cd <产物所在目录>                      # 包含 dist/ 的那一层
python3 -m venv .venv
.venv/bin/python -m pip install --find-links dist/ "braid-coding-agent==0.1.0"
```

`--find-links dist/` 让 pip 在本目录里找 `braid-ai`、`braid-agent`、`braid-mcp` 这三个内部包。缺了它，pip 会去 PyPI 找同名包，结果可能是装错版本或找不到。第三方依赖（`httpx`、`keyring`、`prompt-toolkit` 等）照常从 PyPI 拉取。

安装完确认 `braid` 命令存在：

```bash
.venv/bin/braid --version
```

输出 `braid 0.1.0` 即安装成功。也可以把虚拟环境激活后直接敲 `braid`：

```bash
source .venv/bin/activate
braid --version
```

### 没有 PyPI 访问时

机器不能联网时，先用能联网的环境把第三方依赖准备好，再离线安装。开发仓库的 `make smoke` 演示了完整做法：

```bash
uv pip install --python .venv/bin/python --offline --find-links dist/ "braid-coding-agent==0.1.0"
```

`--offline` 要求第三方依赖已经在 uv 的本地缓存里。缓存为空时这条命令会失败并列出缺失的包，此时仍需先联网准备一次。

## 手动安装到全局

只在这台机器上使用、且能接受写入用户级包目录时，可以去掉虚拟环境：

```bash
python3 -m pip install --user --find-links dist/ "braid-coding-agent==0.1.0"
```

`--user` 把包安装到当前用户的目录。若系统提示 externally-managed 错误，改用上面的虚拟环境方式。全局安装后 `braid` 通常在 `~/.local/bin/`，需要把这个目录加进 `PATH`。

## 从源码安装（开发场景）

拿到仓库源码时，用 uv 一次安装好五个成员包与开发工具：

```bash
cd <仓库根目录>
export PATH="$HOME/.local/bin:$PATH"
uv sync
uv run braid --version
```

这种方式以可编辑模式安装，修改源码后立刻生效，适合开发和调试。产品使用者照前面打包产物的一节操作即可。

## 各平台说明

一条 `make install`（或 `./install.sh`）在 macOS 与 Linux 上完全一样。Windows 没有 bash，用同一组 `uv` 命令手动安装。三个平台的程序代码相同，差别只在启动器路径、PATH 配置方式与沙箱后端。

### macOS

系统自带的 `sandbox-exec` 就是沙箱后端，不需要额外安装。安装命令：

```bash
export PATH="$HOME/.local/bin:$PATH"
make install
```

启动器落在 `~/.local/bin/braid`。沙箱在虚拟化环境、MDM 策略或 App 沙箱里可能无法应用 profile（`braid doctor` 会写出原因），此时 `--sandbox workspace-write` 会拒绝启动，`network-only` 仍可用。

### Linux

先看发行版有没有 `bubblewrap`，没有就按发行版安装：

```bash
sudo apt install bubblewrap     # Debian / Ubuntu
sudo dnf install bubblewrap     # Fedora
sudo pacman -S bubblewrap       # Arch
```

然后与 macOS 一样安装：

```bash
export PATH="$HOME/.local/bin:$PATH"
make install
```

启动器同样在 `~/.local/bin/braid`。`bwrap` 需要允许非特权用户命名空间（`sysctl kernel.unprivileged_userns_clone=1`），部分发行版默认关闭它，`braid doctor` 会写出探测失败的原因。

### Windows

Windows 上跑同一组 `uv` 命令。先装 [uv](https://docs.astral.sh/uv/)，然后在仓库根目录：

```powershell
uv build --all --out-dir dist
uv tool install --reinstall --force --find-links dist braid-coding-agent
uv tool update-shell
```

启动器落在 `%USERPROFILE%\.local\bin\braid.exe`。`uv tool update-shell` 把该目录写进用户 PATH，**重开终端**后 `braid --version` 才可用。卸载同样是 `uv tool uninstall braid-coding-agent`。

仓库里的 `install.sh` 需要 POSIX shell：在 Git Bash 或 WSL 里可以运行它，但 WSL 里装的是 Linux 版本，与 Windows 原生终端里的 `braid` 是两套安装。

沙箱要求 WSL2：Windows 原生沙箱尚未实现，`--sandbox workspace-write` 会拒绝启动并给出 WSL 的提示。只做对话与文件编辑不需要沙箱。

## 安装后自检

装完先跑一次自检，它会说清楚这台机器上什么能用、什么还差一步：

```bash
braid doctor
```

输出逐项给结论：`ok` 正常，`warn` 建议处理，`fail` 现在用不起来。

```text
braid 0.1.0（darwin，Python 3.12.13，/Users/roy/.local/bin/python3.12）

[ok]   安装方式：已安装包（/Users/roy/.local/share/uv/tools/braid-coding-agent/lib/python3.12/site-packages）
[ok]   Python：3.12.13（/Users/roy/.local/bin/python3.12）
[ok]   入口：/Users/roy/.local/bin/braid
[ok]   全局配置：/Users/roy/.braid/config.toml（版本 1）
[info] 项目配置：/repo/.braid/config.toml 不存在（使用内置默认值）
[ok]   凭证：deepseek：环境变量 DEEPSEEK_API_KEY
[warn] 凭证：openai：未配置：环境变量 OPENAI_API_KEY 为空；运行 braid auth login openai 写入系统钥匙串
[info] 默认模型：未设置 default_model（按凭证推断一家可用端点）
[info] 沙箱：后端不可用（sandbox-exec 探测失败：…）；当前 mode = off，不依赖沙箱
[info] MCP：没有配置 MCP 服务器（mcp.json 不存在或为空）
[ok]   会话目录：/Users/roy/.braid/sessions/--repo--
[ok]   终端：交互终端，120 列（TUI 可用）

检查完成：7 项通过，1 项建议处理，0 项必须处理
```

退出码只有两种：全部必须项通过是 `0`，有必须处理的问题是 `1`。脚本里要机器可读的结果加 `--json`。自检不联网、不发模型请求。

## 升级

```bash
braid upgrade --check        # 只查：当前版本与索引里的最新版本
braid upgrade                # 有新版时询问，回车确认后安装
braid upgrade --yes          # 不询问，直接装（脚本用）
braid upgrade --dist dist/   # 从本地产物重装，不查索引
```

`--check` 读包索引的 JSON API（默认 `https://pypi.org/pypi`，`--index` 可以换），按 PEP 440 比较版本，同时核对该版本要求的 Python 与本机是否兼容。退出码 `10` 表示「有新版但没装」，`0` 表示已是最新，`1` 是检查失败。脚本据此区分"确实该升级"与"查不到"。

升级动作是 `uv tool install --reinstall --force`。在源码树里用 `uv run braid` 的用户会被拒绝执行：那条命令装的是另一份代码，正在运行的这份不会变，`git pull` 加 `uv sync` 才是升级方式。安装完成后打印的新版本号来自 `uv tool` 的启动器，确认装上去的就是这个版本。

## 配置文件与迁移

```bash
braid config path             # 程序会读哪些配置文件，各自的版本
braid config init             # 写一份带注释的默认模板到 ~/.braid/config.toml
braid config migrate          # 把旧版本配置与旧目录迁到当前版本
braid config migrate --check  # 只报告要做什么，不写任何文件
```

`config.toml` 顶部的 `config_version` 是文件格式版本，与程序版本无关。缺少这个键的文件按版本 0 处理，读取时就地迁移到当前版本，磁盘上的文件保持原样；`braid doctor` 与 `braid config path` 会标出哪一份待迁移。写回保留原有注释与字段顺序，旁边留一份 `.bak`。

早期版本的全局目录是 `~/.braid/agent/`，现在直接是 `~/.braid/`。`braid config migrate` 会把旧目录里的条目逐个搬上来；新位置已有同名文件时整体停下，列出冲突的两条路径，不做部分迁移，也不覆盖任何一份。搬完旧目录本身保留，确认无误后可以手动删除。

## 依赖如何解析

五个成员包同版本、同批构建。内部依赖在 `pyproject.toml` 里声明为 `>=0.1.0,<0.2`，wheel 的 METADATA 里带着这个区间约束。安装顶层包时，pip 或 uv 按约束在 `dist/` 里找到另外三个内部包。`braid-tui` 是独立库，不在这个依赖链上，随产物一起分发是为了给后续发布留完整的一套。

四类内部包从本地 `dist/` 解析，第三方依赖（`httpx`、`keyring`、`prompt-toolkit` 等）默认从 PyPI 拉取。`make install` 和 `./install.sh` 走这条联网路径，需要能访问 PyPI；完全离线的机器按上面的「没有 PyPI 访问时」用 uv 缓存安装。

wheel 内容只包含包代码与 `dist-info`，自带 MIT 许可证，不含测试文件和缓存。

## 验证安装

脱离仓库、在一个空目录里跑一次 faux 单发，确认产物本身能工作。先准备一个响应脚本，存成 `reply.json`：

```json
{"provider":{"seed":0,"chunk_size":[4,4]},"script":[{"text":"安装验证通过。","stop_reason":"stop"}]}
```

然后运行：

```bash
<虚拟环境路径>/braid -p --model faux/faux-1 --script ./reply.json --no-session "你好"
```

输出 `安装验证通过。` 说明命令行入口、事件链路与 faux provider 都正常。这段验证不需要网络、不需要 API Key、不需要仓库里的任何文件。

要接真实模型，继续看[使用指南](./usage.md)的「配置凭证」一节。

## 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| 一键安装后 `braid: command not found` | 当前终端还没刷新 PATH | 重开终端；仍不行就运行 `uv tool update-shell` 或手动把 `~/.local/bin` 加进 PATH |
| `braid` 跑的不是刚装的版本（界面没变化、`--version` 还是旧构建） | PATH 上有另一个 braid，遮住了 `~/.local/bin/braid` | `braid doctor` 的「入口」会指出两个路径；把旧目录从 shell 配置里删掉，或卸载旧安装后重开终端 |
| 脚本提示「未找到 uv」 | 机器上没有 uv | 按提示运行 `curl -LsSf https://astral.sh/uv/install.sh \| sh`，再重跑脚本 |
| 脚本提示「没有 braid 的 wheel」 | `dist/` 为空或脚本不在产物目录 | 先 `make dist`，或用 `./install.sh <dist目录>` 指定位置 |
| pip 报 `Could not find a version that satisfies the requirement braid-ai` | 漏了 `--find-links dist/`，或 `dist/` 里缺内部包 wheel | 重新构建，带上完整五个 wheel 安装 |
| `braid --version` 无输出 | 安装到了别的 Python 环境 | 用安装时同一个解释器的绝对路径运行 |
| 提示 Python 版本过低 | 系统 Python 低于 3.12 | 用 `uv python install 3.12` 准备解释器后重建虚拟环境 |
| `--sandbox workspace-write` 拒绝启动 | 系统没有沙箱后端 | 按提示安装 `sandbox-exec` 或 `bubblewrap`，或先用默认 `off` |
| faux 模型报需要 `--script` | 没有给响应脚本 | 按上面的验证一节准备 `reply.json`；真实端点改用 `--model <provider>/<模型>` |
| `braid doctor` 报「没有任何可用的 provider 凭证」 | 环境变量与钥匙串里都没有 Key | 运行 `braid auth login <provider>`，或导出对应的环境变量；`braid models` 列出每个 provider 认哪个变量 |
| `braid upgrade` 报「索引里没有 braid-coding-agent」 | 产物还没有发布到包索引 | 用 `braid upgrade --dist <含 wheel 的目录>` 从本地产物重装 |
| `braid upgrade` 报「源码可编辑安装」 | 当前进程来自 `uv run` 或可编辑安装 | 在源码树里 `git pull` 后 `uv sync`；要装工具版本先 `uv tool uninstall braid-coding-agent` |
| `braid config migrate` 报同名冲突 | 旧目录 `~/.braid/agent/` 与新位置都有同名文件 | 按输出的两条路径确认保留哪一份，改名或删除后再运行 |
| `braid config path` 显示「版本 0，需要迁移」 | 配置里没有 `config_version`，读取时已就地迁移 | 运行 `braid config migrate` 写回磁盘（保留注释，另存 `.bak`） |
