"""Monthly allowances over whole lessons, evaluations, teaching sessions and learning cycles, on mock providers."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from app.providers.llm.mock import MockLLMProvider
from app.providers.llm.mock_responders import default_responders
from app.schemas.assessment import AttemptSubmission, RegisterAssessmentItem
from app.schemas.artifact import ArtifactType
from app.schemas.audio import NarrationResult, PresentationTimeline
from app.schemas.learning_cycle import CycleStatus, StartLearningCycle
from app.schemas.plans import Allowance, account_month_scope, period_of
from app.schemas.task import TaskStatus, TaskView
from app.schemas.teaching import LearnerInput, StartTeachingSession
from app.services.budgets import PlanAllowanceExhausted
from app.services.container import build_container
from app.services.learning_cycles import PLAN_FAILURE_MESSAGE
from app.services.teaching import TeacherUnavailable
from tests.conftest import LEARNER, add_demo_learner, answers_for, evaluation_answers_for, run_lesson
from tests.integration.test_resume import SimulatedCrash, crash_after
from tests.learning_cycle_fixtures import LEARNER as CYCLE_LEARNER
from tests.learning_cycle_fixtures import ScriptedLearner, answer
from tests.plan_fixtures import plan_settings, plans_file

USER = "u1"


@pytest.fixture
def make(tmp_path):
    made = []

    def build(*, clock=None, llm=None, observers=(), **limits):
        kw = {"clock": clock} if clock is not None else {}
        c = build_container(plan_settings(tmp_path, **limits),
                            llm_providers={"mock": llm or MockLLMProvider(default_responders())},
                            observers=observers, **kw)
        made.append(c)
        return c

    yield build
    for c in made:
        c.close()


def usage(c, user: str = USER) -> dict[str, tuple[int, int]]:
    return {a.key.value: (a.used, a.reserved) for a in c.plans.my_plan(user).allowances}


def states(c, user: str = USER) -> list[tuple[str, str]]:
    return [(e.kind.value, e.state.value) for e in c.plans._repo.events(c.plans.account(user).user_id)]


async def test_a_lesson_and_its_evaluation_are_counted_with_what_they_spent(make) -> None:
    c = make()
    lesson = await run_lesson(c)
    assert lesson.status == TaskStatus.COMPLETED, lesson.errors
    entries = c.spend.entries(task_id=lesson.task_id)
    spent = {m: sum(e.charged.get(m, 0) for e in entries) for m in ("tts_characters", "search_requests")}
    assert all(spent.values())
    assert not any(e.capability == "image" for e in entries)  # lessons are planned without AI images
    assert usage(c) == {"lessons": (1, 0), "tutoring_actions": (0, 0),
                        "speech_characters": (spent["tts_characters"], 0), "searches": (spent["search_requests"], 0)}

    evaluation = await c.task_service.start_evaluation(lesson.task_id, user_id=USER)
    assert usage(c)["tutoring_actions"] == (0, 1)  # held while it waits for its answers
    evaluation = await c.task_service.submit_answers(evaluation.task_id, evaluation_answers_for(evaluation))
    assert evaluation.status == TaskStatus.COMPLETED and usage(c)["tutoring_actions"] == (1, 0)

    # Every provider attempt of the account is in its month: the counters equal the ledger's entries.
    entries += c.spend.entries(task_id=evaluation.task_id)
    scope = account_month_scope(c.plans.account(USER).user_id, period_of(c.plans._repo.now()))
    assert all(scope in e.scope_keys for e in entries)
    totals = c.spend.totals([scope])[scope]
    assert totals["llm_tokens"].settled == sum(e.charged.get("llm_tokens", 0) for e in entries) > 0
    assert totals["cost_microusd"].settled == sum(e.charged.get("cost_microusd", 0) for e in entries)
    report = c.plans.report(period_of(c.plans._repo.now()))
    assert report["lessons"]["finished"] == 1 and report["plans"]["free"]["totals"]["lessons"] == 1
    assert report["lessons"]["mock_requests"] > 0  # the report says that these figures are no measurement


async def test_a_lesson_past_the_allowance_creates_nothing(make) -> None:
    c = make(free={"lessons": 1})
    await run_lesson(c)
    before = len(c.task_service.list_for_learner(LEARNER["learner_id"]))
    with pytest.raises(PlanAllowanceExhausted):
        await c.task_service.create_and_run(request=LEARNER["request"], learner_id=LEARNER["learner_id"], user_id=USER)
    with pytest.raises(PlanAllowanceExhausted):
        c.task_service.enqueue_task(request=LEARNER["request"], learner_id=LEARNER["learner_id"], user_id=USER)
    assert len(c.task_service.list_for_learner(LEARNER["learner_id"])) == before
    c.plans.set_plan(USER, "pro", source="admin")
    task, job = c.task_service.enqueue_task(request=LEARNER["request"], learner_id=LEARNER["learner_id"], user_id=USER)
    assert job is not None and usage(c)["lessons"] == (1, 1)


async def test_a_repeated_lesson_request_counts_once(make) -> None:
    c = make(free={"lessons": 1})
    add_demo_learner(c)
    ask = dict(request=LEARNER["request"], learner_id=LEARNER["learner_id"], user_id=USER, idempotency_key="k")
    first, _ = c.task_service.enqueue_task(**ask)
    assert c.task_service.enqueue_task(**ask)[0].task_id == first.task_id and usage(c)["lessons"] == (0, 1)


async def test_a_failed_lesson_gives_its_place_back_and_resuming_it_takes_one(make) -> None:
    def broken(*args):
        raise RuntimeError("the teacher model is broken")

    c = make(free={"lessons": 1}, llm=MockLLMProvider({**default_responders(), "teacher": broken}))
    task = await run_lesson(c)
    assert task.status == TaskStatus.FAILED
    assert usage(c)["lessons"] == (0, 0) and usage(c)["searches"][0] > 0  # what it spent stays counted
    ok = make()  # the same database, a working model
    other, _ = ok.task_service.enqueue_task(request=LEARNER["request"], learner_id=LEARNER["learner_id"], user_id=USER)
    ok.task_service.enqueue_task(request=LEARNER["request"], learner_id=LEARNER["learner_id"], user_id=USER)
    with pytest.raises(PlanAllowanceExhausted):
        ok.task_service.enqueue_resume(task.task_id)
    with pytest.raises(PlanAllowanceExhausted):
        await ok.task_service.resume(task.task_id)
    assert ok.task_service.cancel(other.task_id).status == TaskStatus.CANCELLED  # never started: its place is free
    assert usage(ok)["lessons"] == (0, 1)
    task = await ok.task_service.resume(task.task_id)
    assert task.status == TaskStatus.COMPLETED and usage(ok)["lessons"] == (1, 1)


async def test_cancelling_a_lesson_that_already_cost_something_does_not_give_it_back(make) -> None:
    c = make()
    add_demo_learner(c)
    task = await c.task_service.create_and_run(request=LEARNER["request"], learner_id=LEARNER["learner_id"],
                                               user_id=USER)
    assert task.status == TaskStatus.WAITING and c.spend.entries(task_id=task.task_id)
    assert c.task_service.cancel(task.task_id).status == TaskStatus.CANCELLED
    assert usage(c)["lessons"] == (1, 0)


async def test_speech_that_does_not_fit_is_left_out_and_the_lesson_completes(make) -> None:
    c = make(free={"speech_characters": 300})
    lesson = await run_lesson(c)
    assert lesson.status == TaskStatus.COMPLETED, lesson.errors
    used, reserved = usage(c)["speech_characters"]
    assert 0 < used <= 300 and reserved == 0 and usage(c)["lessons"] == (1, 0)
    done = {a.type: a for a in c.task_service.artifacts(lesson.task_id)}
    narrated = [a for a in c.task_service.artifacts(lesson.task_id) if a.type == ArtifactType.AUDIO_ASSET]
    assert narrated and ArtifactType.PRESENTATION in done and ArtifactType.VIDEO in done
    result = NarrationResult.model_validate(lesson.workflow.node_states["synthesize_audio"].output)
    assert result.status == "partial" and {f.reason for f in result.failures} == {
        "this month's speech allowance is used up"}
    timeline = PresentationTimeline.model_validate(
        json.loads(c.artifacts.read(done[ArtifactType.PRESENTATION_TIMELINE].artifact_id)))
    assert len(timeline.segments) == len(result.assets)
    assert timeline.missing_segments == [f.segment_id for f in result.failures]


async def test_a_lesson_stopped_by_the_search_allowance_says_so_and_can_be_resumed(make) -> None:
    c = make(free={"searches": 2})
    lesson = await run_lesson(c)
    assert lesson.status == TaskStatus.FAILED
    [error] = TaskView.of(lesson).errors
    assert error.category == "PlanAllowanceExhausted" and "this month's allowance of the plan" in error.message
    assert usage(c)["lessons"] == (0, 0) and usage(c)["searches"] == (2, 0)
    lesson = await c.task_service.resume(lesson.task_id)  # it may not need a search any more; this one does
    assert TaskView.of(lesson).errors[-1].category == "PlanAllowanceExhausted" and usage(c)["lessons"] == (0, 0)
    with pytest.raises(PlanAllowanceExhausted) as full:
        await run_lesson(c)
    assert full.value.allowance == Allowance.SEARCHES
    c.plans.set_plan(USER, "pro", source="admin")
    assert (await c.task_service.resume(lesson.task_id)).status == TaskStatus.COMPLETED
    assert usage(c)["lessons"] == (1, 0)


async def test_a_worker_that_dies_keeps_the_place_until_the_sweeper_settles_it(make, monkeypatch) -> None:
    from app.schemas.common import utcnow

    c = make()
    monkeypatch.setattr(c.task_service.plans, "task_ended", lambda task: (_ for _ in ()).throw(RuntimeError("db")))
    lesson = await run_lesson(c)
    assert lesson.status == TaskStatus.COMPLETED and usage(c)["lessons"] == (0, 1)  # not settled; the lesson is fine
    c.task_worker.sweep()
    assert usage(c)["lessons"] == (0, 1)  # too recent to judge
    later = make(clock=lambda: utcnow() + timedelta(minutes=11))
    assert later.task_worker.sweep().usage_settled == 1
    assert usage(later)["lessons"] == (1, 0) and states(later) == [("lesson", "used")]


async def test_an_interrupted_lesson_holds_one_place_and_ends_with_one(make) -> None:
    c = make(observers=[crash_after("plan")])
    with pytest.raises(SimulatedCrash):
        await run_lesson(c)
    assert usage(c)["lessons"] == (0, 1)
    d = make()
    [task] = d.task_service.list_for_learner(LEARNER["learner_id"])
    assert (await d.task_service.resume(task.task_id)).status == TaskStatus.COMPLETED
    assert usage(d)["lessons"] == (1, 0) and states(d) == [("lesson", "used")]


async def test_the_same_request_after_its_lesson_was_deleted_is_counted_again(make) -> None:
    c = make(free={"lessons": 2})
    ask = dict(request=LEARNER["request"], learner_id=LEARNER["learner_id"], user_id=USER, idempotency_key="k")
    for used in (1, 2):
        add_demo_learner(c)
        task, _ = c.task_service.enqueue_task(**ask)
        await c.task_worker.drain()
        task = c.task_service.get(task.task_id)
        while task.status == TaskStatus.WAITING:
            task = await c.task_service.submit_assessment(task.task_id, answers_for(task))
        assert task.status == TaskStatus.COMPLETED and usage(c)["lessons"] == (used, 0)
        c.learner_deletion.delete(LEARNER["learner_id"])
    add_demo_learner(c)
    with pytest.raises(PlanAllowanceExhausted):
        c.task_service.enqueue_task(**ask)


async def test_cancelling_a_failed_lesson_does_not_take_its_place_again(make) -> None:
    def broken(*args):
        raise RuntimeError("the teacher model is broken")

    c = make(llm=MockLLMProvider({**default_responders(), "teacher": broken}))
    task = await run_lesson(c)
    assert task.status == TaskStatus.FAILED and c.spend.entries(task_id=task.task_id)
    assert c.task_service.cancel(task.task_id).status == TaskStatus.CANCELLED
    assert usage(c)["lessons"] == (0, 0)


async def test_a_lesson_that_was_never_queued_gives_its_place_back_and_running_it_takes_one(make, monkeypatch) -> None:
    from app.schemas.common import utcnow

    c = make(free={"lessons": 1})
    add_demo_learner(c)
    with monkeypatch.context() as m:
        m.setattr(c.task_service, "_enqueue", lambda *a: (_ for _ in ()).throw(OSError("db")))
        with pytest.raises(OSError):
            c.task_service.enqueue_task(request=LEARNER["request"], learner_id=LEARNER["learner_id"], user_id=USER)
    assert usage(c)["lessons"] == (0, 1)
    later = make(free={"lessons": 1}, clock=lambda: utcnow() + timedelta(minutes=11))
    later.task_worker.sweep()
    assert usage(later)["lessons"] == (0, 0)
    [stale] = later.task_service.list_for_learner(LEARNER["learner_id"])
    other, _ = later.task_service.enqueue_task(request=LEARNER["request"], learner_id=LEARNER["learner_id"],
                                               user_id=USER)
    for again in (later.task_service.run, later.task_service.resume):
        with pytest.raises(PlanAllowanceExhausted):
            await again(stale.task_id)
    later.task_service.cancel(other.task_id)
    assert (await later.task_service.run(stale.task_id)).status == TaskStatus.WAITING
    assert usage(later)["lessons"] == (0, 1)


async def test_deleting_a_learners_data_keeps_the_usage_without_naming_them(make) -> None:
    c = make()
    await run_lesson(c)
    before = usage(c)
    c.learner_deletion.delete(LEARNER["learner_id"])
    assert usage(c) == before
    events = c.plans._repo.events(c.plans.account(USER).user_id)
    assert LEARNER["learner_id"] not in "".join(e.model_dump_json() for e in events)


# --- teaching sessions, graded answers and learning cycles -----------------------------------------------------------


@pytest.fixture
def teaching(teaching_lesson, tmp_path):
    from tests.teaching_fixtures import open_env

    template, task_id = teaching_lesson
    envs = []

    def open_with(**limits):
        env = open_env(tmp_path / "data", task_id, copy_from=template if not envs else None, plans_enabled=True,
                       plans_file=plans_file(tmp_path, **limits))
        envs.append(env)
        env.user = env.container.task_service.get(task_id).user_id
        return env

    yield open_with
    for env in envs:
        env.close()


async def test_a_session_and_each_input_are_one_action_and_a_repeat_is_none(teaching) -> None:
    env = teaching(free={"tutoring_actions": 3})
    c, user = env.container, env.user
    start = StartTeachingSession(idempotency_key="s")
    session = await env.service.start(env.lesson_task, start)
    await env.service.start(env.lesson_task, start)
    assert usage(c, user)["tutoring_actions"] == (1, 0)
    ask = LearnerInput(kind="question", answer="When do I use the preterite?", client_turn_id="q1")
    await env.service.submit(session.session_id, ask)
    assert (await env.service.submit(session.session_id, ask)).replayed
    wrong = LearnerInput(answer="no lo sé", client_turn_id="a1")
    await env.service.submit(session.session_id, wrong)
    assert usage(c, user)["tutoring_actions"] == (3, 0)
    turns = len(env.service.turns(session.session_id))
    with pytest.raises(PlanAllowanceExhausted) as full:
        await env.service.submit(session.session_id, LearnerInput(answer="hablé", client_turn_id="a2"))
    assert full.value.allowance == Allowance.TUTORING and len(env.service.turns(session.session_id)) == turns
    with pytest.raises(PlanAllowanceExhausted):
        await env.service.start(env.lesson_task, StartTeachingSession(idempotency_key="another"))
    await env.service.submit(session.session_id, LearnerInput(kind="stop", answer="stop", client_turn_id="x"))
    assert usage(c, user)["tutoring_actions"] == (3, 0)  # stopping is always possible


async def test_grading_that_fails_gives_the_action_back(teaching, monkeypatch) -> None:
    env = teaching()
    session = await env.service.start(env.lesson_task, StartTeachingSession(idempotency_key="s"))

    async def broken(request):
        raise TeacherUnavailable()

    with monkeypatch.context() as m:
        m.setattr(env.service._assessment, "assess", broken)
        with pytest.raises(TeacherUnavailable):
            await env.service.submit(session.session_id, LearnerInput(answer="hablé", client_turn_id="a1"))
    assert usage(env.container, env.user)["tutoring_actions"] == (1, 0)
    await env.service.submit(session.session_id, LearnerInput(answer="hablé", client_turn_id="a1"))
    assert usage(env.container, env.user)["tutoring_actions"] == (2, 0)


async def test_a_graded_attempt_is_one_evaluation_of_the_account_that_asked_for_the_lesson(teaching) -> None:
    env = teaching(free={"tutoring_actions": 1})
    c = env.container
    attempt = register_item(env)
    await c.assessment_service.submit_attempt("i1", attempt)
    assert (await c.assessment_service.submit_attempt("i1", attempt)).replayed
    assert states(c, env.user) == [("evaluation", "used")]
    with pytest.raises(PlanAllowanceExhausted):
        await c.assessment_service.submit_attempt("i1", attempt.model_copy(update={"attempt_id": "att-2"}))


def register_item(env) -> AttemptSubmission:
    c = env.container
    c.assessment_service.register(RegisterAssessmentItem.model_validate({"item": {
        "assessment_item_id": "i1", "lesson_id": env.lesson_task, "concept_id": "es.past_contrast",
        "prompt": "Ayer ...", "expected_answer": "hablé", "response_type": "SHORT_TEXT", "language": "es"}}))
    return AttemptSubmission(learner_id=c.task_service.get(env.lesson_task).learner_id, answer="hablé",
                             attempt_id="att-1")


async def test_an_attempt_named_like_an_evaluation_is_counted_on_its_own(teaching) -> None:
    env = teaching()
    c, attempt = env.container, register_item(env)
    evaluation = await c.task_service.start_evaluation(env.lesson_task, user_id=env.user)
    await c.assessment_service.submit_attempt("i1", attempt.model_copy(update={"attempt_id": evaluation.task_id}))
    assert usage(c, env.user)["tutoring_actions"] == (1, 1)


async def test_an_answer_graded_before_a_failure_is_counted(teaching, monkeypatch) -> None:
    env = teaching()
    c, attempt = env.container, register_item(env)
    with monkeypatch.context() as m:
        m.setattr(c.assessment_service, "_publish", lambda *a: (_ for _ in ()).throw(OSError("store down")))
        with pytest.raises(OSError):
            await c.assessment_service.submit_attempt("i1", attempt)
    assert usage(c, env.user)["tutoring_actions"] == (1, 0)
    assert (await c.assessment_service.submit_attempt("i1", attempt)).replayed
    assert usage(c, env.user)["tutoring_actions"] == (1, 0)


@pytest.fixture
def cycles(cycle_env_at, tmp_path):
    def open_at(stage: str, **limits):
        return cycle_env_at(stage, plans_enabled=True, plans_file=plans_file(tmp_path, **limits))

    return open_at


async def test_a_cycle_that_needs_a_lesson_is_refused_before_it_starts(cycles) -> None:
    env = cycles("base", free={"lessons": 0})
    with pytest.raises(PlanAllowanceExhausted):
        await env.cycles.start(CYCLE_LEARNER, StartLearningCycle(idempotency_key="c1"))
    assert await env.cycles.for_learner(CYCLE_LEARNER) == []  # nothing is left that would block another one


async def test_a_cycle_blocks_when_tutoring_runs_out_and_goes_on_with_a_larger_plan(cycles) -> None:
    env = cycles("session", free={"tutoring_actions": 1})
    [view] = await env.cycles.for_learner(CYCLE_LEARNER)
    view = await env.cycles.get(view.cycle_id)
    user = env.container.learning_cycle_service.cycle(view.cycle_id).user_id
    learner = ScriptedLearner(prefix="p")
    for _ in range(5):
        view = await env.cycles.respond(view.cycle_id, learner.respond(view.prompt))
        if view.status != CycleStatus.WAITING:
            break
    assert view.status == CycleStatus.BLOCKED
    assert (view.failure.category, view.failure.message) == ("PlanAllowanceExhausted", PLAN_FAILURE_MESSAGE)
    env.container.plans.set_plan(user, "pro", source="admin")
    view = await env.cycles.resume(view.cycle_id)
    assert view.status == CycleStatus.WAITING
    assert (await answer(env, view, learner)).status == CycleStatus.COMPLETED


async def test_a_cycle_whose_next_session_has_no_room_blocks_and_creates_it_later(cycles) -> None:
    env = cycles("diagnostic", free={"tutoring_actions": 0})
    [view] = await env.cycles.for_learner(CYCLE_LEARNER)
    view = await env.cycles.get(view.cycle_id)
    view = await answer(env, view, ScriptedLearner(prefix="d"), until="SESSION_QUESTION")
    assert view.status == CycleStatus.BLOCKED and view.failure.category == "PlanAllowanceExhausted"
    user = env.container.learning_cycle_service.cycle(view.cycle_id).user_id
    env.container.plans.set_plan(user, "pro", source="admin")
    view = await env.cycles.resume(view.cycle_id)
    assert view.prompt is not None and view.prompt.kind == "SESSION_QUESTION"
    assert ("tutoring", "used") in states(env.container, user)
