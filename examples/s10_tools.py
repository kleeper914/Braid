"""S10 离线演示：七个编码工具各自"给模型看什么"。

    uv run python examples/s10_tools.py
    uv run python examples/s10_tools.py --workspace /path/to/dir

不联网、不需要 API Key。演示六件事：

1. **write** 自动建父目录，返回给定的路径原文；
2. **read** 在 2000 行 / 50KB 处截断，并给出 ``offset=<n>`` 的继续方式；
3. **edit** 多段替换、``details`` 里带展示 diff 与可 ``git apply`` 的 unified patch；
4. **bash** 合并 stdout/stderr，非 0 退出码是错误结果但输出完整保留，
   截断时把完整输出写到临时文件并给出路径；
5. **grep / find / ls** 遵守 ``.gitignore``、跳过 ``.git`` 与 ``node_modules``；
6. **工具声明**（发给模型的 schema）与可执行工具一一对应。

``--workspace`` 指定一个有写权限的目录时，演示会在其中创建 ``s10-demo`` 子目录。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
import tempfile

from pi_agent.tools import AgentTool, AgentToolResult
from pi_coding_agent.tools import (
    ToolOutputStore,
    create_bash_tool,
    create_edit_tool,
    create_find_tool,
    create_grep_tool,
    create_ls_tool,
    create_read_tool,
    create_write_tool,
    tool_declarations,
)

#: 演示默认目录（已被 .gitignore 排除）。
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: 演示用的源文件：足够长，能触发 read 的截断。
LONG_FILE_LINES = 2600


async def ignore_update(_result: AgentToolResult) -> None:
    return None


async def run(tool: AgentTool, **args: object) -> AgentToolResult:
    return await tool.execute("call_1", args, None, ignore_update)  # type: ignore[arg-type]


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content)


def build_workspace(root: str) -> None:
    """搭一个带 .gitignore、被忽略的文件与一个空目录的小项目。

    只清理 ``root`` 自己（它是演示专用的子目录，不是 ``--workspace`` 指的父目录），
    避免把用户传入的目录整棵删掉。
    """
    if os.path.isdir(root):
        shutil.rmtree(root)
    elif os.path.exists(root):
        raise SystemExit(f"{root} 已存在且不是目录，拒绝覆盖")
    os.makedirs(os.path.join(root, "src"))
    os.makedirs(os.path.join(root, "node_modules", "left-pad"))
    with open(os.path.join(root, ".gitignore"), "w", encoding="utf-8", newline="\n") as handle:
        handle.write("*.log\nbuild/\n")
    with open(os.path.join(root, "src", "app.py"), "w", encoding="utf-8", newline="\n") as handle:
        handle.write("def greet():\n    return 'TODO'\n")
    with open(os.path.join(root, "src", "util.py"), "w", encoding="utf-8", newline="\n") as handle:
        handle.write("LIMIT = 2000\n")
    with open(os.path.join(root, "debug.log"), "w", encoding="utf-8", newline="\n") as handle:
        handle.write("this file is gitignored\n")
    with open(
        os.path.join(root, "node_modules", "left-pad", "index.js"), "w", encoding="utf-8"
    ) as handle:
        handle.write("module.exports = 1\n")
    with open(os.path.join(root, "big.txt"), "w", encoding="utf-8", newline="\n") as handle:
        for index in range(1, LONG_FILE_LINES + 1):
            handle.write(f"line {index}\n")


async def demo(workspace: str) -> None:
    root = os.path.abspath(workspace)
    build_workspace(root)
    print(f"工作区：{root}")

    # ``bash`` 的完整输出要有归属目录；演示用系统临时目录，退出时删掉。
    output_dir = tempfile.mkdtemp(prefix="pi-s10-outputs-")
    store = ToolOutputStore(output_dir)
    print(f"完整输出目录：{output_dir}")

    write = create_write_tool(root)
    read = create_read_tool(root)
    edit = create_edit_tool(root)
    bash = create_bash_tool(root, output_store=store, max_lines=20)
    grep = create_grep_tool(root)
    find = create_find_tool(root)
    ls = create_ls_tool(root)

    print("\n== 1. write：自动建父目录")
    result = await run(write, path="notes/2026/plan.md", content="# 计划\n\n- 重构 S10\n")
    print(f"    {text_of(result)}  details={result.details}")

    print("\n== 2. read：在 2000 行处截断，并给出继续方式")
    result = await run(read, path="big.txt")
    body = text_of(result)
    print(f"    前两行：{body.splitlines()[0]!r} / {body.splitlines()[1]!r}")
    print(f"    尾部提示：{body.splitlines()[-1]}")
    assert result.details is not None
    print(f"    truncated_by={result.details['truncation']['truncated_by']}")

    print("\n== 3. edit：多段替换 + diff + patch")
    result = await run(
        edit,
        path="src/app.py",
        edits=[
            {"oldText": "return 'TODO'", "newText": "return 'DONE'"},
            {"oldText": "def greet():", "newText": "def greet(name):"},
        ],
    )
    print(f"    {text_of(result)}")
    assert result.details is not None
    for line in str(result.details["diff"]).splitlines():
        print(f"    | {line}")
    print(f"    patch 首行：{str(result.details['patch']).splitlines()[0]}")

    print("\n== 4. bash：合并输出、非 0 退出码、尾部截断")
    result = await run(bash, command="echo 标准输出; echo 标准错误 >&2; exit 4")
    print(f"    is_error={result.is_error}")
    for line in text_of(result).splitlines():
        print(f"    | {line}")

    result = await run(bash, command="seq 1 100")
    print("    截断提示：" + text_of(result).splitlines()[-1])
    assert result.details is not None
    full_path = result.details["full_output_path"]
    with open(str(full_path), encoding="utf-8") as handle:
        print(f"    完整输出文件 {full_path} 共 {len(handle.read().splitlines())} 行")

    print("\n== 5. ls / find / grep：忽视 .gitignore、跳过 node_modules")
    print("    ls      → " + " ".join(text_of(await run(ls)).splitlines()))
    print("    find    → " + " ".join(text_of(await run(find, pattern="**/*.py")).splitlines()))
    print(
        "    grep    → "
        + " | ".join(text_of(await run(grep, pattern="LIMIT", glob="*.py")).splitlines())
    )
    print("    grep 命中被忽略文件里的内容 → " + text_of(await run(grep, pattern="this file is")))

    print("\n== 6. 工具声明：模型看到的 schema 与可执行工具一一对应")
    declarations = tool_declarations([read, write, edit, bash, grep, find, ls])
    for declaration in declarations:
        properties = declaration.parameters.get("properties")
        keys = ",".join(properties) if isinstance(properties, dict) else ""
        print(f"    {declaration.name:<6} 参数：{keys or '(无)'}")

    print("\n完成。以上全部为离线执行，没有网络请求。")
    shutil.rmtree(output_dir)


def main() -> int:
    parser = argparse.ArgumentParser(description="S10 编码工具集演示")
    parser.add_argument(
        "--workspace",
        help="演示用的父目录（默认 .scratch/s10-demo）；会在其中创建 s10-demo 子目录",
    )
    args = parser.parse_args()
    if args.workspace:
        base = args.workspace
        os.makedirs(base, exist_ok=True)
        target = os.path.join(base, "s10-demo")
    else:
        target = os.path.join(REPO_ROOT, ".scratch", "s10-demo")
        os.makedirs(os.path.dirname(target), exist_ok=True)
    asyncio.run(demo(target))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
