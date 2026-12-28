"""Which language the agents are told to write in, and the one text the tutor writes itself."""

from __future__ import annotations

import pytest

from app.agents.base import TEACHING_LANGUAGE_RULE
from app.agents.teaching.agent import LIMITATIONS, limitation

LEARNERS_READ = {"audio_planner", "curriculum_planner", "knowledge_diagnostic", "learner_evaluation",
                 "learning_path_planner", "semantic_grader", "slide_planner", "teacher", "teaching_session", "visual"}


def test_every_agent_learners_read_is_told_to_write_in_the_teaching_language(container) -> None:
    prompts = {i: getattr(container.agents.get(i), "system_prompt", "") for i in container.agents.ids()}
    assert {i for i, prompt in prompts.items() if TEACHING_LANGUAGE_RULE.strip() in prompt} == LEARNERS_READ
    assert "language_of_instruction" in prompts["content_reviewer"]  # it checks the lesson against the request


@pytest.mark.parametrize("language,expected", [("en", "en"), ("es", "es"), ("es-MX", "es"), ("ES", "es"), ("fr", "en")])
def test_the_tutors_limitation_is_said_in_the_teaching_language(language, expected) -> None:
    assert limitation(language) == LIMITATIONS[expected]
