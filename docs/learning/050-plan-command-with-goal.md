# /plan 带目标：命令层接受规划目标

本文记录一次 REPL 入口修复。用户执行 `/plan 给出一个贪吃蛇项目规划` 时，Braid 报
`[错误] /plan 不接受参数`。原因是命令规格把 `/plan` 声明成"不带参数"，解析层在
请求发出之前就把它挡下了。修复落在 `modes/repl_commands.py`：`/plan` 改为接受参数，
用法写成 `/plan [目标|show|approve|off]`。

规划模式本身（状态、只读约束、计划审批）的设计见
[`061-plan-mode.md`](./061-plan-mode.md)；本文只讲命令层为什么必须跟着能力走。

---

## 1 报错从哪来

`parse_slash_command`（`modes/repl_commands.py`）把一行输入拆成命令名与参数原文。
它查命令表 `SPECS`，每条命令带一个 `takes_args`。`/plan` 原来的条目是：

```python
CommandSpec("plan", "/plan", "查看当前计划与各步骤完成状态", False)
```

第 4 个位置参数 `False` 就是 `takes_args`。解析函数末尾有一条硬规则：

```python
args = rest.strip()
if args and not spec.takes_args:
    raise CommandError(f"{spec.usage} 不接受参数，收到：{args}")
```

于是 `/plan 给出一个贪吃蛇项目规划` 在解析阶段就被挡下，REPL 打印错误后继续循环，
请求根本没有发出。

这条规则本身是对的（`/quit now` 这类输入不该被静默忽略），问题在于 `/plan` 的命令
规格没跟上能力：它当时只会查看已有计划，没有"带目标发起规划"这一档。

## 2 改动

`CommandSpec` 改成 `takes_args=True`，用法与说明一起更新：

```python
CommandSpec(
    "plan",
    "/plan [目标|show|approve|off]",
    "进入规划模式（只读探索并产出计划）；show 看计划，approve 批准，off 退出",
    True,
)
```

`/help` 按 `SPECS` 渲染，所以帮助文本与解析规则来自同一处，不会出现"帮助里写着能带
参数、实际被拒绝"。

参数保留内部空格（`partition(" ")` 之后 `strip()`），目标里带中文标点或多句话都能
原样传给会话层。

## 3 Agent 知识

1. **slash 命令的参数规则要跟着能力走。** 把"不接受参数"当作通用护栏没错，但命令
   一旦获得新能力，规格必须同步更新；否则护栏会把合法用法挡在解析层，用户只看到
   命令报错，猜不到真实原因是规格没跟上。
2. **帮助文本与解析规则同源。** 两者都从 `SPECS` 读，改一处就够；分成两份维护，
   迟早出现"文档说可以、实际不行"。
3. **命令层只负责解析与分流。** `/plan` 带目标之后发生什么（进入规划模式、只读探索、
   提交计划、等批准）全部在会话层与工具层，REPL 不实现第二套回合判断。

## 4 如何验证

命令层是纯函数，直接喂字符串：

```bash
TMPDIR="$(mktemp -d /Users/roy/Workspace/ppi-tmp/plan-cmd-XXXXXX)" uv run pytest -q \
  packages/braid-coding-agent/tests/repl/test_commands.py -k plan
```

覆盖点：`/plan` 无参数可解析；`/plan 带 目标` 保留内部空格；`/plan show` /
`/plan approve` / `/plan off` 都能解析；`/quit now` 仍然报"不接受参数"。

端到端行为（进入模式、只读拦截、审批、批准后写入）在
`tests/cli/test_plan_mode.py`，设计与实测记录见 `061` §7。
