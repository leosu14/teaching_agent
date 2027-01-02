"""A teacher's workspace allowance and a student's own (app/services/plans.py): who pays for assigned work, one assigned
lesson for a whole class, and the fair use of one student."""

from __future__ import annotations

import pytest

from app.observability.budget import BudgetExceededError
from app.schemas.assignment import AssignmentStatus
from app.schemas.plans import Allowance, UsageKind, UsageState
from app.schemas.task import Task
from app.services.budgets import PlanAllowanceExhausted
from app.services.plans import Charge
from app.storage.db import create_db, dispose
from app.storage.repositories import SqlAssignmentRepository, SqlClassRepository, SqlGoalRepository
from tests.plan_fixtures import Clock, assign, give, goal_of, plan_service, race_for_one_lesson
from tests.unit.test_plans import speak, spending

LESSON, TUTORING, EVALUATION = UsageKind.LESSON, UsageKind.TUTORING, UsageKind.EVALUATION
CLASS = [f"s{i:02}" for i in range(20)]


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def sessions(tmp_path):
    s = create_db(f"sqlite:///{tmp_path / 'plans.db'}")
    yield s
    dispose(s)


@pytest.fixture
def make(sessions, tmp_path, clock):
    return lambda **limits: plan_service(sessions, tmp_path, clock, **limits)


def used(plans, who: str) -> dict[str, tuple[int, int]]:
    return {a.key.value: (a.used, a.reserved) for a in plans.my_plan(who).allowances}


def share(plans, teacher: str, student: str) -> dict[str, int]:
    [row] = plans.workspace_usage(teacher, {student: student}).students
    return {a.key: a.used + a.reserved for a in row.allowances}


def lesson(plans, student: str, *, assignment: str = "a1", concept: str = "c1") -> Charge:
    return plans.charge(student, student, goal_of(assignment, student), concept)


def tutor(plans, student: str, *refs: str, assignment: str = "a1") -> None:
    for ref in refs:
        with plans.counted(plans.charge(student, student, goal_of(assignment, student)), TUTORING, f"{student}:{ref}"):
            pass


# --- who pays --------------------------------------------------------------------------------------------------------


def test_only_what_a_teacher_assigned_to_a_student_of_their_class_is_the_teachers(make, sessions, clock) -> None:
    plans = make()
    room = assign(sessions, clock, "tom", "ana", "ben")
    assign(sessions, clock, "eva", "cho", name="a2")
    assert plans.charge("ana", "ana", goal_of("a1", "ana"), "c1") == Charge("tom", "ana", "a1:c1")
    assert plans.charge("ana", "ana", goal_of("a1", "ana")) == Charge("tom", "ana")
    for goal in (None, "goal:own", goal_of("a1", "ben"), goal_of("a2", "cho"), goal_of("a2", "ana")):
        assert plans.charge("ana", "ana", goal, "c1") == Charge("ana")  # independent, or someone else's goal
    assert plans.charge("cho", "cho", goal_of("a2", "cho")).payer == "eva"
    goals = SqlGoalRepository(sessions, clock)
    mine = goals.get(goal_of("a1", "ana"))
    for change in ({"target_concepts": ["c1", "c2"]}, {"target_level": "B2"}, {"domain": "physics"}):
        goals.save(mine.model_copy(update=change))  # no longer what was assigned
        assert plans.charge("ana", "ana", goal_of("a1", "ana"), "c1") == Charge("ana")
    goals.save(mine)
    SqlClassRepository(sessions).remove(room, "ana", clock())
    assert plans.charge("ana", "ana", goal_of("a1", "ana"), "c1") == Charge("ana")  # left the class
    SqlAssignmentRepository(sessions, clock).update(
        "a1", lambda a: a.model_copy(update={"status": AssignmentStatus.CANCELLED}))
    assert plans.charge("ben", "ben", goal_of("a1", "ben"), "c1") == Charge("ben")  # cancelled


