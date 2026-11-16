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

命令在 macOS、Linux 与 Windows 的终端里都能运行，差别只在虚拟环境里可执行文件的路径：

| 平台 | 虚拟环境的 braid 路径 |
|---|---|
| macOS / Linux | `.venv/bin/braid` |
| Windows | `.venv\Scripts\braid.exe` |

Windows 上建议使用 PowerShell，把上面的 `source .venv/bin/activate` 换成 `.venv\Scripts\Activate.ps1`。Python 版本要求是同一个 3.12，安装命令里把路径分隔符换成平台对应的写法。

沙箱功能依赖操作系统工具：macOS 用 `sandbox-exec`，Linux 用 `bubblewrap`。两者都不存在时，`--sandbox workspace-write` 会拒绝启动并给出安装说明。只做对话、不开沙箱不需要这些工具。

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
| 脚本提示「未找到 uv」 | 机器上没有 uv | 按提示运行 `curl -LsSf https://astral.sh/uv/install.sh \| sh`，再重跑脚本 |
| 脚本提示「没有 braid 的 wheel」 | `dist/` 为空或脚本不在产物目录 | 先 `make dist`，或用 `./install.sh <dist目录>` 指定位置 |
| pip 报 `Could not find a version that satisfies the requirement braid-ai` | 漏了 `--find-links dist/`，或 `dist/` 里缺内部包 wheel | 重新构建，带上完整五个 wheel 安装 |
| `braid --version` 无输出 | 安装到了别的 Python 环境 | 用安装时同一个解释器的绝对路径运行 |
| 提示 Python 版本过低 | 系统 Python 低于 3.12 | 用 `uv python install 3.12` 准备解释器后重建虚拟环境 |
| `--sandbox workspace-write` 拒绝启动 | 系统没有沙箱后端 | 按提示安装 `sandbox-exec` 或 `bubblewrap`，或先用默认 `off` |
| faux 模型报需要 `--script` | 没有给响应脚本 | 按上面的验证一节准备 `reply.json`；真实端点改用 `--model <provider>/<模型>` |
