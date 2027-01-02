"""How far a teacher's monthly allowance goes for a class: no provider is called and nothing is stored.

    python -m scripts.simulate_class_usage
    python -m scripts.simulate_class_usage --students 12 --lessons 8 --actions 12 --plans-file my-plans.toml

Every student takes each assigned lesson: their own version of it, a tutoring session, then an evaluation. The counting
is the application's own (`PlanService` on a throwaway database), with the limits of config/plans.toml, so what is
refused here is what it would refuse for lessons, tutoring and evaluation. Speech and searches are only added up, from
the versions that use the teacher's allowances, and compared with the limits: past them a lesson is silent, or a new
one refused. What a student does and what a request costs are assumptions, printed with the
result: the costs are estimates in USD of what providers would charge the operator, not prices of a plan."""

from __future__ import annotations

import argparse
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config.plans import load_plans
from app.config.settings import REPO_ROOT
from app.schemas.assignment import AssignmentLearner, ClassAssignment
from app.schemas.classroom import Classroom
from app.schemas.learner import LearningGoal
from app.schemas.plans import PlanCatalog, PlanId, UsageKind
from app.services.budgets import PlanAllowanceExhausted
from app.services.identity import IdentityService
from app.services.plans import PlanService
from app.storage.db import create_db, dispose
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

START = datetime(2027, 1, 1, tzinfo=timezone.utc)
TEACHER, ASSIGNMENT = "teacher", "assignment"


@dataclass(frozen=True)
class Habits:
    """One student's month, and what the work costs. The defaults: a lesson a week; a session is its start and seven
    answers or questions (the scripted demo learner, who is nearly always right, needs four or five in all)."""

    lessons: int = 4
    actions: int = 8  # of one tutoring session
    evaluations: int = 1  # per lesson
    lesson_cost: float = 0.074  # language model 0.019, five searches 0.040, 3,700 characters of speech 0.015
    action_cost: float = 0.00073
    evaluation_cost: float = 0.0030
    speech: int = 3700  # characters, and searches, of one version
    searches: int = 5


@dataclass(frozen=True)
class Outcome:
    students: int
    credits: int  # places taken in the lesson allowance
    lessons: int  # versions made, one per student and lesson
    refused_lessons: int  # versions not made; the work on them is then not asked for
    speech: int  # of the versions that took a place
    searches: int
    needed: int  # tutoring and evaluation actions the class wants
    done: int
    by_workspace: int  # refused: the teacher's allowance was used up
    by_student: int  # refused: the student's fair-use limit was reached
    cost: float
    tutoring_cost: float  # the part of it that is not lessons


def simulate(catalog: PlanCatalog, plan: PlanId, students: int, habits: Habits = Habits()) -> Outcome:
    """A class's month under a plan. Lessons come one after another, and the students act in turn."""
    with tempfile.TemporaryDirectory() as directory:
        sessions = create_db(f"sqlite:///{Path(directory) / 'simulation.db'}")
        try:
            return _simulate(sessions, catalog, plan, students, habits)
        finally:
            dispose(sessions)