def test_assigned_and_independent_work_never_use_each_others_allowance(make, sessions, clock) -> None:
    plans = make(free={"tutoring_actions": 2}, student={})
    assign(sessions, clock, "tom", "ana")
    tutor(plans, "ana", "1", "2")
    assert used(plans, "ana")["tutoring_actions"] == (0, 0) and used(plans, "tom")["tutoring_actions"] == (2, 0)
    with pytest.raises(PlanAllowanceExhausted) as full:
        tutor(plans, "ana", "3")
    assert (full.value.source, full.value.payer) == ("workspace", "tom")
    assert used(plans, "ana")["tutoring_actions"] == (0, 0)  # it did not move to the student's own allowance
    plans.set_plan("ana", "pro", source="admin")
    with pytest.raises(PlanAllowanceExhausted):  # nor does the student's own plan change the teacher's
        tutor(plans, "ana", "3")
    for ref in ("x", "y"):
        plans.hold("ana", TUTORING, ref)  # independent practice goes on
    assert used(plans, "ana")["tutoring_actions"] == (0, 2) and used(plans, "tom")["tutoring_actions"] == (2, 0)
    plans.hold("tom", LESSON, "mine")  # a teacher's own lesson is in the same allowance
    assert used(plans, "tom")["lessons"] == (0, 1)


# --- one assigned lesson for a class ---------------------------------------------------------------------------------


def test_one_lesson_assigned_to_twenty_students_is_one_lesson(make, sessions, clock) -> None:
    plans = make(free={"lessons": 1, "searches": 3}, student={})
    assign(sessions, clock, "tom", *CLASS)
    events = []
    for s in CLASS:
        plans.require_lesson_room(lesson(plans, s))
        events.append(plans.hold(lesson(plans, s), LESSON, f"task-{s}", task_id=f"task-{s}")[0])
    assert used(plans, "tom")["lessons"] == (0, 1)
    for e in events:
        plans._repo.finish(UsageState.USED, e)
    assert used(plans, "tom")["lessons"] == (1, 0)
    [month] = plans.history("tom", 1)
    assert month.usage.lessons == 1 and all(plans.history(s, 1) == [] for s in CLASS)
    for call in (plans.require_lesson_room, lambda c: plans.hold(c, LESSON, "other")):
        with pytest.raises(PlanAllowanceExhausted) as full:  # another assigned lesson is another one
            call(lesson(plans, "s00", concept="c2"))
        assert (full.value.allowance, full.value.source) == (Allowance.LESSONS, "workspace")
    clock.forward(days=30)
    late = "late"  # a student who joins next month still shares it
    give(sessions, clock, plans._classes.for_teacher("tom", None)[0].class_id, late)
    plans.hold(lesson(plans, late), LESSON, "task-late")
    assert used(plans, "tom")["lessons"] == (0, 0)


def test_the_place_is_given_back_only_when_no_students_lesson_is_left(make, sessions, clock) -> None:
    plans = make()
    assign(sessions, clock, "tom", "ana", "ben")
    a, _ = plans.hold(lesson(plans, "ana"), LESSON, "ta")
    b, _ = plans.hold(lesson(plans, "ben"), LESSON, "tb")
    plans._repo.finish(UsageState.RELEASED, a)
    assert used(plans, "tom")["lessons"] == (0, 1)
    plans._repo.finish(UsageState.RELEASED, b)
    assert used(plans, "tom")["lessons"] == (0, 0)
    assert plans.hold(lesson(plans, "ana"), LESSON, "ta") == (a, True)  # resumed
    assert used(plans, "tom")["lessons"] == (0, 1) and share(plans, "tom", "ana")["lessons"] == 1
    plans._repo.finish(UsageState.USED, b)  # it finished after all
    assert used(plans, "tom")["lessons"] == (1, 0)
    plans._repo.finish(UsageState.RELEASED, a)
    assert used(plans, "tom")["lessons"] == (1, 0)


