"""计划存储：写 custom 条目、从分支恢复、去重与摘要文本。

这一层只回答"计划存在哪、长什么样"。谁在什么时机写它（``update_plan`` 工具）、
谁把变化告诉界面（``PlanUpdateEvent``）分别在 ``tests/tools/test_plan_tools.py``
与 ``tests/session/test_plan_events.py`` 里固定。

全部离线：真实 ``SessionManager`` + ``FakeClock``，不碰模型。
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from braid_ai import FakeClock
from braid_coding_agent.session import CustomEntry, SessionManager
from braid_coding_agent.session.plan import (
    PLAN_STEP_STATUSES,
    PlanState,
    PlanStep,
    PlanStore,
    plan_from_data,
    plan_to_wire,
)

T0 = 1_760_000_000_000


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def make_store(root: Path) -> tuple[PlanStore, SessionManager]:
    manager = SessionManager.in_memory(str(root), clock=FakeClock(now=T0))
    return PlanStore(session=manager), manager


def plan_entries(manager: SessionManager) -> list[CustomEntry]:
    return [
        entry
        for entry in manager.get_branch()
        if isinstance(entry, CustomEntry) and entry.custom_type == "plan"
    ]


# ------------------------------------------------------------------ 空状态


def test_new_store_has_no_plan(workdir: Path) -> None:
    store, _ = make_store(workdir)

    assert store.state == PlanState()
    assert store.state.total == 0
    assert store.state.completed == 0
    assert store.state.current is None
    assert store.state.is_empty
    assert store.state.revision == 0
    assert store.state.progress_text() == "无计划"
    assert "还没有计划" in store.summary()


def test_step_status_values_are_fixed() -> None:
    """状态取值是协议的一部分：三档之外的值既不能写也不能读。"""
    assert PLAN_STEP_STATUSES == ("pending", "in_progress", "completed")


# ------------------------------------------------------------------ 写入


def test_update_appends_one_custom_entry(workdir: Path) -> None:
    store, manager = make_store(workdir)

    changed = store.update(
        [
            PlanStep(step="读认证模块", status="completed"),
            PlanStep(step="补测试", status="in_progress"),
        ]
    )

    assert changed is True
    entries = plan_entries(manager)
    assert len(entries) == 1
    assert entries[0].data == {
        "steps": [
            {"step": "读认证模块", "status": "completed"},
            {"step": "补测试", "status": "in_progress"},
        ]
    }
    state = store.state
    assert state.total == 2
    assert state.completed == 1
    assert state.current is not None and state.current.step == "补测试"
    assert state.revision == 1
    assert state.updated_at is not None


def test_identical_update_writes_nothing(workdir: Path) -> None:
    """同一步骤表重复提交不写新条目：模型每个回合都可能重复调用一次。"""
    store, manager = make_store(workdir)
    steps = [PlanStep(step="读代码", status="in_progress")]

    assert store.update(steps) is True
    assert store.update(list(steps)) is False

    assert len(plan_entries(manager)) == 1
    assert store.state.revision == 1


def test_changed_update_bumps_revision(workdir: Path) -> None:
    store, manager = make_store(workdir)

    store.update([PlanStep(step="读代码", status="in_progress")])
    changed = store.update([PlanStep(step="读代码", status="completed")])

    assert changed is True
    assert len(plan_entries(manager)) == 2
    assert store.state.revision == 2
    assert store.state.completed == 1


def test_empty_steps_clear_the_plan(workdir: Path) -> None:
    store, manager = make_store(workdir)
    store.update([PlanStep(step="读代码", status="completed")])

    assert store.update([]) is True

    # 清空也要落一条空计划：否则恢复会话时"上次清空过"与"从来没有过计划"分不开。
    assert len(plan_entries(manager)) == 2
    assert store.state.is_empty
    assert store.state.revision == 2
    assert "已清空" in store.summary()


def test_step_text_is_trimmed(workdir: Path) -> None:
    store, _ = make_store(workdir)
    store.update([PlanStep(step="  读代码  ", status="pending")])

    assert store.state.steps[0].step == "读代码"


def test_blank_step_text_is_rejected(workdir: Path) -> None:
    """空步骤没有可执行含义；静默丢掉会让提示词里的序号与用户看到的不一致。"""
    store, manager = make_store(workdir)

    with pytest.raises(ValueError, match="不能为空"):
        store.update([PlanStep(step="   ", status="pending")])

    assert plan_entries(manager) == []


# ------------------------------------------------------------------ 恢复


def test_restore_reads_the_latest_entry(workdir: Path) -> None:
    store, manager = make_store(workdir)
    store.update(
        [
            PlanStep(step="第一步", status="completed"),
            PlanStep(step="第二步", status="pending"),
        ]
    )

    restored = PlanStore(session=manager)

    assert restored.state.steps == (
        PlanStep(step="第一步", status="completed"),
        PlanStep(step="第二步", status="pending"),
    )
    assert restored.state.revision == 1


def test_restore_survives_compaction(workdir: Path) -> None:
    """压缩只影响模型上下文，条目仍在树上；计划必须跟着条目一起活下来。"""
    store, manager = make_store(workdir)
    store.update([PlanStep(step="写测试", status="in_progress")])
    manager.append_compaction(
        summary="摘要", first_kept_entry_id=None, tokens_before=1000, system_message=None
    )

    restored = PlanStore(session=manager)

    assert restored.state.total == 1
    assert restored.state.steps[0].step == "写测试"


def test_restore_ignores_foreign_custom_entries(workdir: Path) -> None:
    """别的扩展也写 custom 条目；只认 ``customType == "plan"``。"""
    store, manager = make_store(workdir)
    manager.append_custom("init_rules", {"note": "不是计划"})
    store.update([PlanStep(step="唯一一步", status="pending")])

    restored = PlanStore(session=manager)

    assert restored.state.total == 1
    assert restored.state.steps[0].step == "唯一一步"


def test_restore_skips_malformed_entry(workdir: Path) -> None:
    """坏数据不猜：跳过它，退回到更早那条合法计划。"""
    store, manager = make_store(workdir)
    store.update([PlanStep(step="合法的一步", status="pending")])
    manager.append_custom("plan", {"steps": "不是数组"})

    restored = PlanStore(session=manager)

    assert restored.state.total == 1
    assert restored.state.steps[0].step == "合法的一步"
    assert restored.state.revision == 1


# ------------------------------------------------------------------ 文本与 wire


def test_summary_lists_every_step_with_a_marker(workdir: Path) -> None:
    store, _ = make_store(workdir)
    store.update(
        [
            PlanStep(step="读认证模块", status="completed"),
            PlanStep(step="补单元测试", status="in_progress"),
            PlanStep(step="运行 pytest", status="pending"),
        ]
    )

    summary = store.summary()

    assert "1/3" in summary
    assert "[x] 1. 读认证模块" in summary
    assert "[>] 2. 补单元测试" in summary
    assert "[ ] 3. 运行 pytest" in summary


def test_progress_text_names_the_current_step(workdir: Path) -> None:
    store, _ = make_store(workdir)
    store.update(
        [
            PlanStep(step="读认证模块", status="completed"),
            PlanStep(step="补单元测试", status="in_progress"),
        ]
    )

    assert store.state.progress_text() == "1/2 · 正在做：补单元测试"


def test_plan_to_wire_shape(workdir: Path) -> None:
    store, _ = make_store(workdir)
    store.update([PlanStep(step="读代码", status="in_progress")])

    wire = plan_to_wire(store.state)

    assert wire["revision"] == 1
    assert wire["completed"] == 0
    assert wire["total"] == 1
    assert wire["steps"] == [{"step": "读代码", "status": "in_progress"}]
    assert isinstance(wire["updatedAt"], str)


def test_plan_from_data_round_trips() -> None:
    data = {"steps": [{"step": "读代码", "status": "completed"}]}

    state = plan_from_data(data, revision=3)

    assert state.revision == 3
    assert state.steps == (PlanStep(step="读代码", status="completed"),)


def test_plan_from_data_rejects_unknown_status() -> None:
    with pytest.raises(ValueError, match="非法的计划步骤状态"):
        plan_from_data({"steps": [{"step": "读代码", "status": "done"}]}, revision=1)


def test_plan_from_data_rejects_missing_fields() -> None:
    with pytest.raises(ValueError, match="计划条目"):
        plan_from_data({"steps": [{"status": "pending"}]}, revision=1)