def _simulate(sessions, catalog: PlanCatalog, plan: PlanId, students: int, habits: Habits) -> Outcome:
    def clock() -> datetime:
        return START

    concepts = [f"c{n}" for n in range(habits.lessons)] or ["c0"]
    classes, assignments = SqlClassRepository(sessions), SqlAssignmentRepository(sessions, clock)
    plans = PlanService(SqlPlanRepository(sessions, clock), catalog, IdentityService(SqlIdentityRepository(sessions), clock),
                        issuer="simulation", tasks=SqlTaskRepository(sessions, clock),
                        jobs=SqlTaskJobRepository(sessions, clock), spend=SqlSpendRepository(sessions, clock),
                        classes=classes, assignments=assignments, goal=SqlGoalRepository(sessions, clock).get)
    if plan != catalog.default_plan:
        plans.set_plan(TEACHER, plan.value, source="simulation")
    classes.create(Classroom(class_id="class", name="Class", teacher_id=TEACHER, created_at=START), "code")
    assignments.create(ClassAssignment(
        assignment_id=ASSIGNMENT, class_id="class", created_by=TEACHER, title="A month", domain="any",
        framework_id="any", target_concepts=concepts,
        due_at=START + timedelta(days=30), created_at=START, updated_at=START))
    goals = SqlGoalRepository(sessions, clock)
    roster = [f"s{i}" for i in range(students)]
    for s in roster:
        classes.join("code", s, START, None)
        assignments.record_learner(AssignmentLearner(assignment_id=ASSIGNMENT, learner_id=s, goal_id=f"goal-{s}",
                                                     assigned_at=START))
        goals.save(LearningGoal(goal_id=f"goal-{s}", learner_id=s, domain="any", target_concepts=concepts))
    refused = {"workspace": 0, "student_limit": 0}

    def work(student: str, kind: UsageKind, ref: str, concept: str | None = None) -> bool:
        try:
            with plans.counted(plans.charge(student, student, f"goal-{student}", concept), kind, f"{student}:{ref}"):
                return True
        except PlanAllowanceExhausted as full:
            if concept is None:
                refused[full.source] += 1
            return False

    lessons = tutoring = evaluations = needed = 0
    for n in range(habits.lessons):
        have = [s for s in roster if work(s, UsageKind.LESSON, f"lesson{n}", f"c{n}")]
        lessons += len(have)
        needed += len(have) * (habits.actions + habits.evaluations)
        for a in range(habits.actions):
            tutoring += sum(work(s, UsageKind.TUTORING, f"{n}:{a}") for s in have)
        for e in range(habits.evaluations):
            evaluations += sum(work(s, UsageKind.EVALUATION, f"{n}:{e}") for s in have)
    cost = tutoring * habits.action_cost + evaluations * habits.evaluation_cost
    credits = plans.my_plan(TEACHER).allowances[0].used
    return Outcome(students=students, credits=credits, lessons=lessons,
                   refused_lessons=students * habits.lessons - lessons, speech=credits * habits.speech,
                   searches=credits * habits.searches, needed=needed, done=tutoring + evaluations,
                   by_workspace=refused["workspace"], by_student=refused["student_limit"],
                   cost=cost + lessons * habits.lesson_cost, tutoring_cost=cost)


def main(argv: list[str] | None = None) -> None:
    h = Habits()
    parser = argparse.ArgumentParser(prog="python -m scripts.simulate_class_usage", description=__doc__.split("\n")[0])
    parser.add_argument("--students", type=int, nargs="+", default=[5, 10, 20, 30])
    parser.add_argument("--lessons", type=int, default=h.lessons, help="assigned lessons in the month")
    parser.add_argument("--actions", type=int, default=h.actions, help="tutoring actions of a student per lesson")
    parser.add_argument("--evaluations", type=int, default=h.evaluations, help="evaluations of a student per lesson")
    parser.add_argument("--plans-file", type=Path, default=REPO_ROOT / "config" / "plans.toml")
    args = parser.parse_args(argv)
    habits = Habits(lessons=args.lessons, actions=args.actions, evaluations=args.evaluations)
    catalog = load_plans(args.plans_file)
    print(f"Each student, each month: {habits.lessons} assigned lessons, each with {habits.actions} tutoring actions and "
          f"{habits.evaluations} evaluation(s).\nEstimated provider cost: {habits.lesson_cost} USD a lesson version, "
          f"{habits.action_cost} an action, {habits.evaluation_cost} an evaluation.\n")
    print("plan  students  lesson credits  versions (refused)  speech           actions wanted  done        "
          "refused: class / one student  est. cost USD (tutoring)")
    for plan in catalog.available():
        limits = catalog.plans[plan].limits
        for students in args.students:
            o = simulate(catalog, plan, students, habits)
            share = f"{o.done} ({100 * o.done // o.needed if o.needed else 100}%)"
            print(f"{plan.value:<6}{students:>8}{f'{o.credits} of {limits.lessons}':>16}  {f'{o.lessons} ({o.refused_lessons})':<20}{f'{o.speech} of {limits.speech_characters}':<17}{o.needed:>14}  "
                  f"{share:<12}{o.by_workspace:>15} / {o.by_student:<11}{o.cost:>9.2f} ({o.tutoring_cost:.2f})")


if __name__ == "__main__":
    main()
