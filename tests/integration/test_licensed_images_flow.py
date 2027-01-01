"""Whole lessons with AI images off (the default): library pictures only, and never a failed lesson for a missing one."""

from __future__ import annotations

import json

import pytest

from app.config.production import ProductionSettings
from app.config.providers import ProviderSettings
from app.config.settings import Settings
from app.providers.llm.mock import MockLLMProvider
from app.providers.llm.mock_responders import default_responders
from app.schemas.task import TaskStatus
from app.schemas.usage import BUDGET_KEY
from app.services.container import build_container
from app.utils.images import encode_png
from tests.conftest import run_lesson


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.delenv("AI_IMAGE_GENERATION_ENABLED")  # the real default, not the suite's
    made = []

    def build(tags: list[str] | None, **production):
        root = tmp_path / "lib"
        root.mkdir()
        (root / "a.png").write_bytes(encode_png(1200, 800, [(1, 2, 3)]))  # 3:2, not the 16:9 the plan asks for
        (root / "library.json").write_text(json.dumps([] if tags is None else [{
            "id": "a", "file": "a.png", "title": "A picture", "tags": tags, "creator": "Ana Ruiz",
            "source_url": "https://images.example.org/a", "license_name": "CC BY 4.0"}]))
        llm = MockLLMProvider(default_responders())
        c = build_container(Settings(data_dir=tmp_path / "d", log_json=False,
                                     providers=ProviderSettings(image_search_provider="library", image_library_dir=root),
                                     production=ProductionSettings(**production)), llm_providers={"mock": llm})
        made.append(c)
        return c, llm

    yield build
    for c in made:
        c.close()


def images(c, task) -> list:
    return [a for a in c.artifacts.list_for_task(task.task_id) if a.type.value == "IMAGE_ASSET"]


def generations(task) -> list:
    return [r for r in task.cost.provider_requests if r.capability == "image"]


async def test_a_lesson_uses_a_library_picture_in_its_own_shape_and_generates_none(make) -> None:
    c, _ = make(["football", "opinions", "likes", "dislikes", "expressing", "gustar", "encantar", "verbs"])
    task = await run_lesson(c)
    assert task.status == TaskStatus.COMPLETED, task.errors
    found = images(c, task)
    assert found and all(a.metadata["attribution"]["license"]["name"] == "CC BY 4.0" for a in found)
    assert {(a.metadata["width"], a.metadata["height"]) for a in found} == {(1200, 800)}
    assert generations(task) == []
    assert any(a.type.value == "PRESENTATION" for a in c.artifacts.list_for_task(task.task_id))


async def test_an_empty_library_gives_a_complete_lesson_without_pictures(make) -> None:
    c, _ = make(None)
    task = await run_lesson(c)
    assert task.status == TaskStatus.COMPLETED, task.errors  # the plan's first picture is a required one
    assert images(c, task) == [] and generations(task) == []


async def test_nothing_is_planned_when_no_picture_can_come(make) -> None:
    c, llm = make(None)
    original = c.orchestrator._budgets.task
    original.max_searched_images = 0
    task = await run_lesson(c)
    assert task.status == TaskStatus.COMPLETED, task.errors
    assert BUDGET_KEY not in task.metadata and "visual" not in task.cost.by_agent  # no model call for an empty plan


async def test_a_planner_that_ignores_the_ban_on_generation_does_not_fail_the_lesson(make) -> None:
    c, llm = make(["football", "fans"])
    visual = {"purpose": "p", "lesson_section_id": "s1", "concept": "c", "description": "football fans",
              "required": True, "generation_prompt": "draw fans"}
    llm.inject("visual", json.dumps({"requirements": [
        {**visual, "visual_type": "generated_visual", "preferred_source": "generate"},
        {**visual, "visual_type": "diagram", "preferred_source": "generate"},
        {**visual, "visual_type": "illustration", "preferred_source": "generate", "search_query": "football fans"},
        {**visual, "visual_type": "photo", "preferred_source": "search", "search_query": "football fans"}]}))
    task = await run_lesson(c)
    assert task.status == TaskStatus.COMPLETED, task.errors
    assert llm.calls["visual"] == 1  # planned once: no paid correction
    plan = next(a for a in c.artifacts.list_for_task(task.task_id) if a.type.value == "VISUAL_PLAN")
    assert plan.metadata["visuals"] == 2 and plan.metadata["required"] == 0
    assert len(images(c, task)) == 2 and generations(task) == []
