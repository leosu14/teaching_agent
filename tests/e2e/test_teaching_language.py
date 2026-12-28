"""An assignment's teaching language: what its lessons, exercises and feedback are written in.

It is the assignment's own value, fixed at creation and copied to each learner's goal; the lesson request made from that
goal carries it to every stage. An assignment without one (all of them, before the field existed) teaches each learner
in their own profile's language, as it always did."""

from __future__ import annotations

import json
from datetime import timedelta, timezone

import pytest

from app.providers.search.mock import MockSearchProvider
from app.schemas.assignment import ClassAssignment
from app.schemas.common import utcnow
from app.schemas.learner import LearnerPreferences, LearnerProfileInput, stable_id
from app.schemas.learning_cycle import CycleStatus, StartLearningCycle
from app.storage.orm import ClassAssignmentRow
from tests.e2e.test_class_assignments_api import B, World, assignment_body, teacher, world  # noqa: F401
from tests.learning_cycle_fixtures import LEARNER, ScriptedLearner, answer

LANGUAGE_KEYS = ("language", "language_of_instruction")
LESSON_STAGES = {"knowledge_diagnostic", "curriculum_planner", "teacher", "content_reviewer", "teaching_session"}


@pytest.fixture
def any_source(monkeypatch):
    """The mock search only knows English pages and filters by language, which the real search is not sent."""
    search = MockSearchProvider.search

    async def unfiltered(self, request, *args, **kw):
        return await search(self, request.model_copy(update={"language": None}), *args, **kw)

    monkeypatch.setattr(MockSearchProvider, "search", unfiltered)


def prefer(w: World, language: str, learner_id: str = LEARNER) -> None:
    w.c.learner_service.upsert(learner_id, LearnerProfileInput(
        preferences=LearnerPreferences(language_of_instruction=language)))


def languages(value) -> set[str]:
    """Every teaching language named in an agent's input (a source's own language is not one)."""
    if isinstance(value, list):
        return set().union(*map(languages, value))
    if not isinstance(value, dict):
        return set()
    found = {v for k, v in value.items() if k in LANGUAGE_KEYS and isinstance(v, str)}
    return found.union(*(languages(v) for k, v in value.items() if k not in ("research", "sources", "candidates")))


def sent(env) -> dict[str, set[str]]:
    by_agent: dict[str, set[str]] = {}
    for request in env.llm.requests:
        by_agent.setdefault(request.agent_id, set()).update(languages(request.input_payload or {}))
    return by_agent


def assign(w: World, **kw) -> dict:
    """The assignment, as the only open goal: the learner's own is paused, so the next lesson is the assignment's."""
    with w.client() as a:
        made = w.create(a, utcnow() + timedelta(days=7), **kw)
        for goal in w.c.curriculum_service.goals(LEARNER):
            if "assignment_id" not in goal.metadata:
                assert a.patch(f"/goals/{goal.goal_id}", json={"status": "PAUSED"}).status_code == 200
    return made


async def start(env, key: str = "c1"):
    return await env.cycles.start(LEARNER, StartLearningCycle(idempotency_key=key))


def lesson_language(env, view) -> str:
    return env.container.task_service.get(view.steps[0].child_id).plan.lesson_request.language_of_instruction


# --- storing it ----------------------------------------------------------------------------------------------------


def test_an_assignment_keeps_its_teaching_language_and_gives_it_to_every_goal(world) -> None:  # noqa: F811
    prefer(world, "en", B)
    with world.client() as a:
        made = world.create(a, utcnow() + timedelta(days=7), teaching_language="es")
        aid = made["assignment_id"]
        assert made["teaching_language"] == "es"
        assert world.detail(a, aid)["assignment"]["teaching_language"] == "es"
        [mine] = a.get(f"/learners/{LEARNER}/assignments").json()
        assert mine["teaching_language"] == "es"
        assert {world.assigned_goal(x, aid).metadata["teaching_language"] for x in (LEARNER, B)} == {"es"}
        # fixed, like the targets
        changed = a.patch(f"/classes/{world.class_id}/assignments/{aid}", json={"teaching_language": "en"},
                          headers=teacher(world.auth))
        assert changed.status_code == 422
        a.patch(f"/classes/{world.class_id}/assignments/{aid}", json={"title": "Past"}, headers=teacher(world.auth))
        assert world.detail(a, aid)["assignment"]["teaching_language"] == "es"
        assert world.assigned_goal(LEARNER, aid).metadata["teaching_language"] == "es"
    # the learner's profile is theirs, and unchanged
    assert world.c.learner_service.get(B).preferences.language_of_instruction == "en"


