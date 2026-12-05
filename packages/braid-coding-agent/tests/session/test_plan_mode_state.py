"""规划模式的状态机：进入、提交、批准、退出、恢复。

这一层只回答"模式是什么、权限模式跟着怎么变、提示词里写什么"。审批交互在
``tests/repl/test_plan_question.py``，工具层拦截在
``tests/permissions/test_plan_readonly.py``，工具本身在
``tests/tools/test_submit_plan.py``。

全部离线：真实 ``SessionManager`` + 真实 ``PermissionEngine`` + ``FakeClock``。
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from braid_ai import FakeClock
from braid_coding_agent.permissions.engine import PermissionEngine, PermissionSettings
from braid_coding_agent.session import CustomEntry, SessionManager
from braid_coding_agent.session.plan_mode import (
    PLAN_MODE_CUSTOM_TYPE,
    PlanMode,
    PlanModeReason,
    PlanModeState,
    plan_mode_from_data,
)

T0 = 1_760_000_000_000


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def make_mode(
    root: Path,
    *,
    mode: str = "full",
    restriction: str = "normal",
    with_engine: bool = True,
) -> tuple[PlanMode, SessionManager, PermissionEngine | None]:
    manager = SessionManager.in_memory(str(root), clock=FakeClock(now=T0))
    engine = (
        PermissionEngine(
            settings=PermissionSettings(
                mode=mode,  # type: ignore[arg-type]
                restriction=restriction,  # type: ignore[arg-type]
                default="allow",
            ),
            cwd=str(root),
        )
        if with_engine
        else None
    )
    return PlanMode(session=manager, engine=engine), manager, engine


def mode_entries(manager: SessionManager) -> list[CustomEntry]:
    return [
        entry
        for entry in manager.get_branch()
        if isinstance(entry, CustomEntry) and entry.custom_type == PLAN_MODE_CUSTOM_TYPE
    ]


# ------------------------------------------------------------------ 进入


async def test_enter_switches_permission_mode_and_prompt(workdir: Path) -> None:
    plan_mode, _, engine = make_mode(workdir)
    assert engine is not None

    state = await plan_mode.enter("给项目加 MCP 支持")

    assert state.active is True
    assert state.goal == "给项目加 MCP 支持"
    assert engine.settings.mode == "full"
    assert engine.settings.restriction == "plan"
    section = plan_mode.prompt_section()
    assert "只读" in section
    assert "submit_plan" in section
    assert "给项目加 MCP 支持" in section
    assert "update_plan" not in section


async def test_enter_requires_a_permission_engine(workdir: Path) -> None:
    """没有权限引擎时规划模式只剩提示词，只读承诺无法兑现：直接失败。"""
    plan_mode, _, _ = make_mode(workdir, with_engine=False)

    with pytest.raises(RuntimeError, match="权限引擎"):
        await plan_mode.enter("看代码")


async def test_enter_twice_only_updates_the_goal(workdir: Path) -> None:
    plan_mode, _, engine = make_mode(workdir)
    assert engine is not None
    await plan_mode.enter("第一版目标")

    state = await plan_mode.enter("第二版目标")

    assert state.active is True
    assert state.goal == "第二版目标"
    assert engine.settings.restriction == "plan"


# ------------------------------------------------------------------ 提交


async def test_submit_records_a_revision_and_persists(workdir: Path) -> None:
    plan_mode, manager, _ = make_mode(workdir)
    await plan_mode.enter("加功能")

    first = await plan_mode.submit("# 计划一\n\n先读代码")
    second = await plan_mode.submit("# 计划二\n\n再写测试")

    assert first.revision == 1
    assert second.revision == 2
    assert second.plan.startswith("# 计划二")
    entries = mode_entries(manager)
    assert len(entries) == 3  # enter + 两次 submit
    assert entries[-1].data["plan"].startswith("# 计划二")
    assert entries[-1].data["revision"] == 2
    assert "第 2 版" in plan_mode.prompt_section()


async def test_submit_rejects_blank_plan(workdir: Path) -> None:
    plan_mode, _, _ = make_mode(workdir)
    await plan_mode.enter("加功能")

    with pytest.raises(ValueError, match="不能为空"):
        await plan_mode.submit("   \n ")


async def test_submit_outside_plan_mode_is_rejected(workdir: Path) -> None:
    plan_mode, _, _ = make_mode(workdir)

    with pytest.raises(RuntimeError, match="不在规划模式"):
        await plan_mode.submit("# 计划")


# ------------------------------------------------------------------ 批准与退出


async def test_approve_restores_the_previous_mode(workdir: Path) -> None:
    plan_mode, manager, engine = make_mode(workdir, mode="default")
    assert engine is not None
    await plan_mode.enter("加功能")
    assert engine.settings.restriction == "plan"
    await plan_mode.submit("# 计划\n\n1. 改配置")

    state = await plan_mode.approve()

    assert state.active is False
    assert state.approved is True
    assert engine.settings.mode == "default"
    assert engine.settings.restriction == "normal"
    section = plan_mode.prompt_section()
    assert "<approved_plan" in section
    assert "1. 改配置" in section
    assert mode_entries(manager)[-1].data["approved"] is True


async def test_approve_without_a_plan_fails(workdir: Path) -> None:
    plan_mode, _, engine = make_mode(workdir)
    assert engine is not None
    await plan_mode.enter("加功能")

    with pytest.raises(RuntimeError, match="没有可批准"):
        await plan_mode.approve()
    assert engine.settings.restriction == "plan"


async def test_leave_clears_approval_and_restores_mode(workdir: Path) -> None:
    plan_mode, _, engine = make_mode(workdir)
    assert engine is not None
    await plan_mode.enter("加功能")
    await plan_mode.submit("# 计划")

    state = await plan_mode.leave()

    assert state.active is False
    assert state.approved is False
    assert state.has_plan is True  # 计划文本留在树上，/plan show 还能看到
    assert engine.settings.mode == "full"
    assert plan_mode.prompt_section() == ""


async def test_revise_keeps_plan_mode(workdir: Path) -> None:
    plan_mode, _, engine = make_mode(workdir)
    assert engine is not None
    await plan_mode.enter("加功能")
    await plan_mode.submit("# 计划")

    state = await plan_mode.revise()

    assert state.active is True
    assert engine.settings.restriction == "plan"


# ------------------------------------------------------------------ 恢复


async def test_restore_reactivates_plan_mode_on_the_engine(workdir: Path) -> None:
    plan_mode, manager, _ = make_mode(workdir)
    await plan_mode.enter("加功能")
    await plan_mode.submit("# 计划")

    engine = PermissionEngine(
        settings=PermissionSettings(mode="full", default="allow"), cwd=str(workdir)
    )
    restored = PlanMode(session=manager, engine=engine)

    assert restored.state.active is True
    assert restored.state.revision == 1
    assert engine.settings.restriction == "plan"
    assert "第 1 版" in restored.prompt_section()


async def test_restore_without_engine_leaves_plan_mode(workdir: Path) -> None:
    """只读承诺无法兑现时不留一个假的规划模式：就地退出并留下记录。"""
    plan_mode, manager, _ = make_mode(workdir)
    await plan_mode.enter("加功能")

    restored = PlanMode(session=manager, engine=None)

    assert restored.state.active is False
    assert mode_entries(manager)[-1].data["active"] is False


async def test_restore_survives_compaction(workdir: Path) -> None:
    plan_mode, manager, _ = make_mode(workdir)
    await plan_mode.enter("加功能")
    await plan_mode.submit("# 计划")
    manager.append_compaction(
        summary="摘要", first_kept_entry_id=None, tokens_before=1000, system_message=None
    )

    engine = PermissionEngine(settings=PermissionSettings(mode="full"), cwd=str(workdir))
    restored = PlanMode(session=manager, engine=engine)

    assert restored.state.active is True
    assert restored.state.plan == "# 计划"


async def test_restore_skips_malformed_entry(workdir: Path) -> None:
    plan_mode, manager, _ = make_mode(workdir)
    await plan_mode.enter("加功能")
    manager.append_custom(PLAN_MODE_CUSTOM_TYPE, {"active": "yes"})

    engine = PermissionEngine(settings=PermissionSettings(mode="full"), cwd=str(workdir))
    restored = PlanMode(session=manager, engine=engine)

    assert restored.state.active is True
    assert restored.state.goal == "加功能"


# ------------------------------------------------------------------ 通知与 wire


async def test_state_changes_notify_the_session(workdir: Path) -> None:
    plan_mode, _, _ = make_mode(workdir)
    seen: list[PlanModeReason] = []

    async def notify(state: PlanModeState, reason: PlanModeReason) -> None:
        del state
        seen.append(reason)

    plan_mode.bind_notify(notify)
    await plan_mode.enter("加功能")
    await plan_mode.submit("# 计划")
    await plan_mode.revise()
    await plan_mode.approve()
    await plan_mode.leave()

    assert seen == ["entered", "submitted", "revised", "approved", "left"]


def test_plan_mode_to_wire_shape() -> None:
    state = PlanModeState(active=True, goal="加功能", plan="# 计划", revision=2)

    wire = state.to_wire()

    assert wire["active"] is True
    assert wire["goal"] == "加功能"
    assert wire["plan"] == "# 计划"
    assert wire["revision"] == 2
    assert wire["approved"] is False
    assert wire["restoreMode"] == "normal"


def test_plan_mode_from_data_rejects_bad_shapes() -> None:
    with pytest.raises(ValueError, match="对象"):
        plan_mode_from_data("不是对象")
    with pytest.raises(ValueError, match="active"):
        plan_mode_from_data({"active": True})
    with pytest.raises(ValueError, match="版本号"):
        plan_mode_from_data({"active": True, "approved": False, "revision": -1})
    with pytest.raises(ValueError, match="恢复只读限制"):
        plan_mode_from_data(
            {"active": True, "approved": False, "revision": 0, "restoreMode": "root"}
        )
