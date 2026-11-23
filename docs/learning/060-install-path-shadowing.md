# PATH 上的旧 braid 遮住了新安装

> 日期：2026-11-22
> 触发：`feat/optimize-tui` 的 Rich TUI 已经合并，终端里敲 `braid` 仍是旧界面

## 1 现象

`feat/optimize-tui` 把全屏界面从 `braid_tui.Screen` 换成 Rich + prompt_toolkit，提交是 `efa3af1`（2026-11-21 20:54）。工作区源码里的 `modes/tui.py` 已经是新实现，`uv run braid --tui` 正常：边框、状态栏、固定输入行都在。

但用户在终端里敲 `braid`，看到的还是 11 月 20 日的旧界面。两个入口都打印 `braid 0.1.0`，版本号看不出差别。

## 2 根因

`~/.zshenv` 里被写进了三条临时目录：

```text
export PATH="/Users/roy/Workspace/ppi-tmp/install-e2e-dqUPs6/bin:$PATH"
export PATH="/Users/roy/Workspace/ppi-tmp/install-reinstall-dbSmOW/bin:$PATH"
export PATH="/Users/roy/Workspace/ppi-tmp/live-install-aw4Muu/bin:$PATH"
```

它们都是安装验证留下的。`install.sh` 在装完之后无条件执行 `uv tool update-shell`，而验证时用 `UV_TOOL_DIR` / `UV_TOOL_BIN_DIR` 把工具装进临时目录。`uv tool update-shell` 只读当前的 bin 目录，不判断它是不是临时的，就把这个目录写进了 `~/.zshenv`。

三条 `export` 依次前插，最后写入的 `live-install-aw4Muu` 排在 `PATH` 最前面。它是 11 月 20 日 15:23 的构建，比 `efa3af1` 早一天，因此 `modes/tui.py` 还是 `braid_tui` 版本。真正的安装 `~/.local/bin/braid` 排在它后面，一直没被调用。

`braid doctor` 的「入口」只检查 `shutil.which("braid")` 有没有值，不检查找到的是不是当前这份安装，所以这个问题在自检里显示为 `ok`。

## 3 修复

### 3.1 安装脚本不再写临时目录

`install.sh` 判断 `UV_TOOL_BIN_DIR` 或 `UV_TOOL_DIR` 是否设置。设置了就按隔离安装处理：跳过 `uv tool update-shell`，只打印入口路径。装完还会比较 `command -v braid` 与 `$BIN_DIR/braid`，不同就打印两个路径，说明旧安装会遮住新版本。

入口路径改用 `uv tool dir --bin` 取，不再假定是 `~/.local/bin`；验证版本也直接调用 `$BIN_DIR/braid`，避免拿到 `PATH` 上那个旧命令的输出。

### 3.2 自检识别影子安装

`doctor.check_entry` 增加一步：已安装包运行时，把 `PATH` 上找到的 `braid` 与当前解释器同目录的启动器做 `realpath` 比较。不一致就报 `warn`，detail 里同时给出两个路径，hint 指向 shell 配置。源码可编辑安装不做这个比较：`uv run` 与工具安装本来就可能同时存在。

### 3.3 清掉已经写坏的本机配置

`~/.zshenv` 只保留 `~/.local/bin` 一条，备份在 `~/.zshenv.bak-20261122-1930`。三条临时目录本身没有删，它们不再出现在 `PATH` 上。

## 4 验证

在伪终端里分别跑两个入口，喂 `/quit`：

```bash
printf '/quit\r' | env NO_COLOR=1 script -q /dev/null ~/.local/bin/braid --tui ...
# 输出含 ╭─ braid ─...、状态栏 faux/faux-1 与底部输入行

printf '/quit\r' | env NO_COLOR=1 script -q /dev/null \
  /Users/roy/Workspace/ppi-tmp/live-install-aw4Muu/bin/braid --tui ...
# 旧构建，界面里没有 Rich 卡片
```

隔离安装的行为：

```bash
T=$(mktemp -d /Users/roy/Workspace/ppi-tmp/install-guard-XXXXXX)
env HOME="$T/home" UV_TOOL_DIR="$T/tools" UV_TOOL_BIN_DIR="$T/bin" ./install.sh
# 隔离安装：跳过 shell 配置，入口在 …/bin/braid
# 安装完成：braid 0.1.0
# 注意：PATH 上的 braid 是 …/live-install-aw4Muu/bin/braid，不是刚安装的 …
test -f "$T/home/.zshenv" || echo "未创建 .zshenv"
```

常规安装（临时 `HOME`，不设 `UV_TOOL_*`）仍然写出 `~/.zshenv`，其中是临时 `HOME` 下的 `~/.local/bin`。

清理后的干净环境：

```bash
env -i HOME="$HOME" TERM=xterm /bin/zsh -c 'command -v braid'
# /Users/roy/.local/bin/braid
```

自检的两个方向：

```text
[ok] 入口：/Users/roy/.local/bin/braid
[warn] 入口：PATH 上的 braid 不是当前安装：…/live-install-aw4Muu/bin/braid（当前安装的入口是 …/tools/braid-coding-agent/bin/braid）
```

## 5 边界

- 版本号仍然是 `0.1.0`，构建之间没有可比较的标识。判断「跑的是不是这份代码」只能看入口路径，不能看 `--version`。
- 手动改 `PATH`、把产物目录加进 shell 配置，仍然能造出影子安装。`doctor` 会报出来，但不会替用户改 `PATH`。
- 安装脚本只跳过自己写 shell 配置这一步；`uv` 自己在安装时打印的 `not on your PATH` 提示还在，不影响退出码。