@pytest.mark.parametrize("code", ["zh", "zh-CN", "fr", "ES", "klingon!!", ""])
def test_a_language_that_is_not_offered_is_refused(world, code) -> None:  # noqa: F811
    with world.client() as a:
        r = a.post(f"/classes/{world.class_id}/assignments", headers=teacher(world.auth),
                   json=assignment_body(utcnow() + timedelta(days=7), teaching_language=code))
        assert r.status_code == 422, r.text
        assert a.get(f"/classes/{world.class_id}/assignments", headers=teacher(world.auth)).json() == []


def test_a_late_joiner_gets_it_and_no_learner_can_change_it(world) -> None:  # noqa: F811
    late = "late-learner"
    world.c.learner_service.upsert(late, LearnerProfileInput(display_name="Late"))
    with world.client() as a:
        aid = world.create(a, utcnow() + timedelta(days=7), teaching_language="es")["assignment_id"]
    assert world.join(late).status_code == 201
    goal = world.assigned_goal(late, aid)
    assert goal.metadata["teaching_language"] == "es"
    with world.client(late) as x:
        assert x.patch(f"/goals/{goal.goal_id}", json={"metadata": {"teaching_language": "en"}}).status_code == 409
        # after leaving, the goal is the learner's to edit, but not what it was assigned in
        assert x.delete(f"/classes/{world.class_id}/learners/{late}").status_code == 204
        r = x.patch(f"/goals/{goal.goal_id}", json={"metadata": {"teaching_language": "en", "note": "mine"}})
        assert r.status_code == 200, r.text
        kept = world.c.curriculum_service.goal(goal.goal_id).metadata
        assert (kept["teaching_language"], kept["note"], kept["assignment_id"]) == ("es", "mine", aid)
        # nor can a goal of their own claim one
        own = x.post(f"/learners/{late}/goals", json={"title": "Mine", "domain": "spanish",
                     "target_concepts": ["es.preterite"], "metadata": {"teaching_language": "es", "note": "ok"}})
        assert own.status_code == 201, own.text
        [stored] = [g for g in world.c.curriculum_service.goals(late) if g.title == "Mine"]
        assert stored.metadata.get("note") == "ok" and "teaching_language" not in stored.metadata


def test_repeating_a_create(world) -> None:  # noqa: F811
    due = utcnow() + timedelta(days=7)
    url = f"/classes/{world.class_id}/assignments"
    with world.client() as a:
        def post(**kw):
            return a.post(url, json=assignment_body(due, **kw), headers=teacher(world.auth))

        first, again = post(teaching_language="es"), post(teaching_language="es")
        assert (first.status_code, again.status_code) == (201, 200)
        assert first.json()["assignment_id"] == again.json()["assignment_id"]
        other = post(teaching_language="en")  # other content: another assignment
        assert other.status_code == 201 and other.json()["assignment_id"] != first.json()["assignment_id"]
        # under a key, another language is another assignment's key
        assert post(idempotency_key="k", teaching_language="es").status_code == 201
        assert post(idempotency_key="k", teaching_language="en").status_code == 409
        assert post(idempotency_key="k").status_code == 409


# --- records from before it existed --------------------------------------------------------------------------------


