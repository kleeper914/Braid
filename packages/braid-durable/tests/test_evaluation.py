"""检索评估与 Token 预算选择。"""

from __future__ import annotations

from pathlib import Path

from support import FixedExtractor, InMemoryRepository, StepClock, manager

from braid_durable import (
    EvaluationCase,
    RetrievalQuery,
    estimate_tokens,
    fit_hits,
    run_evaluation,
)


async def test_fixed_dataset_metrics_are_repeatable(tmp_path: Path) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    uv = repository.seed(content="项目使用 uv 管理 Python 依赖", tags=("构建",))
    pytest_item = repository.seed(content="测试命令使用 uv run pytest", tags=("测试",))
    unrelated = repository.seed(content="发布流程需要更新 changelog")
    durable = manager(tmp_path / "durable" / "memory.db", repository, FixedExtractor())

    report = await run_evaluation(
        durable.retriever,
        (
            EvaluationCase("依赖", "uv 依赖", (uv.id,), forbidden_ids=(unrelated.id,)),
            EvaluationCase("测试", "pytest 测试", (pytest_item.id,)),
        ),
        scopes=("project",),
        k=3,
    )

    assert report.cases[0].forbidden_found == ()
    assert report.cases[1].forbidden_found == ()
    assert report.recall == 1.0
    assert report.mrr == 1.0
    assert report.ndcg == 1.0
    assert report.precision > 0


async def test_token_budget_keeps_whole_memories(tmp_path: Path) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    first = repository.seed(content="短记忆", importance=0.9)
    second = repository.seed(content="长记忆" * 200, importance=0.8)
    durable = manager(tmp_path / "durable" / "memory.db", repository, FixedExtractor())
    result = await durable.retrieve(RetrievalQuery(text="记忆", limit=2, candidate_limit=10))

    selected, used, truncated = fit_hits(
        result.hits,
        max_tokens=estimate_tokens("短记忆") + 30,
    )

    ids = [hit.memory.id for hit in selected]
    assert first.id in ids
    assert second.id not in ids
    assert truncated is True
    assert used <= estimate_tokens("短记忆") + 30
