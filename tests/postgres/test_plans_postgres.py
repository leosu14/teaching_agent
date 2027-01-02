"""Plans on PostgreSQL (opt-in: TA_TEST_POSTGRES_URL): row locks, not SQLite's single writer, keep parallel requests
within the allowance, and the month is the database's."""

from __future__ import annotations

import os
import threading

import pytest

from app.schemas.common import utcnow
from app.schemas.identity import NewUser
from app.schemas.plans import PlanId, UsageKind, UsageState
from app.services.identity import IdentityService
from app.storage.db import create_db, dispose
from app.storage.identity import SqlIdentityRepository
from app.storage.plans import SqlPlanRepository
from tests.plan_fixtures import Clock, plan_service, race_for_one_lesson, race_for_places

URL = os.environ.get("TA_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set TA_TEST_POSTGRES_URL to run the PostgreSQL plan tests")


@pytest.fixture
def sessions(fresh_db):
    s = create_db(fresh_db)
    yield s
    dispose(s)


def test_parallel_requests_never_take_more_than_the_limit(sessions) -> None:
    for limit in (1, 5, 11):
        race_for_places(sessions, Clock(), limit=limit)


def test_a_class_asking_for_one_assigned_lesson_at_once_takes_one_place(sessions, tmp_path) -> None:
    for _ in range(3):
        race_for_one_lesson(plan_service(sessions, tmp_path, utcnow), sessions, utcnow)


def test_the_month_is_the_databases(sessions, tmp_path) -> None:
    plans = plan_service(sessions, tmp_path, Clock())  # a process clock far off
    plans.hold("ana", UsageKind.LESSON, "t")
    now = utcnow()
    assert plans._repo.now().date() == now.date()
    assert plans._repo.events(plans.account("ana").user_id)[0].period == f"{now:%Y-%m}"


def test_concurrent_first_requests_settlements_and_plan_changes(sessions, tmp_path) -> None:
    plans = plan_service(sessions, tmp_path, utcnow)
    out: list = []

    def each(work, n: int = 8) -> None:
        out.clear()
        start = threading.Barrier(n)

        def go(i: int) -> None:
            start.wait()
            out.append(work(i))

        threads = [threading.Thread(target=go, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert len(out) == n

    each(lambda i: plans.account("ana").user_id)  # one person, one account, one plan
    assert len(set(out)) == 1 and len(plans._repo.changes(out[0])) == 1
    event, _ = plans.hold("ana", UsageKind.LESSON, "t")
    each(lambda i: plans._repo.finish(UsageState.USED if i % 2 else UsageState.RELEASED, event))
    lessons = plans.my_plan("ana").allowances[0]
    assert (lessons.used, lessons.reserved) == (1, 0)  # a release never undoes a use, in whatever order they come
    each(lambda i: plans.set_plan("ana", "pro" if i % 2 else "free", source="admin"))
    changes = plans._repo.changes(plans.account("ana").user_id)
    assert all(b.previous == a.plan != b.plan for a, b in zip(changes, changes[1:]))  # an unbroken history
    assert changes[-1].plan == plans.my_plan("ana").plan in (PlanId.FREE, PlanId.PRO)


def test_an_account_with_usage_cannot_be_deleted_by_accident(sessions, tmp_path) -> None:
    from sqlalchemy.exc import IntegrityError

    from app.storage.orm import UserRow

    plans = plan_service(sessions, tmp_path, utcnow)
    plans.hold("ana", UsageKind.LESSON, "t")
    user = plans.account("ana").user_id
    with pytest.raises(IntegrityError), sessions.begin() as s:
        s.execute(UserRow.__table__.delete().where(UserRow.user_id == user))
    assert IdentityService(SqlIdentityRepository(sessions)).create_user(NewUser(issuer="gateway", subject="ana"))[
        0].user_id == user and SqlPlanRepository(sessions).subscription(user) is not None
