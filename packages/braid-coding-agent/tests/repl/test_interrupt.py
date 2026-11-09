"""Ctrl+C 状态机：运行中取消、空闲时退出。

"按一次 Ctrl+C 应该发生什么"取决于**有没有 run 在跑**，而不是取决于按了几次。
这一类状态最容易在终端里靠手工试出来、也最容易在重构时被改坏，所以它被抽成
:class:`~braid_coding_agent.modes.repl.InterruptRouter`，用假键事件直接测。
"""

from __future__ import annotations

from braid_coding_agent.modes.repl import InterruptRouter


def test_ctrl_c_while_idle_exits() -> None:
    router = InterruptRouter()
    assert router.on_key("c-c") == "exit"
    assert router.exits == 1
    assert router.aborts == 0


def test_ctrl_c_while_running_aborts_and_stays_alive() -> None:
    router = InterruptRouter()
    router.begin()
    assert router.on_key("c-c") == "abort"
    assert router.aborts == 1
    assert router.exits == 0
    # run 收尾后回到空闲：下一次 Ctrl+C 才是"我要走"。
    router.end()
    assert router.on_key("c-c") == "exit"


def test_ctrl_d_always_exits() -> None:
    router = InterruptRouter()
    router.begin()
    assert router.on_key("c-d") == "exit"
    router.end()
    assert router.on_key("c-d") == "exit"
    assert router.exits == 2


def test_other_keys_are_ignored() -> None:
    router = InterruptRouter()
    for key in ("enter", "up", "escape", "a", "c-a"):
        assert router.on_key(key) is None
    assert router.aborts == 0
    assert router.exits == 0


def test_nested_runs_keep_the_outer_run_running() -> None:
    """命令内部再跑一次 prompt 时，内层的 ``end`` 不能把外层标成空闲。"""
    router = InterruptRouter()
    router.begin()
    router.begin()
    router.end()
    assert router.running is True
    assert router.on_key("c-c") == "abort"
    router.end()
    assert router.running is False


def test_unbalanced_end_does_not_go_negative() -> None:
    router = InterruptRouter()
    router.end()
    router.end()
    assert router.running is False
    assert router.on_key("c-c") == "exit"
