"""命令解析：别名、参数、错误路径。

解析是纯函数，所以这一份测试不需要会话、终端或事件循环——这正是把它从
```interactive-mode.ts``` 的 ``if (text === "/xxx")`` 链里抽出来的理由。
"""

from __future__ import annotations

import pytest

from braid_coding_agent.modes.repl_commands import (
    ALIASES,
    SPECS,
    CommandError,
    parse_slash_command,
)


def test_plain_text_is_not_a_command() -> None:
    assert parse_slash_command("读一下 README") is None
    assert parse_slash_command("  前面有空格但不是命令") is None
    assert parse_slash_command("") is None


@pytest.mark.parametrize(
    ("text", "name", "args"),
    [
        ("/help", "help", ""),
        ("/model", "model", ""),
        ("/model deepseek/deepseek-chat", "model", "deepseek/deepseek-chat"),
        ("/compact", "compact", ""),
        ("/compact 保留架构决策，丢掉调试过程", "compact", "保留架构决策，丢掉调试过程"),
        ("/status", "status", ""),
        ("/context", "context", ""),
        ("/ctx", "context", ""),
        ("/resume", "resume", ""),
        ("/resume ~/sessions/a.jsonl", "resume", "~/sessions/a.jsonl"),
        ("  /clear  ", "clear", ""),
        ("/quit", "quit", ""),
    ],
)
def test_parses_name_and_args(text: str, name: str, args: str) -> None:
    command = parse_slash_command(text)
    assert command is not None
    assert command.name == name
    assert command.args == args


@pytest.mark.parametrize(("alias", "canonical"), sorted(ALIASES.items()))
def test_aliases_resolve_to_canonical_names(alias: str, canonical: str) -> None:
    command = parse_slash_command(f"/{alias}")
    assert command is not None
    assert command.name == canonical
    # 别名也要能在命令表里找到元信息（``/help`` 依赖这一点）。
    assert command.spec.usage.startswith(f"/{canonical}")


def test_case_is_insensitive() -> None:
    command = parse_slash_command("/HELP")
    assert command is not None
    assert command.name == "help"


def test_args_keep_inner_spacing_and_trim_edges() -> None:
    command = parse_slash_command("/compact   先讲结论   再讲过程   ")
    assert command is not None
    assert command.args == "先讲结论   再讲过程"


def test_empty_command_is_an_error() -> None:
    with pytest.raises(CommandError) as excinfo:
        parse_slash_command("/")
    assert "空命令" in str(excinfo.value)

    # ``/ 后面跟正文`` 不是"斜杠开头的提问"：命令名是空的，按错误处理比发给模型安全。
    with pytest.raises(CommandError):
        parse_slash_command("/ 这不是命令")


def test_unknown_command_is_an_error() -> None:
    with pytest.raises(CommandError) as excinfo:
        parse_slash_command("/bogus arg")
    message = str(excinfo.value)
    assert "未知命令" in message
    assert "/bogus" in message
    assert "/help" in message


@pytest.mark.parametrize("name", [spec.name for spec in SPECS if not spec.takes_args])
def test_commands_without_args_reject_extra_arguments(name: str) -> None:
    with pytest.raises(CommandError) as excinfo:
        parse_slash_command(f"/{name} 多余")
    assert "不接受参数" in str(excinfo.value)


def test_specs_cover_every_command_the_repl_dispatches() -> None:
    """``Repl._handle_command`` 的 match 分支必须与命令表一一对应。"""
    assert {spec.name for spec in SPECS} == {
        "help",
        "model",
        "models",
        "monitor",
        "mcp",
        "status",
        "context",
        "statusline",
        "compact",
        "resume",
        "clear",
        "quit",
        "rewind",
        "branch",
        "init",
        "memory",
        "btw",
        "export",
        "plan",
        "effort",
        "diff",
        "undo",
        "redo",
        "commit",
        "worktree",
        "git",
        "review",
        "agents",
        "tasks",
        "background",
        "skills",
        "skill",
        "plugin",
        "hooks",
        "permission",
        "permission-mode",
        "permission-rules",
        "sandbox",
    }
    assert len(SPECS) == len({spec.name for spec in SPECS})
    for spec in SPECS:
        assert spec.usage.startswith(f"/{spec.name}")
        assert spec.summary


@pytest.mark.parametrize(
    ("text", "name", "args"),
    [
        ("/rewind", "rewind", ""),
        ("/rewind 回到上一问", "rewind", "回到上一问"),
        ("/branch", "branch", ""),
        ("/branch 3", "branch", "3"),
        ("/init", "init", ""),
        ("/memory list", "memory", "list"),
        ("/btw 这个配置叫什么", "btw", "这个配置叫什么"),
        ("/export", "export", ""),
        ("/export 会话.md", "export", "会话.md"),
        ("/plan", "plan", ""),
        ("/plan 给出一个贪吃蛇项目规划", "plan", "给出一个贪吃蛇项目规划"),
        ("/plan   先读需求   再列步骤   ", "plan", "先读需求   再列步骤"),
        ("/effort", "effort", ""),
        ("/effort high", "effort", "high"),
        ("/diff", "diff", ""),
        ("/review 只看改动", "review", "只看改动"),
        ("/agents list", "agents", "list"),
        ("/tasks", "tasks", ""),
        ("/skills list", "skills", "list"),
        ("/plugin enable demo", "plugin", "enable demo"),
        ("/hooks", "hooks", ""),
        ("/permission allow bash", "permission", "allow bash"),
        ("/permission-mode auto", "permission-mode", "auto"),
        ("/permissions allow bash", "permission", "allow bash"),
    ],
)
def test_new_commands_parse(text: str, name: str, args: str) -> None:
    command = parse_slash_command(text)
    assert command is not None
    assert command.name == name
    assert command.args == args
    assert command.spec.name == name


def test_reserved_commands_declare_their_dependency() -> None:
    """只保留接口的命令必须写明依赖，执行时才能给出可追问的说明。"""
    reserved = {spec.name for spec in SPECS if spec.status == "reserved"}
    assert reserved == {
        "memory",
        "btw",
        "review",
        "plugin",
    }
    for spec in SPECS:
        if spec.status == "reserved":
            assert spec.note
        else:
            assert spec.note == ""
