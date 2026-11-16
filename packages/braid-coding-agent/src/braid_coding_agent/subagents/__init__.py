"""子代理与工作树（S40）。

一个子代理是一次**独立的 AgentSession**：独立的会话文件、独立的转录、独立的
工具集合、独立的权限引擎与独立的用量账单。父会话只拿到一条 ``task`` 工具结果，
内容是摘要、关键文件路径与（后台任务时）工作树 diff。

模块按职责拆开，导入时全部走具体子模块，避免 ``tools`` 包与 ``session`` 包之间的
循环依赖：

| 模块 | 职责 |
|---|---|
| :mod:`.settings` | 运行参数与一份代理定义 |
| :mod:`.contract` | ``task`` 工具的名字、schema 与提示词常量 |
| :mod:`.definitions` | 内置代理 + 全局 / 项目目录里的定义文件 |
| :mod:`.registry` | 任务登记表、并发上限与后台任务收尾 |
| :mod:`.worktree` | 后台任务的 Git 工作树与 diff |
| :mod:`.runtime` | 装配、执行、取消、超时与结果回传 |
"""

from __future__ import annotations

__all__: list[str] = []