def test_a_lesson_made_again_takes_a_place_the_class_shares(make, sessions, clock) -> None:
    plans = make(free={"lessons": 5}, student={"lessons": 2})
    assign(sessions, clock, "tom", "ana", "ben")
    for n in ("1", "2"):
        for s in ("ana", "ben"):
            plans.require_lesson_room(lesson(plans, s))
            plans._repo.finish(UsageState.USED, plans.hold(lesson(plans, s), LESSON, s + n)[0])
    assert used(plans, "tom")["lessons"] == (2, 0)
    assert (share(plans, "tom", "ana")["lessons"], share(plans, "tom", "ben")["lessons"]) == (2, 0)


def test_failed_lessons_resumed_later_are_not_free_repeats(make, sessions, clock) -> None:
    plans = make(free={"lessons": 5}, student={"lessons": 5})
    assign(sessions, clock, "tom", "ana")
    for state in (UsageState.RELEASED, UsageState.USED):  # three failures, then all three are resumed
        for n in range(3):
            plans._repo.finish(state, plans.hold(lesson(plans, "ana"), LESSON, f"t{n}")[0])
    assert used(plans, "tom")["lessons"] == (3, 0) and share(plans, "tom", "ana")["lessons"] == 3


def test_one_student_cannot_take_all_of_the_class_s_lessons(make, sessions, clock) -> None:
    plans = make(free={"lessons": 3}, student={"lessons": 2})
    assign(sessions, clock, "tom", "ana", "ben")
    for c in ("c1", "c2"):
        plans.hold(lesson(plans, "ana", concept=c), LESSON, f"ana-{c}")
    for call in (plans.require_lesson_room, lambda c: plans.hold(c, LESSON, "ana-c3")):
        with pytest.raises(PlanAllowanceExhausted) as full:
            call(lesson(plans, "ana", concept="c3"))
        assert (full.value.allowance, full.value.source, full.value.limit) == (Allowance.LESSONS, "student_limit", 2)
    assert used(plans, "tom")["lessons"] == (0, 2)
    plans.hold(lesson(plans, "ben", concept="c3"), LESSON, "ben-c3")
    plans.hold(lesson(plans, "ana", concept="c3"), LESSON, "ana-c3")  # joining what another student started is free
    assert used(plans, "tom")["lessons"] == (0, 3) and share(plans, "tom", "ana")["lessons"] == 2


def test_when_the_version_that_took_the_place_fails_another_one_has_it(make, sessions, clock) -> None:
    plans = make()
    assign(sessions, clock, "tom", "ana", "ben")
    a, _ = plans.hold(lesson(plans, "ana"), LESSON, "ta")
    b, _ = plans.hold(lesson(plans, "ben"), LESSON, "tb")

    def takers() -> dict[str, bool]:
        return {e.event_id: not e.joined for e in plans._repo.events(plans.account("tom").user_id)
                if e.kind == LESSON and e.state != UsageState.RELEASED}

    plans._repo.finish(UsageState.RELEASED, a)
    plans.hold(lesson(plans, "ana"), LESSON, "ta")
    assert takers() == {a: False, b: True}  # so its speech and searches are still the workspace's
    assert (share(plans, "tom", "ana")["lessons"], share(plans, "tom", "ben")["lessons"]) == (0, 1)
    plans._repo.finish(UsageState.USED, a)
    plans._repo.finish(UsageState.RELEASED, b)
    assert takers() == {a: True} and used(plans, "tom")["lessons"] == (1, 0)
    assert (share(plans, "tom", "ana")["lessons"], share(plans, "tom", "ben")["lessons"]) == (1, 0)


def test_a_place_taken_back_belongs_to_the_student_who_takes_it(make, sessions, clock) -> None:
    plans = make()
    assign(sessions, clock, "tom", "ana", "ben")
    event, _ = plans.hold(plans.charge("ana", "ana", goal_of("a1", "ana")), EVALUATION, "same name")
    plans._repo.finish(UsageState.RELEASED, event)
    plans.hold(plans.charge("ben", "ben", goal_of("a1", "ben")), EVALUATION, "same name")
    plans._repo.finish(UsageState.USED, event)
    assert (share(plans, "tom", "ana")["tutoring_actions"], share(plans, "tom", "ben")["tutoring_actions"]) == (0, 1)