def test_an_assignment_without_one_is_stored_and_identified_as_before(world) -> None:  # noqa: F811
    due = utcnow() + timedelta(days=7)
    with world.client() as a:
        made = world.create(a, due)
        aid = made["assignment_id"]
        assert made["teaching_language"] is None
        assert "teaching_language" not in world.assigned_goal(LEARNER, aid).metadata
        with world.c._sessions() as db:
            body = json.loads(db.get(ClassAssignmentRow, aid).body)
        assert "teaching_language" not in body  # so the version before this field can still read it
        assert ClassAssignment.model_validate(body).teaching_language is None
        a.patch(f"/classes/{world.class_id}/assignments/{aid}", json={"title": "Past"}, headers=teacher(world.auth))
        with world.c._sessions() as db:
            assert "teaching_language" not in json.loads(db.get(ClassAssignmentRow, aid).body)
    # the id a request without a key gets: derived from its content, exactly as it was before the field existed
    body = assignment_body(due)
    before = {"title": body["title"], "description": body["description"], "domain": "spanish", "framework_id": None,
              "target_level": None, "topics": ["preterite"],
              "due_at": due.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}
    key = stable_id("asgreq", *(f"{k}={before[k]}" for k in sorted(before)))
    assert aid == stable_id("asg", world.class_id, key)


async def test_without_one_each_learner_is_taught_in_their_own_language(world, any_source) -> None:  # noqa: F811
    prefer(world, "es")
    assign(world)
    view = await start(world.env)
    assert view.language == lesson_language(world.env, view) == "es"
    view = await answer(world.env, view, ScriptedLearner(prefix="a"))
    assert view.status == CycleStatus.COMPLETED
    assert set().union(*sent(world.env).values()) == {"es"}


# --- the language of every stage -----------------------------------------------------------------------------------


@pytest.mark.parametrize("assigned,profile", [("es", "en"), ("en", "es")])
async def test_every_stage_is_told_the_assignments_language_and_no_other(world, any_source, assigned, profile) -> None:  # noqa: F811
    prefer(world, profile)
    assign(world, teaching_language=assigned)
    env = world.env
    view = await start(env)
    assert view.language == lesson_language(env, view) == assigned
    view = await answer(env, view, ScriptedLearner(prefix="a"))
    assert view.status == CycleStatus.COMPLETED and view.language == assigned
    tasks = env.container.task_service
    evaluation = await tasks.start_evaluation(view.steps[0].child_id, user_id=LEARNER)
    await tasks.submit_answers(evaluation.task_id, {"answers": [
        {"question_id": q["question_id"], "answer": q["choices"][0] if q["kind"] == "multiple_choice" else "No sé"}
        for q in evaluation.waiting.prompt["questions"]]})
    seen = sent(env)
    assert LESSON_STAGES | {"learner_evaluation"} <= set(seen), sorted(seen)
    for agent in LESSON_STAGES:
        assert seen[agent] == {assigned}, agent
    assert set().union(*seen.values()) == {assigned}, seen
    reading = env.container.lesson_reading.reading(view.steps[0].child_id)
    assert reading.language == assigned
    assert env.container.learner_service.get(LEARNER).preferences.language_of_instruction == profile


async def test_a_lesson_keeps_its_language_when_the_profile_changes_and_the_process_restarts(world, any_source) -> None:  # noqa: F811
    assign(world, teaching_language="es", topics=["preterite", "subjunctive"])
    view = await start(world.env)
    assert view.prompt.kind == "DIAGNOSTIC_QUESTIONS"
    prefer(world, "fr")  # while the lesson waits
    env = world.env.reopen()
    view = await answer(env, await env.cycles.get(view.cycle_id), ScriptedLearner(prefix="a"))
    assert view.status == CycleStatus.COMPLETED and view.language == "es"
    assert set().union(*sent(env).values()) == {"es"}
    later = await start(env, "c2")  # and so does what follows it on the same goal
    assert later.language == "es" and set().union(*sent(env).values()) == {"es"}


async def test_a_lesson_without_an_assignment_keeps_the_language_it_was_requested_in(world) -> None:  # noqa: F811
    env = world.env
    view = await start(env)
    prefer(world, "es")
    view = await answer(env, view, ScriptedLearner(prefix="a"))
    assert view.status == CycleStatus.COMPLETED and view.language == "en"
    assert set().union(*sent(env).values()) == {"en"}
