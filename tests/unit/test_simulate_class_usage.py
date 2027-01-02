"""The class simulator counts as the application does (scripts/simulate_class_usage.py)."""

from __future__ import annotations

from app.config.plans import load_plans
from app.schemas.plans import PlanId
from scripts.simulate_class_usage import Habits, main, simulate
from tests.plan_fixtures import plans_file


def test_a_class_is_held_to_its_plan(tmp_path) -> None:
    catalog = load_plans(plans_file(tmp_path, free={"tutoring_actions": 5}, student={"tutoring_actions": 2}))
    habits = Habits(lessons=1, actions=2, evaluations=1, lesson_cost=1, action_cost=0.1, evaluation_cost=0)
    two = simulate(catalog, PlanId.FREE, 2, habits)
    assert (two.credits, two.lessons, two.needed, two.done, two.by_student, two.by_workspace) == (1, 2, 6, 4, 2, 0)
    assert round(two.cost, 6) == 2.4 and round(two.tutoring_cost, 6) == 0.4
    three = simulate(catalog, PlanId.FREE, 3, habits)
    assert (three.credits, three.done, three.by_student, three.by_workspace) == (1, 5, 0, 4)
    assert simulate(catalog, PlanId.PRO, 3, habits).done == 9


def test_the_command_prints_every_available_plan(capsys) -> None:
    main(["--students", "1", "--lessons", "1", "--actions", "1"])
    out = capsys.readouterr().out
    assert "\nfree" in out and "\npro" in out and "school" not in out