def test_a_class_asking_for_one_lesson_at_once_takes_one_place(make, sessions, clock) -> None:
    race_for_one_lesson(make(), sessions, clock)


# --- fair use and provider spending ----------------------------------------------------------------------------------


def test_one_student_cannot_use_up_the_workspace(make, sessions, clock) -> None:
    plans = make(free={"tutoring_actions": 5}, student={"tutoring_actions": 2})
    assign(sessions, clock, "tom", "ana", "ben")
    assign(sessions, clock, "tom", "ana", name="b1")
    tutor(plans, "ana", "1")
    tutor(plans, "ana", "2", assignment="b1")  # one share, whichever of the teacher's classes it is in
    with pytest.raises(PlanAllowanceExhausted) as full:
        tutor(plans, "ana", "3")
    assert (full.value.source, full.value.limit) == ("student_limit", 2) and "fair-use" in str(full.value)
    tutor(plans, "ben", "1", "2")
    usage = plans.workspace_usage("tom", {"ben": "Ben", "ana": "Ana"})
    assert [(s.display_name, s.allowances[0].used) for s in usage.students] == [("Ana", 2), ("Ben", 2)]
    plans.hold("tom", EVALUATION, "x")
    usage = plans.workspace_usage("tom", {"ben": "Ben"})  # Ana left
    assert (usage.teacher_tutoring_actions, usage.other_students_tutoring_actions) == (1, 2)
    assert used(plans, "tom")["tutoring_actions"] == (4, 1)  # the parts add up
    clock.forward(days=30)
    tutor(plans, "ana", "4")
    plans.set_plan("tom", "pro", source="admin")
    assert share(plans, "tom", "ana")["tutoring_actions"] == 1


def test_only_the_first_version_of_an_assigned_lesson_uses_speech_and_searches(make, sessions, clock) -> None:
    plans = make(free={"speech_characters": 100, "max_class_copies_cost_usd": 0.03}, student={})
    assign(sessions, clock, "tom", "ana", "ben")
    def task(s: str) -> Task:
        return Task(task_id=f"t-{s}", user_id=s, learner_id=s, request="r")

    accounts = {}
    for s in ("ana", "ben"):
        plans.hold(lesson(plans, s), LESSON, f"t-{s}", task_id=f"t-{s}")
        accounts[s] = spending(plans, sessions, clock, s, session_id=s)
        accounts[s].account_scope = plans.task_scope(task(s))
    SqlClassRepository(sessions).remove(plans._classes.for_teacher("tom", None)[0].class_id, "ana", clock())
    speak(accounts["ana"], "e1", 100)  # still the teacher's: it was counted there when it began
    assert used(plans, "tom")["speech_characters"][0] + used(plans, "tom")["speech_characters"][1] == 100
    speak(accounts["ben"], "e2", 100)
    speak(accounts["ben"], "e3", 100)
    assert used(plans, "tom")["speech_characters"] == (100, 0)
    speak(accounts["ben"], "e4", 1)
    with pytest.raises(BudgetExceededError) as over:
        speak(accounts["ben"], "e5", 1)
    assert over.value.scope == "copies"
    assert used(plans, "ana")["speech_characters"] == used(plans, "ben")["speech_characters"] == (0, 0)
    report = plans.report("2026-11")
    assert report["class_copies"]["speech_characters"] == 201 and report["plans"]["free"]["active_accounts"] == 1


def test_a_students_hidden_cost_ceiling_binds_them_alone(make, sessions, clock) -> None:
    plans = make(student={"max_provider_cost_usd": 0.01})
    assign(sessions, clock, "tom", "ana", "ben")
    accounts = {s: spending(plans, sessions, clock, Charge("tom", s), session_id=s) for s in ("ana", "ben")}
    speak(accounts["ana"], "e1", 1)
    with pytest.raises(BudgetExceededError) as over:
        speak(accounts["ana"], "e2", 1)
    assert over.value.scope == "student" and "ana" not in str(over.value)
    speak(accounts["ben"], "e3", 1)
