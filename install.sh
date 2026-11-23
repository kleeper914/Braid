#!/usr/bin/env bash
# 一键安装 braid 命令行工具，安装体验与 Claude Code 的原生安装相同。
# 用法：./install.sh                使用脚本同目录的 dist/ 产物
#       ./install.sh <dist目录>      指定产物目录
#       curl -fsSL <url>/install.sh | bash   发布到公网后直接安装
set -euo pipefail

# 找 uv：优先 PATH，其次 ~/.local/bin/uv；都没有就给出官方安装命令后退出
find_uv() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return 0
  fi
  if [ -x "$HOME/.local/bin/uv" ]; then
    echo "$HOME/.local/bin/uv"
    return 0
  fi
  echo "未找到 uv。先安装 uv，再重新运行本脚本：" >&2
  echo "  curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
  return 1
}

UV="$(find_uv)"

# 脚本同目录作为默认的产物位置；从 stdin 执行时脚本目录是当前目录
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DIST_DIR="${1:-$SCRIPT_DIR/dist}"

# --reinstall 强制展开已装的同名同版本包：只加 --force 时 uv 会复用旧代码，
# 修复后的新 wheel 装不进去（同名同版本缓存命中）。
ARGS=(tool install --reinstall --force)
if [ -d "$DIST_DIR" ] && ls "$DIST_DIR"/braid_coding_agent-*.whl >/dev/null 2>&1; then
  # 本地产物：内部四个包从 dist/ 解析，第三方依赖走索引或 uv 缓存
  ARGS+=(--find-links "$DIST_DIR")
  echo "从本地产物安装：$DIST_DIR"
elif [ -d "$DIST_DIR" ]; then
  echo "$DIST_DIR 里没有 braid 的 wheel，请先运行 make dist" >&2
  exit 1
else
  # 没有本地产物：从已发布的索引安装（发布到 PyPI 之后的路径）
  echo "未发现本地产物，从默认索引安装"
fi
ARGS+=(braid-coding-agent)

"$UV" "${ARGS[@]}"

# 安装目录。隔离安装时 `uv` 用的是 UV_TOOL_BIN_DIR，不能假定 ~/.local/bin。
BIN_DIR="$("$UV" tool dir --bin 2>/dev/null || true)"
if [ -z "$BIN_DIR" ]; then
  # 旧版 uv 没有 `tool dir --bin`：退回 uv 的默认启动器目录。
  BIN_DIR="$HOME/.local/bin"
fi

# 把安装目录写进 shell 配置，让新终端直接识别 braid。
# 隔离安装（UV_TOOL_BIN_DIR / UV_TOOL_DIR 指向临时目录）必须跳过：`uv tool
# update-shell` 不看这两个变量是不是临时的，会把它们写进 ~/.zshenv。临时目录
# 留下一个永久 PATH 条目，轻则指向不存在的目录，重则遮住真正的安装，让旧版本
# 一直生效。
if [ -n "${UV_TOOL_BIN_DIR:-}" ] || [ -n "${UV_TOOL_DIR:-}" ]; then
  echo "隔离安装：跳过 shell 配置，入口在 $BIN_DIR/braid"
elif ! "$UV" tool update-shell >/dev/null 2>&1; then
  echo "无法自动配置 PATH，请把 $BIN_DIR 加入 PATH 后重开终端" >&2
fi

echo ""
if [ -x "$BIN_DIR/braid" ]; then
  echo "安装完成："
  "$BIN_DIR/braid" --version
else
  echo "安装完成。当前会话尚未刷新 PATH，请重开终端后运行："
  echo "  braid --version"
fi

# PATH 上已经有别的 braid 时明确指出来：它可能是一个临时安装或旧版本，
# 继续用 `braid` 得到的不是刚装好的这份代码。
FOUND="$(command -v braid 2>/dev/null || true)"
if [ -n "$FOUND" ] && [ "$FOUND" != "$BIN_DIR/braid" ]; then
  echo ""
  echo "注意：PATH 上的 braid 是 ${FOUND}，不是刚安装的 ${BIN_DIR}/braid。"
  echo "      旧安装会遮住新版本；调整 PATH 顺序，或运行 braid doctor 查看。"
fi
echo ""
echo "卸载命令：uv tool uninstall braid-coding-agent"
