"""Plans and monthly allowances: the catalogue, the months, counting, upgrades and downgrades (app/services/plans.py)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.config.plans import load_plans
from app.config.routing import ConfigError
from app.config.settings import REPO_ROOT, Settings
from app.observability.budget import BudgetExceededError
from app.observability.spend import session_account
from app.schemas.plans import (
    AccountDisabled,
    Allowance,
    PlanFeatureUnavailable,
    PlanId,
    PlanNotAssignable,
    UsageKind,
    UsageState,
    period_of,
    period_start,
    shift_period,
)
from app.schemas.providers import Capability
from app.schemas.spend import Estimate, SpendState
from app.schemas.usage import BudgetDefaults
from app.services.budgets import BudgetExhausted, PlanAllowanceExhausted
from app.services.plan_admin import run
from app.storage.db import create_db, dispose
from app.storage.repositories import SqlSpendRepository
from tests.plan_fixtures import ISSUER, Clock, plan_service, plans_file, race_for_places

LESSON, TUTORING, EVALUATION = UsageKind.LESSON, UsageKind.TUTORING, UsageKind.EVALUATION


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def sessions(tmp_path):
    s = create_db(f"sqlite:///{tmp_path / 'plans.db'}")
    yield s
    dispose(s)


@pytest.fixture
def plans(sessions, tmp_path, clock):
    return plan_service(sessions, tmp_path, clock)


def left(plans, user: str) -> dict[str, int]:
    return {a.key.value: a.remaining for a in plans.my_plan(user).allowances}


def use(plans, user: str, kind: UsageKind, *refs: str) -> None:
    for ref in refs:
        with plans.counted(user, kind, ref):
            pass


# --- the catalogue ---------------------------------------------------------------------------------------------------


def test_the_shipped_plans_are_the_pilot_values() -> None:
    c = load_plans(Settings().plans_file)
    free, pro = c.plans[PlanId.FREE].limits, c.plans[PlanId.PRO].limits
    assert (free.lessons, free.tutoring_actions, free.speech_characters) == (5, 20, 10_000)
    assert (pro.lessons, pro.tutoring_actions, pro.speech_characters) == (40, 300, 100_000)
    shares = [c.plans[p].student_limits for p in (PlanId.FREE, PlanId.PRO)]
    assert [(x.tutoring_actions, x.repeat_lessons) for x in shares] == [(10, 1), (60, 5)]
    assert c.available() == [PlanId.FREE, PlanId.PRO] and c.default_plan == PlanId.FREE
    assert set(c.plans[PlanId.FREE].features) < set(c.plans[PlanId.PRO].features)
    # No AI images, in any plan, until their true cost can be bounded.
    assert "ai_images" not in c.plans[PlanId.FREE].features and not any(c.grants(p, "ai_images") for p in PlanId)


@pytest.mark.parametrize(("change", "problem"), [
    (('[plans.school]\nstatus = "planned"', '[plans.school]\nstatus = "available"'), "school plan cannot be made"),
    (('features = ["lesson_history"]', 'features = ["teleport"]'), "unknown features"),
    (("lessons = 2", "lessons = -1"), "greater than or equal to 0"),
    (("lessons = 2", "lessns = 2"), "lessns"),
    (('[plans.school]\nstatus = "planned"', ""), "no definition for the plan"),
    (("[features]", 'default_plan = "school"\n[features]'), "default plan must be available"),
    (("[features]", "features]"), "plans"),
])
def test_a_plans_file_that_makes_no_sense_stops_startup(tmp_path, change, problem) -> None:
    path = plans_file(tmp_path)
    text = path.read_text()
    assert change[0] in text
    path.write_text(text.replace(change[0], change[1], 1))
    with pytest.raises(ConfigError, match=problem):
        load_plans(path)


def test_production_refuses_plans_and_they_are_off_by_default() -> None:
    assert Settings().plans_enabled is False
    assert any("TA_PLANS_ENABLED" in p for p in Settings(plans_enabled=True).deployment_problems())
    assert not any("TA_PLANS_ENABLED" in p for p in Settings().deployment_problems())
    assert (REPO_ROOT / "config" / "plans.toml").exists()


def test_months_are_calendar_months_of_utc() -> None:
    assert period_of(datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc)) == "2026-12"
    assert period_of(datetime(2027, 1, 1, tzinfo=timezone.utc)) == "2027-01"
    assert period_of(datetime(2027, 1, 1, 0, 30, tzinfo=timezone(timedelta(hours=1)))) == "2026-12"  # 23:30 UTC
    assert [shift_period("2027-01", n) for n in (-13, -1, 0, 11, 12)] == ["2025-12", "2026-12", "2027-01", "2027-12",
                                                                         "2028-01"]
    assert period_start("2027-02") == datetime(2027, 2, 1, tzinfo=timezone.utc)


# --- accounts and plans ----------------------------------------------------------------------------------------------


def test_every_signed_in_person_has_a_plan_and_reading_it_makes_no_account(plans) -> None:
    assert plans.my_plan("ana").plan == PlanId.FREE and plans._identity.find(ISSUER, "ana") is None
    account = plans.account("ana")
    assert account.plan == PlanId.FREE and account.user_id.startswith("usr_") and account.source == "default"
    assert plans.account("ana").user_id == account.user_id != plans.account("ben").user_id
    assert plans.account("Zoë & co").user_id == plans.account("Zoë & co").user_id  # an id that is no plain subject


def test_only_an_available_plan_can_be_assigned(plans) -> None:
    for plan in ("school", "gold", "", "PRO"):
        with pytest.raises(PlanNotAssignable):
            plans.set_plan("ana", plan, source="admin")
    assert plans.my_plan("ana").plan == PlanId.FREE
    assert plans.set_plan("ana", "pro", source="admin") and not plans.set_plan("ana", "pro", source="admin")
    assert [(c.previous, c.plan, c.source) for c in plans._repo.changes(plans.account("ana").user_id)] == [
        (None, PlanId.FREE, "default"), (PlanId.FREE, PlanId.PRO, "admin")]


def test_features_follow_the_plan_and_a_planned_one_is_granted_to_no_one(plans) -> None:
    plans.require_feature("ana", "lesson_history")
    with pytest.raises(PlanFeatureUnavailable) as no:
        plans.require_feature("ana", "ppt_layouts")
    assert no.value.required_plan == PlanId.PRO
    plans.set_plan("ana", "pro", source="admin")
    plans.require_feature("ana", "ppt_layouts")
    for feature in ("ai_images", "no_such_feature"):
        with pytest.raises(PlanFeatureUnavailable) as no:
            plans.require_feature("ana", feature)
        assert no.value.required_plan is None
    assert plans.my_plan("ana").features == {"lesson_history": True, "ppt_layouts": True, "ai_images": False}


def test_a_disabled_account_can_do_and_read_nothing(plans) -> None:
    plans._identity.disable(plans.account("ana").user_id)
    for call in (lambda: plans.hold("ana", LESSON, "t"), lambda: plans.my_plan("ana"), lambda: plans.history("ana", 3),
                 lambda: plans.require_feature("ana", "lesson_history")):
        with pytest.raises(AccountDisabled):
            call()


def test_an_id_too_long_for_an_account_still_has_one(plans) -> None:
    long = "é" * 100
    assert plans.account(long).user_id == plans.account(long).user_id != plans.account("é" * 101).user_id


# --- counting --------------------------------------------------------------------------------------------------------


def test_the_allowance_is_enforced_and_each_event_counts_once(plans) -> None:
    use(plans, "ana", LESSON, "t1", "t1", "t2")
    assert left(plans, "ana")["lessons"] == 0
    with pytest.raises(PlanAllowanceExhausted) as full:
        plans.hold("ana", LESSON, "t3")
    e = full.value
    assert isinstance(e, BudgetExhausted)
    assert (e.allowance, e.plan, e.limit, e.upgrade_available) == (Allowance.LESSONS, PlanId.FREE, 2, True)
    assert e.resets_at == datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert str(e) == "This month's lessons are used up (2 on the Free plan). They reset on 2026-12-01 (UTC)."
    use(plans, "ana", LESSON, "t1")  # a repeat of counted work is never refused
    assert left(plans, "ben")["lessons"] == 2  # another account's month is its own
    assert plans.hold("ben", LESSON, "t1")[1]  # and so is the same reference


def test_tutoring_and_evaluation_share_one_allowance(plans) -> None:
    use(plans, "ana", TUTORING, "a", "b")
    use(plans, "ana", EVALUATION, "a")
    with pytest.raises(PlanAllowanceExhausted) as full:
        plans.hold("ana", EVALUATION, "b")
    assert full.value.allowance == Allowance.TUTORING
    [month] = plans.history("ana", 6)
    assert (month.usage.tutoring, month.usage.evaluations, month.usage.lessons) == (2, 1, 0)


def test_failed_work_gives_its_place_back_and_a_retry_takes_it_again(plans) -> None:
    for _ in range(5):
        with pytest.raises(RuntimeError), plans.counted("ana", TUTORING, "x"):
            raise RuntimeError("the teacher is unavailable")
    assert left(plans, "ana")["tutoring_actions"] == 3
    use(plans, "ana", TUTORING, "x")
    assert left(plans, "ana")["tutoring_actions"] == 2


def test_a_failed_repeat_does_not_give_back_what_another_request_holds(plans) -> None:
    event, taken = plans.hold("ana", TUTORING, "x")
    with pytest.raises(RuntimeError), plans.counted("ana", TUTORING, "x"):
        raise RuntimeError
    assert taken and plans._repo.events(plans.account("ana").user_id)[0].state == UsageState.HELD
    assert not plans.hold("ana", TUTORING, "x")[1]


def test_allowances_reset_with_the_calendar_month(plans, clock) -> None:
    clock.at = datetime(2026, 11, 30, 23, 59, tzinfo=timezone.utc)
    use(plans, "ana", LESSON, "t1", "t2")
    event, _ = plans.hold("ana", TUTORING, "late")
    clock.forward(minutes=1)
    assert plans.my_plan("ana").period.start == clock.at and left(plans, "ana")["lessons"] == 2
    use(plans, "ana", LESSON, "t3")
    plans._repo.finish(UsageState.USED, event)  # finished in December, counted in November
    assert left(plans, "ana") == {"lessons": 1, "tutoring_actions": 3, "speech_characters": 100000, "searches": 1000}
    december, november = plans.history("ana", 6)  # from the account's first month on, newest first
    assert (november.usage.lessons, november.usage.tutoring, december.usage.lessons) == (2, 1, 1)


def test_work_released_in_one_month_and_resumed_in_the_next_counts_in_the_next(plans, clock) -> None:
    event, _ = plans.hold("ana", LESSON, "t1")
    plans._repo.finish(UsageState.RELEASED, event)
    clock.forward(days=20)
    use(plans, "ana", LESSON, "t1")
    december, november = plans.history("ana", 2)
    assert (november.usage.lessons, december.usage.lessons, left(plans, "ana")["lessons"]) == (0, 1, 1)


def test_an_upgrade_applies_at_once_and_a_downgrade_deletes_nothing(plans, clock) -> None:
    use(plans, "ana", LESSON, "t1", "t2")
    plans.set_plan("ana", "pro", source="admin")
    assert left(plans, "ana")["lessons"] == 8  # what was used stays used
    use(plans, "ana", LESSON, "t3", "t4", "t5")
    plans.set_plan("ana", "free", source="admin")
    with pytest.raises(PlanAllowanceExhausted):
        plans.hold("ana", LESSON, "t6")
    [lessons, *_] = plans.my_plan("ana").allowances
    assert (lessons.used, lessons.limit, lessons.remaining) == (5, 2, 0)
    assert len(plans._repo.events(plans.account("ana").user_id)) == 5
    clock.forward(days=20)
    use(plans, "ana", LESSON, "t6")  # the next month starts with the new plan's allowance
    assert left(plans, "ana")["lessons"] == 1


def test_parallel_requests_never_take_more_than_the_limit(sessions, clock) -> None:
    race_for_places(sessions, clock, limit=5)


# --- speech, searches, tokens and cost: the spend ledger's monthly scope ---------------------------------------------


def spending(plans, sessions, clock, user: str, session_id: str = "s"):
    return session_account(SqlSpendRepository(sessions, clock), BudgetDefaults(), session_id=session_id, task_id="t",
                           learner_id="l", clock=clock, account_scope=plans.scope_for(user))


def speak(account, entry: str, characters: int, *, state: SpendState = SpendState.SETTLED):
    r = account.reserve(entry_id=entry, operation_id=entry, attempt=1, capability=Capability.TTS,
                        operation="synthesize", provider="p", model=None,
                        estimate=Estimate(characters=characters, cost_usd=0.01), timeout_seconds=30)
    account.settle(r, None, state)


def test_speech_is_refused_at_the_limit_whatever_lesson_or_session_asks(tmp_path, sessions, clock) -> None:
    plans = plan_service(sessions, tmp_path, clock, free={"speech_characters": 100})
    speak(spending(plans, sessions, clock, "ana", "s1"), "e1", 60, state=SpendState.UNKNOWN)
    with pytest.raises(BudgetExceededError) as over:
        speak(spending(plans, sessions, clock, "ana", "s2"), "e2", 41)
    assert over.value.scope == "account" and "usr_" not in str(over.value)
    speak(spending(plans, sessions, clock, "ana", "s2"), "e3", 40, state=SpendState.UNKNOWN)
    assert left(plans, "ana")["speech_characters"] == 0
    speak(spending(plans, sessions, clock, "ben", "s1"), "e4", 100)
    clock.forward(days=20)
    speak(spending(plans, sessions, clock, "ana", "s2"), "e5", 100)  # the same account object would do too
    plans.set_plan("ana", "pro", source="admin")
    speak(spending(plans, sessions, clock, "ana", "s2"), "e6", 100)  # a new plan applies to the next request


def test_an_optional_monthly_cost_ceiling_binds(tmp_path, sessions, clock) -> None:
    plans = plan_service(sessions, tmp_path, clock, free={"max_provider_cost_usd": 0.02})
    account = spending(plans, sessions, clock, "ana")
    speak(account, "e1", 1, state=SpendState.UNKNOWN)
    speak(account, "e2", 1, state=SpendState.UNKNOWN)
    with pytest.raises(BudgetExceededError):
        speak(account, "e3", 1)
    assert {a.key.value for a in plans.my_plan("ana").allowances} == {a.value for a in Allowance}  # it is not shown


def test_a_lesson_needs_a_search_left(tmp_path, sessions, clock) -> None:
    plans = plan_service(sessions, tmp_path, clock, free={"searches": 0})
    for call in (lambda: plans.hold("ana", LESSON, "t"), lambda: plans.require_lesson_room("ana")):
        with pytest.raises(PlanAllowanceExhausted) as full:
            call()
        assert full.value.allowance == Allowance.SEARCHES
    assert plans.hold("ana", TUTORING, "t")[1]


def test_a_search_allowance_used_up_since_does_not_refuse_counted_or_resumed_work(tmp_path, sessions, clock) -> None:
    plans = plan_service(sessions, tmp_path, clock, free={"searches": 0, "lessons": 5})
    plans._repo.hold(event_id="x", user_id=plans.account("ana").user_id, kind=LESSON, plan=PlanId.FREE, limit=5,
                     task_id=None)
    plans.catalog.plans[PlanId.FREE].limits.searches = 1
    event, _ = plans.hold("ana", LESSON, "t")
    plans.catalog.plans[PlanId.FREE].limits.searches = 0
    assert plans.hold("ana", LESSON, "t") == (event, False)  # a repeated request
    plans._repo.finish(UsageState.RELEASED, event)
    assert plans.hold("ana", LESSON, "t") == (event, True)  # a failed lesson, resumed


def test_work_done_again_after_a_deletion_is_judged_by_its_latest_event(plans) -> None:
    use(plans, "ana", LESSON, "t")
    first = plans.hold("ana", LESSON, "t")
    assert not first[1]
    event, taken = plans.hold("ana", LESSON, "t", gone=lambda: True)  # deleted, and asked for again
    assert taken and event != first[0] and plans.hold("ana", LESSON, "t") == (event, False)
    plans._repo.finish(UsageState.RELEASED, event)  # it failed
    use(plans, "ana", LESSON, "other")
    with pytest.raises(PlanAllowanceExhausted):  # so resuming it needs a place, and the month is full
        plans.hold("ana", LESSON, "t")


def test_an_error_while_settling_never_fails_the_work(plans, clock, monkeypatch) -> None:
    def down(*args, **kw):
        raise OSError("the database is down")

    with monkeypatch.context() as m:
        m.setattr(plans._repo, "finish", down)
        use(plans, "ana", TUTORING, "x")
        with pytest.raises(RuntimeError, match="the real error"), plans.counted("ana", TUTORING, "y"):
            raise RuntimeError("the real error")
    clock.forward(hours=2)
    assert plans.reconcile() == 2


# --- recovery --------------------------------------------------------------------------------------------------------


def test_an_action_whose_process_died_counts_as_used_after_an_hour(plans, clock) -> None:
    plans.hold("ana", TUTORING, "x")
    clock.forward(minutes=59)
    assert plans.reconcile() == 0
    clock.forward(minutes=2)
    assert plans.reconcile() == 1 and plans.reconcile() == 0
    assert plans.my_plan("ana").allowances[1].used == 1


def test_a_lesson_that_was_never_created_gives_its_place_back_when_it_is_needed(plans, clock) -> None:
    plans.hold("ana", LESSON, "t1", task_id="t1")
    plans.hold("ana", LESSON, "t2", task_id="t2")
    with pytest.raises(PlanAllowanceExhausted):
        plans.hold("ana", LESSON, "t3", task_id="t3")
    clock.forward(minutes=11)
    assert plans.hold("ana", LESSON, "t3", task_id="t3")[1]


# --- the operator's command ------------------------------------------------------------------------------------------


def test_the_operators_command(plans, capsys) -> None:
    assert run(plans, ["assign", "ana", "pro"]) == 1 and "no such account" in capsys.readouterr().out
    assert not plans.known("ana")
    assert run(plans, ["assign", "ana", "pro", "--new"]) == 0 and capsys.readouterr().out == "assigned\n"
    assert run(plans, ["assign", "ana", "pro"]) == 0 and "already" in capsys.readouterr().out
    assert run(plans, ["assign", "ana", "school"]) == 1 and "not available" in capsys.readouterr().out
    assert run(plans, ["show", "ana"]) == 0 and '"plan": "pro"' in capsys.readouterr().out
    use(plans, "ana", LESSON, "t1")
    assert run(plans, ["report", "2026-11"]) == 0
    out = capsys.readouterr().out
    assert '"active_accounts": 1' in out and "ana" not in out and "usr_" not in out
    for month in ("november", "2026-1", "2026-13"):
        assert run(plans, ["report", month]) == 1
