"""``braid setup``：首次安装后准备全局目录，并给出下一步操作。

初始化只补齐缺失的文件与目录，不读取网络，也不修改已有配置。安装脚本在普通安装
完成后调用它；用户之后也可以随时重复运行，用来修复被删除的目录。
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from braid_coding_agent.commands import CommandError
from braid_coding_agent.config_files import CONFIG_FILE_NAME, template_text
from braid_coding_agent.permissions.store import PermissionStore

USAGE = """braid setup [选项]
  创建全局目录、settings.json、permissions.json 与会话/技能/子代理目录

选项:
  -h, --help       显示本帮助

退出码: 0 初始化完成或已经是最新状态；1 失败

初始化是幂等的：已有 settings.json 时保留原内容，已有目录不移动也不清空。"""

#: 首次使用需要的目录。会话按工作目录在 sessions/ 下继续创建子目录。
LAYOUT_DIRECTORIES: tuple[str, ...] = ("agents", "sessions", "skills")


def _status_line(label: str, path: Path, *, created: bool, kind: str = "目录") -> str:
    if created:
        return f"  [已创建] {label}：{path}"
    suffix = "已存在，保留原内容" if kind == "文件" else "已就绪"
    return f"  [已存在] {label}：{path}（{suffix}）"


def run(argv: Sequence[str], *, agent_dir: Path, cwd: str, out: TextIO | None = None) -> int:
    """准备 ``agent_dir``，返回进程退出码。``cwd`` 保留给统一的子命令接口。"""
    stream = sys.stdout if out is None else out
    if argv and argv[0] in ("-h", "--help"):
        print(USAGE, file=stream)
        return 0
    if argv:
        raise CommandError(f"未知参数: {argv[0]}（braid setup --help 查看用法）")

    legacy = agent_dir / "config.toml"
    if legacy.is_file():
        raise CommandError(
            f"{legacy}: 旧版 TOML 配置不再读取；把需要的字段迁移到 "
            f"{agent_dir / CONFIG_FILE_NAME}，再删除这份文件"
        )

    changes: list[str] = []

    agent_dir_created = not agent_dir.exists()
    agent_dir.mkdir(parents=True, exist_ok=True)
    if agent_dir_created:
        changes.append(f"  [已创建] 全局目录：{agent_dir}")

    config_path = agent_dir / CONFIG_FILE_NAME
    config_created = not config_path.exists()
    if config_created:
        config_path.write_text(template_text(), encoding="utf-8")
        changes.append(_status_line("settings.json", config_path, created=True, kind="文件"))
    else:
        changes.append(_status_line("settings.json", config_path, created=False, kind="文件"))

    store = PermissionStore(agent_dir=agent_dir, cwd=cwd)
    permissions_created = not store.global_path.exists()
    store.ensure_defaults()
    changes.append(
        _status_line(
            "permissions.json",
            store.global_path,
            created=permissions_created,
            kind="文件",
        )
    )

    for name in LAYOUT_DIRECTORIES:
        path = agent_dir / name
        created = not path.exists()
        path.mkdir(parents=True, exist_ok=True)
        changes.append(_status_line(f"{name}/", path, created=created))

    state = "初始化完成" if agent_dir_created or config_created else "已经初始化"
    print(f"Braid 全局目录：{agent_dir}（{state}）", file=stream)
    for line in changes:
        print(line, file=stream)
    print("", file=stream)
    print("下一步：", file=stream)
    print("  1. braid auth login deepseek   将 API Key 写入系统钥匙串", file=stream)
    print("     也可以改用环境变量 DEEPSEEK_API_KEY 或 OPENAI_API_KEY", file=stream)
    print("  2. braid doctor                检查安装、配置与终端能力", file=stream)
    print("  3. braid                       进入交互会话", file=stream)
    return 0


__all__ = ["LAYOUT_DIRECTORIES", "run"]
