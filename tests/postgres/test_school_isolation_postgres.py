"""Learner records on PostgreSQL, where claims, joins and roster reads of several schools really run at once. Opt-in
like the other PostgreSQL tests (TA_TEST_POSTGRES_URL)."""

from __future__ import annotations

import os
import threading

import pytest

from app.schemas.classroom import Classroom
from app.schemas.common import new_id, utcnow
from app.schemas.learner_record import RecordUnavailable
from app.storage.db import create_db, dispose
from app.storage.learner_records import SqlLearnerRecordRepository
from app.storage.migrate import upgrade
from app.storage.repositories import SqlClassRepository

pytestmark = pytest.mark.skipif(not os.environ.get("TA_TEST_POSTGRES_URL"),
                                reason="set TA_TEST_POSTGRES_URL to run the PostgreSQL school isolation tests")
SCHOOLS = [None, "a", "b", "c", "d", "e"]


@pytest.fixture
def sessions(fresh_db):
    upgrade(fresh_db)
    factory = create_db(fresh_db, "migrations")
    yield factory
    dispose(factory)


def together(calls) -> list:
    barrier, out = threading.Barrier(len(calls)), [None] * len(calls)

    def run(i, call) -> None:
        barrier.wait()
        try:
            out[i] = call()
        except Exception as exc:  # noqa: BLE001 - the test looks at it
            out[i] = exc

    threads = [threading.Thread(target=run, args=x) for x in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


def test_one_school_wins_a_contested_id(sessions) -> None:
    records = SqlLearnerRecordRepository(sessions)
    for round_ in range(15):
        learner = f"l{round_}"
        got = together([lambda t=t: records.claim(learner, learner, t) for t in SCHOOLS for _ in range(2)])
        assert all(x is None or isinstance(x, RecordUnavailable) for x in got), got
        winners = {SCHOOLS[i // 2] for i, x in enumerate(got) if x is None}
        assert len(winners) == 1
        assert [t for t in SCHOOLS if learner in records.resolve([learner], t)] == list(winners)


def test_joins_racing_with_claims_never_cross_schools(sessions) -> None:
    records, classes = SqlLearnerRecordRepository(sessions), SqlClassRepository(sessions)
    for t in SCHOOLS:
        classes.create(Classroom(class_id=f"cls-{t}", name="x", teacher_id="t", tenant_id=t, created_at=utcnow()),
                       f"code-{t}")
    for _ in range(15):
        learner = new_id("l")

        def enter(t, learner=learner):
            try:
                records.claim(learner, learner, t)
            finally:
                classes.join(f"code-{t}", learner, utcnow(), t)

        together([lambda t=t: enter(t) for t in SCHOOLS])
        teaching = [t for t in SCHOOLS if classes.teaches("t", t, learner)]
        rostered = [t for t in SCHOOLS if classes.member(f"cls-{t}", learner) is not None]
        assert len(teaching) == 1 and teaching == rostered
        assert learner in records.resolve([learner], teaching[0])
        assert [c.tenant_id for c, _ in classes.enrollments(learner)] == teaching
