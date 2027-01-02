"""Plans for tests: a plans file with small limits, and the race both databases run."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config.plans import load_plans
from app.config.settings import Settings
from app.schemas.assignment import AssignmentLearner, ClassAssignment
from app.schemas.classroom import Classroom
from app.schemas.common import new_id
from app.schemas.identity import NewUser
from app.schemas.learner import LearningGoal
from app.schemas.plans import AllowanceFull, PlanId, UsageKind, UsageState, account_month_scope, period_of, student_ref
from app.services.identity import IdentityService
from app.services.plans import PlanService
from app.storage.identity import SqlIdentityRepository
from app.storage.plans import SqlPlanRepository
from app.storage.repositories import (
    SqlAssignmentRepository,
    SqlClassRepository,
    SqlGoalRepository,
    SqlSpendRepository,
    SqlTaskJobRepository,
    SqlTaskRepository,
)

ISSUER = "gateway"
FREE = {"lessons": 2, "tutoring_actions": 3, "speech_characters": 100000, "searches": 1000}
STUDENT = {"tutoring_actions": 2, "lessons": 1}  # one student's fair use of a Free workspace
PRO = {"lessons": 10, "tutoring_actions": 30, "speech_characters": 200000, "searches": 2000}


class Clock:
    """A process clock the test moves (SQLite: it is the database's too)."""

    def __init__(self, at: datetime = datetime(2026, 11, 20, 12, tzinfo=timezone.utc)) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at

    def forward(self, **kw) -> None:
        self.at += timedelta(**kw)


def plans_file(directory: Path, free: dict | None = None, pro: dict | None = None,
               student: dict | None = None) -> Path:
    def limits(d: dict) -> str:
        return "\n".join(f"{k} = {v}" for k, v in d.items() if v is not None)

    path = directory / "plans.toml"
    path.write_text(f"""
[features]
lesson_history = "available"
ppt_layouts = "available"
ai_images = "planned"
[plans.free]
status = "available"
features = ["lesson_history"]
[plans.free.limits]
{limits({**FREE, **(free or {})})}
[plans.free.student_limits]
{limits(STUDENT if student is None else student)}
[plans.pro]
status = "available"
features = ["lesson_history", "ppt_layouts", "ai_images"]
[plans.pro.limits]
{limits({**PRO, **(pro or {})})}
[plans.school]
status = "planned"
""", encoding="utf-8")
    return path


def plan_settings(directory: Path, *, free: dict | None = None, pro: dict | None = None,
                  student: dict | None = None, **kw) -> Settings:
    return Settings(data_dir=directory / "data", log_json=False, plans_enabled=True,
                    plans_file=plans_file(directory, free, pro, student), **kw)


def plan_service(sessions, directory: Path, clock, **limits) -> PlanService:
    """The service alone, on any database."""
    return PlanService(SqlPlanRepository(sessions, clock), load_plans(plans_file(directory, **limits)),
                       IdentityService(SqlIdentityRepository(sessions), clock), issuer=ISSUER,
                       tasks=SqlTaskRepository(sessions, clock), jobs=SqlTaskJobRepository(sessions, clock),
                       spend=SqlSpendRepository(sessions, clock), classes=SqlClassRepository(sessions),
                       assignments=SqlAssignmentRepository(sessions, clock),
                       goal=SqlGoalRepository(sessions, clock).get)


def race_for_places(sessions, clock, *, limit: int, workers: int = 8, each: int = 4) -> None:
    """Threads that all take places of one account at once, each event sent twice: exactly `limit` are given, each
    event counts once, and the counter equals the events."""
    user, _ = IdentityService(SqlIdentityRepository(sessions), clock).create_user(
        NewUser(issuer=ISSUER, subject=new_id("race")))
    repo = SqlPlanRepository(sessions, clock)
    results: list[tuple[str, str]] = []
    start = threading.Barrier(workers)

    def work(n: int) -> None:
        start.wait()
        for i in range(each):
            event = f"uevt_{user.user_id}_{n // 2}_{i}"  # two threads share each event
            try:
                taken = repo.hold(event_id=event, user_id=user.user_id, kind=UsageKind.LESSON, plan=PlanId.FREE,
                                  limit=limit, task_id=None)
                results.append((event, "taken" if taken else "repeat"))
            except AllowanceFull:
                results.append((event, "full"))

    threads = [threading.Thread(target=work, args=(n,)) for n in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert len(results) == workers * each
    taken = [e for e, outcome in results if outcome == "taken"]
    assert len(taken) == len(set(taken)) == limit < workers * each / 2
    assert sorted(e.event_id for e in repo.events(user.user_id)) == sorted(taken)
    scope = account_month_scope(user.user_id, period_of(repo.now()))
    lessons = SqlSpendRepository(sessions, clock).totals([scope])[scope]["lessons"]
    assert (lessons.reserved, lessons.settled) == (limit, 0)


def assign(sessions, clock, teacher: str, *students: str, name: str = "a1", tenant: str | None = None) -> str:
    """A class of `teacher` with these students and one active assignment for them; each student's goal on it is
    `goal_of(name, student)`. Returns the class id."""
    classes, assignments = SqlClassRepository(sessions), SqlAssignmentRepository(sessions, clock)
    room = Classroom(class_id=new_id("cls"), name=f"Class {name}", teacher_id=teacher, tenant_id=tenant,
                     created_at=clock())
    classes.create(room, room.class_id)
    assignments.create(ClassAssignment(
        assignment_id=name, class_id=room.class_id, created_by=teacher, title=name, domain="spanish", framework_id="cefr",
        target_concepts=["c1"], due_at=clock() + timedelta(days=30), created_at=clock(), updated_at=clock()))
    for student in students:
        give(sessions, clock, room.class_id, student, name=name, tenant=tenant)
    return room.class_id


def give(sessions, clock, class_id: str, student: str, *, name: str = "a1", tenant: str | None = None) -> None:
    """The student joins the class and gets its assignment."""
    SqlClassRepository(sessions).join(class_id, student, clock(), tenant)
    SqlGoalRepository(sessions, clock).save(LearningGoal(goal_id=goal_of(name, student), learner_id=student,
                                                         domain="spanish", target_concepts=["c1"]))
    SqlAssignmentRepository(sessions, clock).record_learner(AssignmentLearner(
        assignment_id=name, learner_id=student, goal_id=goal_of(name, student), assigned_at=clock()))


def goal_of(assignment: str, student: str) -> str:
    return f"goal:{assignment}:{student}"


def race_for_one_lesson(plans: PlanService, sessions, clock, *, students: int = 12) -> None:
    """Every student of a class asks for the same assigned lesson at once, twice each under one name: one place is
    taken, each student's lesson is counted once, and one of them is the version the allowances pay for."""
    teacher, names = new_id("t"), [new_id("l") for _ in range(students)]
    name = new_id("a")
    assign(sessions, clock, teacher, *names, name=name)
    charges = [plans.charge(s, s, goal_of(name, s), "c1") for s in names]
    assert all(c.payer == teacher for c in charges)
    errors: list[Exception] = []
    start = threading.Barrier(2 * students)

    def work(i: int) -> None:
        try:
            start.wait()
            event, _ = plans.hold(charges[i // 2], UsageKind.LESSON, f"{name}:{i // 2}")
            if i % 2:
                plans._repo.finish(UsageState.USED if i % 4 == 1 else UsageState.RELEASED, event)
        except Exception as exc:  # noqa: BLE001 - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(2 * students)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert errors == []
    lessons = plans.my_plan(teacher).allowances[0]
    assert (lessons.used, lessons.reserved) == (1, 0)
    events = plans._repo.events(plans.account(teacher).user_id)
    mine = [e for e in events if e.kind == UsageKind.LESSON]
    assert len(mine) == students and {e.round for e in mine} == {1}
    assert len([e for e in events if e.kind == UsageKind.CLASS_LESSON]) == 1
    # A released one may have been taken back by its second request, and be in progress. One version has the place.
    assert [e.joined for e in mine if e.state != UsageState.RELEASED].count(False) == 1
    shares = [plans._student_usage(student_ref(events[0].user_id, s), period_of(clock()))["lessons"] for s in names]
    assert sorted(map(sum, shares)) == [0] * (students - 1) + [1]  # also after the one that took the place failed
