"""技能元信息缓存：启动只持有清单，正文在首次调用时读取。"""

from __future__ import annotations

from pathlib import Path

from braid_coding_agent.skills.loader import PROJECT_SKILLS_DIRNAME, SkillsLoader
from braid_coding_agent.startup.monitor import StartupMonitor


def write_skill(
    root: Path,
    name: str,
    *,
    description: str = "示例技能",
    body: str = "BODY",
) -> Path:
    path = root / PROJECT_SKILLS_DIRNAME / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n",
        encoding="utf-8",
    )
    return path


def test_metadata_documents_do_not_carry_body(tmp_path: Path) -> None:
    write_skill(tmp_path, "demo", body="只在调用时读取的正文")

    loader = SkillsLoader(cwd=tmp_path, agent_dir=tmp_path / "agent")

    assert loader.documents[0].body == ""
    assert loader.documents[0].fingerprint
    found = loader.find("demo")
    assert found is not None
    assert "只在调用时读取的正文" in found.body
    assert (tmp_path / "agent" / "skill_cache.json").is_file()


def test_second_loader_reads_metadata_from_cache(tmp_path: Path) -> None:
    write_skill(tmp_path, "demo", description="缓存的说明")
    SkillsLoader(cwd=tmp_path, agent_dir=tmp_path / "agent")
    monitor = StartupMonitor()

    loader = SkillsLoader(cwd=tmp_path, agent_dir=tmp_path / "agent", monitor=monitor)

    assert loader.documents[0].description == "缓存的说明"
    counters = monitor.snapshot().counters
    assert counters["skill_cache_hit"] == 1
    assert counters["skill_cache_miss"] == 0


def test_changed_file_invalidates_its_cache_entry(tmp_path: Path) -> None:
    path = write_skill(tmp_path, "demo", description="旧说明", body="旧正文")
    loader = SkillsLoader(cwd=tmp_path, agent_dir=tmp_path / "agent")

    path.write_text(
        "---\nname: demo\ndescription: 新说明\n---\n\n新正文\n",
        encoding="utf-8",
    )
    changed = loader.refresh()

    assert changed is True
    assert loader.documents[0].description == "新说明"
    found = loader.find("demo")
    assert found is not None
    assert "新正文" in found.body


def test_cache_can_be_disabled(tmp_path: Path) -> None:
    write_skill(tmp_path, "demo")

    loader = SkillsLoader(
        cwd=tmp_path,
        agent_dir=tmp_path / "agent",
        cache_enabled=False,
    )

    assert loader.documents[0].name == "demo"
    assert not (tmp_path / "agent" / "skill_cache.json").exists()
