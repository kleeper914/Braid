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

# 把安装目录写进 shell 配置，让新终端直接识别 braid
if ! "$UV" tool update-shell >/dev/null 2>&1; then
  echo "无法自动配置 PATH，请把 ~/.local/bin 加入 PATH 后重开终端" >&2
fi

echo ""
if command -v braid >/dev/null 2>&1; then
  echo "安装完成："
  braid --version
else
  echo "安装完成。当前会话尚未刷新 PATH，请重开终端后运行："
  echo "  braid --version"
fi
echo ""
echo "卸载命令：uv tool uninstall braid-coding-agent"
