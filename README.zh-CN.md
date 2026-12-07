# Braid

[English](./README.md)

Braid 是一个使用 Python 编写的 Agent Harness，参考了 [pi](https://github.com/earendil-works/pi) 的架构设计。

Braid 提供 Agent 运行、模型调用、工具执行、会话管理和终端交互等基础能力，并支持通过 Python API、命令行、JSON 事件流、stdin/stdout RPC 和 HTTP 服务使用。

## 功能

- **模型接入**：支持 OpenAI 兼容接口和 Anthropic 模型适配，处理流式响应与工具调用。
- **Agent 运行时**：负责模型交互、工具执行、回合状态管理和任务取消。
- **会话管理**：支持会话树、会话持久化和上下文压缩。
- **工具与扩展**：支持内置工具、MCP 服务和生命周期钩子。
- **交互方式**：提供 CLI、终端 UI、Python API、JSON 事件输出、stdin/stdout RPC 和 HTTP 服务。
- **执行控制**：提供工具权限配置和沙箱执行能力。

## 安装

### macOS / Linux

使用以下命令安装最新版本：

```
curl -fsSL https://github.com/kleeper914/braid/releases/latest/download/install.sh | bash
```

安装指定版本：

```
curl -fsSL https://github.com/kleeper914/braid/releases/latest/download/install.sh | BRAID_VERSION=0.1.1 bash
```

### Windows

使用 PowerShell 安装：

```
irm https://github.com/kleeper914/braid/releases/latest/download/install.ps1 | iex
```

安装指定版本：

```
$env:BRAID_VERSION = "0.1.1"
irm https://github.com/kleeper914/braid/releases/latest/download/install.ps1 | iex
```

原生沙箱目前支持 macOS 和 Linux。Windows 可以安装并使用命令行，但沙箱内的工具执行需要通过 WSL 2 完成。

### 初始化与认证

初始化全局配置目录：

```
braid setup
```

配置模型凭证并检查安装状态：

```
braid auth login deepseek
braid doctor
```

启动交互终端：

```
braid
```

`braid auth login` 可以将凭证保存到系统钥匙串。也可以通过 `DEEPSEEK_API_KEY`、`OPENAI_API_KEY` 等环境变量提供密钥。

`braid doctor` 会检查本地安装和凭证配置，并报告凭证来源，不会发出网络请求。

### 卸载

删除通过 `uv tool` 安装的命令和全局数据目录：

```
braid uninstall
```

命令会先打印工具与数据目录，再询问确认。执行顺序是先卸载 `uv tool` 安装，再删除 `~/.braid/`。工具卸载失败时，数据目录保持原样。

使用 `--keep-data` 可以只删除命令并保留 `~/.braid/`。脚本中使用 `--yes` 跳过确认。设置 `BRAID_AGENT_DIR` 后，命令会显示并删除该路径。

`braid uninstall` 不会删除系统钥匙串中的凭证。需要一并清理时，先运行 `braid auth logout <provider>`。在源码目录中运行时，命令保留源码目录，只删除全局数据目录。

## 使用

Braid 支持交互式和非交互式调用。

### 命令行

```
# 启动交互式终端
braid

# 直接发送任务
braid "解释会话持久化的设计"

# 非交互模式
braid -p "汇总失败的测试"

# JSON 事件输出
braid --mode json "列出可用工具"

# 启动 HTTP 服务
braid serve --port 4096 --token local-dev
```

`local-dev` 仅用于本地开发示例。实际部署服务时应使用安全的访问凭证，并根据部署环境配置网络访问权限。

### 使用 faux Provider 调试

Braid 内置 faux Provider，可以在不连接真实模型服务的情况下测试 Agent 执行流程。以下命令需要在源码仓库根目录执行：

```
uv run braid -p --model faux/faux-1 \
  --script fixtures/scripts/hello.json \
  --no-session "你好"
```

## 配置

Braid 使用 JSON 管理全局和项目级配置。

| 配置文件                      | 作用               |
| ----------------------------- | ------------------ |
| `~/.braid/settings.json`      | 全局配置           |
| `<项目>/.braid/settings.json` | 项目级配置         |
| `mcp.json`                    | MCP 服务器定义     |
| `~/.braid/permissions.json`   | 全局权限规则       |
| `<项目>/.braid/permissions.json` | 项目权限规则    |

全局配置适用于所有项目，项目配置用于覆盖当前项目所需的配置项。

### 权限规则

两份 `permissions.json` 都使用三张字符串数组，规则语法与 Claude Code 一致：

```json
{
  "version": 1,
  "allow": ["Read", "Bash(git status *)"],
  "ask": ["Bash(git push *)", "WebFetch"],
  "deny": ["Read(./.env)", "Bash(rm -rf *)"]
}
```

`braid setup` 会在全局文件里写入默认规则。在 REPL 或 TUI 中使用 `/permission-rules` 查看规则、添加规则、删除规则，或在 `allow`、`ask`、`deny` 三类之间移动规则。固定优先级是 `deny > ask > allow`，更具体的 `allow` 规则不能覆盖更宽泛的 `deny` 或 `ask` 规则。

### 自定义 Provider

以下示例添加一个 OpenAI 兼容的 Provider 和模型：

```
{
  "providers": {
    "gateway": {
      "base_url": "https://gateway.example.com/v1",
      "env_key": "GATEWAY_API_KEY"
    }
  },
  "models": {
    "gateway/chat": {
      "context_window": 128000,
      "max_tokens": 16384
    }
  }
}
```

将上述内容写入全局或项目级 `settings.json`，并设置对应的环境变量：

```
export GATEWAY_API_KEY="your-api-key"
```

### 配置加载规则

配置按照以下顺序合并，后面的配置覆盖前面的配置：

1. 内置默认值
2. 全局 `~/.braid/settings.json`
3. 项目级 `.braid/settings.json`
4. 通过 `--config` 指定的额外 JSON 配置文件
5. 环境变量
6. 命令行参数

配置文件中的 JSON 格式错误或配置项取值不合法时，Braid 会在错误信息中指出文件路径和字段路径。

旧版本使用的 `config.toml` 不再支持，需要将原有配置迁移至 `settings.json`。全局目录中存在旧配置文件时，`braid setup` 会停止并提示迁移。

### API Key 与安全

凭证按以下优先级解析：

1. 请求参数
2. 环境变量
3. 系统钥匙串
4. `settings.json` 中的静态 API Key

全局 `settings.json` 允许配置远端 Provider 的静态 `api_key`。项目配置可能被提交到代码仓库，因此其中的静态 API Key 仅允许用于 `127.0.0.1`、`localhost` 和 `::1`。

远端服务建议使用环境变量或系统钥匙串保存密钥，不要将真实 API Key 提交到代码仓库。

Braid 的产品命令行不提供 `--api-key` 参数，避免密钥出现在进程列表或 Shell 历史记录中。需要写入密钥时，使用 `braid auth login <provider>` 或环境变量。

### 全局目录

`braid setup` 会创建以下全局目录和配置文件：

| 路径                     | 用途                             |
| ------------------------ | -------------------------------- |
| `~/.braid/settings.json` | 全局 JSON 配置                   |
| `~/.braid/permissions.json` | 全局权限规则                  |
| `~/.braid/agents/`       | 全局子代理定义                   |
| `~/.braid/sessions/`     | 会话文件，按工作目录分组存放     |
| `~/.braid/skills/`       | 全局技能，每个技能使用一个子目录 |

`braid setup` 可以重复执行。已有的 `settings.json` 会保持原样，已有目录不会被移动或清空。

如需使用其他全局目录，可以设置 `BRAID_AGENT_DIR`。

### 项目规则文件

Braid 会加载以下位置的规则文件：

- `~/.braid/AGENTS.md`
- 从当前工作目录开始，向上到文件系统根目录的每级目录中的 `AGENTS.md` 或 `CLAUDE.md` 等候选文件
- `settings.json` 的 `instructions` 字段中列出的额外指令文件

同一目录存在多个候选文件时，只读取优先级最高的一份。

调试时可以使用 `--no-context-files` 跳过规则文件加载，也可以通过 `--append-system-prompt` 追加临时指令。

## 项目结构

Braid 使用 uv workspace 管理六个 Python 包：

| 包                   | Python 模块          | 职责                                                         |
| -------------------- | -------------------- | ------------------------------------------------------------ |
| `braid-ai`           | `braid_ai`           | 模型接口、消息类型、流式事件和 Provider 适配                 |
| `braid-agent`        | `braid_agent`        | Agent 循环、回合状态、工具执行与任务取消                     |
| `braid-coding-agent` | `braid_coding_agent` | 命令行、会话管理、编码工具、配置、权限、扩展和服务接口       |
| `braid-durable`      | `braid_durable`      | 记忆提取、候选管理、整合提案、审批与来源追踪                 |
| `braid-mcp`          | `braid_mcp`          | MCP 客户端，支持 stdio、Streamable HTTP、HTTP+SSE 和 WebSocket |
| `braid-tui`          | `braid_tui`          | 终端差分渲染、ANSI 宽度计算和光标定位                        |

包之间的依赖关系：

```mermaid
graph TD
    AI["braid-ai"]
    AGENT["braid-agent"]
    CODING["braid-coding-agent"]
    DURABLE["braid-durable"]
    MCP["braid-mcp"]
    TUI["braid-tui"]

    AGENT --> AI
    CODING --> AI
    CODING --> AGENT
    CODING --> MCP
    CODING --> TUI
    CODING -. 可选 .-> DURABLE
    MCP --> AI
```

`braid-durable` 只使用标准库；`braid-coding-agent` 通过可选依赖加载它。
`braid-mcp` 在 workspace 内只依赖 `braid-ai`，`braid-tui` 不依赖其他 workspace 包。

## 开发

### 环境准备

源码开发使用 Python 3.12 和 [uv](https://docs.astral.sh/uv/)。

克隆仓库后，在项目根目录执行：

```
uv sync
uv run braid setup
uv run braid doctor
```

`uv sync` 会以可编辑模式安装六个 workspace 包，同时安装 Ruff、Pyright 和 pytest 等开发工具。

临时文件放在 `tmp/`，验证过程中产生的中间文件放在 `.scratch/`。

也可以直接通过 uv 运行当前源码，无需单独安装命令行工具：

```
uv run braid
uv run braid "解释会话持久化的设计"
uv run braid -p "汇总失败的测试"
uv run braid --mode json "列出可用工具"
uv run braid serve --port 4096 --token local-dev
```

### 代码检查与测试

运行完整检查：

```
make verify
```

提交阶段的检查按平台拆分：

```
make fast-check
make platform-check
```

`make fast-check` 在 Linux 上执行 Ruff、格式检查、Pyright、单元与核心逻辑测试和沙箱测试套件。`make platform-check` 在 macOS 上执行 Seatbelt 测试套件。

测试按执行成本分层：

| 命令                      | 范围                                         |
| ------------------------- | -------------------------------------------- |
| `make test-fast`          | 单元测试与核心逻辑测试                       |
| `make test-integration`   | 多模块组合、MCP 生命周期与 CLI 集成          |
| `make test-slow`          | 构建产物、安装脚本与伪终端测试               |
| `make test-sandbox-linux` | Linux 沙箱测试                               |
| `make test-sandbox-macos` | Seatbelt profile 与执行边界                  |

所有测试目标通过 pytest-xdist 运行，分发方式为 `--dist loadfile`。需要调整并行进程数时设置 `PYTEST_WORKERS`。

静态检查也可以分别执行：

```
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run pytest -q
```

带有 `network` 标记的测试默认不参与普通测试流程。需要访问真实服务时，可以单独执行：

```
uv run --env-file .env pytest tests/test_mcp_live.py -m network -q -s
```

真实端点测试需要配置对应 Provider 的凭证。不要将 API Key 或个人数据写入测试文件。

分支推送和 pull request 由 `.github/workflows/ci.yml` 处理：Ubuntu 执行 `make fast-check`，macOS 执行 `make platform-check`。`.github/workflows/full-tests.yml` 每天 18:00 UTC 和手动触发时在 Ubuntu 与 macOS 执行 `make verify`。发布标签在发布前复用这套全量工作流。

### 构建与发布

构建和检查发行包：

```
make dist
make smoke
make release
make checksums
```

相关命令的用途：

| 命令                            | 作用                                                         |
| ------------------------------- | ------------------------------------------------------------ |
| `make dist`                     | 为六个包生成 wheel 和源码归档                                |
| `make smoke`                    | 在干净环境中离线安装六个 wheel，并测试初始化和 faux 单发流程 |
| `make release`                  | 执行完整验证、干净环境安装检查、版本检查并生成校验文件       |
| `make checksums`                | 生成发行文件的 SHA256 校验文件                               |
| `make release-check TAG=v0.1.1` | 检查 Git 标签与六个包的版本是否一致                          |

在源码仓库根目录执行 `make install`，可以构建六个包并将本地发行文件安装到独立的 uv 工具环境。该命令还会按需更新 Shell 的 `PATH`，最后执行 `braid setup`。

### GitHub Release

推送符合 `v*` 格式的 Git 标签会触发 `.github/workflows/release.yml`。

发布流程会将六个包发布到 PyPI，并在 GitHub Release 中提供以下文件：

- 六个 Python 包的 wheel
- 六个包的源码归档
- macOS/Linux 安装脚本
- Windows PowerShell 安装脚本
- `SHA256SUMS` 校验文件

安装脚本从对应的 GitHub Release 下载发行文件并校验文件完整性。

首次发布前，需要配置 PyPI Trusted Publishing 和 GitHub Actions 中的 `pypi` environment。
